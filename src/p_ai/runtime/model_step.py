"""处理模型请求、压缩及有限重试；请求和响应先持久化，再让主循环消费决策。"""

import asyncio
from dataclasses import asdict
from typing import Any, TYPE_CHECKING

from p_ai.context.manager import ContextLimit
from p_ai.models.base import ModelResponse, ModelTransientError, ModelRejectedResponse
from p_ai.runtime.continuation import ModelCall, ModelRequest
from p_ai.runtime.plan_feedback import clear_rejection_feedback, reject_response
from p_ai.runtime.control import StopRun
from p_ai.runtime.types import ModelExchange, RunStatus
from p_ai.common.validation import HarnessError, ProtocolError, SchemaMismatch, json_value
from p_ai.runtime.references import InputSuperseded, discard_request

if TYPE_CHECKING:
    from p_ai.runtime.loop import AgentLoop


async def request(loop: 'AgentLoop', phase: str, candidate: dict[str, Any] | None = None,
                  check_results: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """恢复相同阶段的精确请求，压缩不能与行动、核验共享模糊的返回位置。"""
    state, continuation = loop._current(), loop.continuation
    loop._guard()
    try:
        pending = continuation.request
        if pending is not None and pending.input_version != state.input_version:
            if pending.call is not None and pending.call.response is not None and pending.call.phase != "compacting":
                loop.context.record_response(pending.control, pending.call.response, {"action": "superseded"}, state)
            discard_request(loop)
            return None
        if pending is None:
            if loop.tasks is not None:
                loop.tasks.mark_seen()
                state.tool_tasks = loop.tasks.facts()
            if state.model_calls >= loop.limits.max_model_calls:
                raise StopRun(RunStatus.LIMIT_REACHED, "model_call_limit", "模型调用次数已达到上限")
            if not loop.context.prefix:
                project = (await loop._await_operation(loop.tools.bootstrap, loop.limits.tool_timeout, "context")
                           if loop.tools.bootstrap is not None else {})
                prefix = loop.policy.initial_messages(
                    {"prompt": state.task.prompt, "constraints": list(state.task.constraints),
                     "acceptance_criteria": list(state.task.acceptance_criteria)}, loop.tools.catalog(),
                    [{"name": check.name, "description": check.description} for check in loop.checks], project)
                loop.context.start(prefix)
            control = loop.context.control(phase, state, candidate=candidate, check_results=check_results)
            messages = loop.context.messages(control)
            draft = None
            if loop.context.needs_compaction(messages):
                full = loop.context.control(phase, state, candidate=candidate, check_results=check_results, full=True)
                draft = loop.context.draft_compaction(full, messages)
                if draft is not None:
                    if loop.limits.max_model_calls - state.model_calls < 2:
                        raise StopRun(RunStatus.LIMIT_REACHED, "model_call_limit", "剩余调用预算不足以完成压缩和下一次决策")
                    control = full
            pending = continuation.request = ModelRequest(phase, control, messages, draft)
            pending.input_version = state.input_version
            state.phase = phase
            loop._checkpoint("model.prepared")
        if pending.phase != phase:
            raise HarnessError("resume_phase_mismatch", "待恢复模型请求与当前执行阶段不一致")
        if pending.draft is not None:
            draft = pending.draft
            if pending.call is None:
                pending.call = ModelCall("compacting", draft.messages)
                loop._emit("context.compaction_started", {"through_turn": draft.through_turn,
                            "estimated_input_tokens": loop.context.estimate(draft.messages)})
            raw = await call_model(loop, pending.call, input_version=pending.input_version)
            if pending.input_version != state.input_version:
                discard_request(loop)
                return None
            summary = loop.policy.parse("compacting", raw)
            try:
                loop.context.apply_compaction(draft, summary, pending.control)
            except ContextLimit as exc:
                # 摘要期间允许用户答复和子代理报告追加；新尾部超额时重选来源，不能丢弃它们或放宽目标。
                # 最后一条 control 可能由增量改为全量，因此只比较此前的前缀和历史，避免误判并发追加。
                changed = loop.context.messages(pending.control)[:-1] != pending.messages[:-1]
                if not changed or exc.code not in {"context_limit", "compaction_no_reduction", "compaction_target_missed"}:
                    raise
                continuation.request = None
                if pending.input_version != state.input_version:
                    continuation.decision, continuation.verification = None, None
                    state.feedback, state.phase = "收到新用户信息，重新决策并核验；旧候选和检查不能代替新要求。", "deciding"
                loop._checkpoint("context.compaction_replanned")
                loop._emit("context.compaction_replanned", {"code": exc.code, "through_turn": draft.through_turn})
                return None
            state.context_compactions += 1
            pending.draft, pending.call = None, None
            pending.messages = loop.context.messages(pending.control)
            loop._checkpoint("context.compacted")
            loop._emit("context.compacted", {"count": state.context_compactions, "through_turn": draft.through_turn,
                        "estimated_input_tokens": loop.context.estimate(pending.messages),
                        "target_input_tokens": loop.context_limits.target_tokens})
        loop.context.ensure_fits(pending.messages)
    except ContextLimit as exc:
        raise StopRun(RunStatus.LIMIT_REACHED, exc.code, str(exc)) from exc
    except ProtocolError as exc:
        if exc.code in ("text_too_large", "json_too_complex"):
            raise StopRun(RunStatus.LIMIT_REACHED, "context_limit", "当前上下文超过配置上限") from exc
        raise
    if pending.call is None:
        pending.call = ModelCall(phase, pending.messages)
    text = await call_model(loop, pending.call, input_version=pending.input_version)
    if loop.tasks is not None:
        loop.tasks.sync_events()
    if pending.input_version != state.input_version:
        loop.context.record_response(pending.control, text, {"action": "superseded"}, state)
        discard_request(loop)
        state.feedback = ("输入已更新，旧模型响应仅保留为历史；请按最新资料修正受影响产物后重新验收。"
                          "保留原步骤描述，可沿原步骤返工；不同子目标用新 step_id，不能重写历史描述。")
        loop._checkpoint("model.superseded")
        return None
    try:
        decision = loop.policy.parse(phase, text)
    except SchemaMismatch as exc:
        # 能严格解析的 JSON 只是形状或字段不合阶段 schema，可由模型纠正；无法解析的文本仍向上失败。
        # 已保存的响应在崩溃恢复后会再次走到这里，拒绝与清除请求位置在同一检查点提交。
        reject_response(loop, pending.control, text, phase, exc)
        return None
    loop.context.record_response(pending.control, text, decision, state)
    if phase == "verifying":
        if continuation.verification is None:
            raise HarnessError("resume_phase_mismatch", "核验请求缺少候选完成状态")
        continuation.verification.verdict = decision
        # 行动决策在提交时清除纠错说明；verdict 不经过行动分发，在这里清除。
        clear_rejection_feedback(loop)
    else:
        continuation.decision = decision
    continuation.request = None
    loop._checkpoint("model.parsed")
    return decision


def reshapable(phase: str, text: str) -> bool:
    """被适配器拒绝的文本是否只是形状问题：能严格解析为 JSON 值，且所在阶段有纠正路径。

    压缩摘要没有纠正路径，保持原有的失败方式，显式恢复时可以重新请求。
    """
    if phase == "compacting":
        return False
    try:
        json_value(text)
    except ProtocolError:
        return False
    return True


async def call_model(loop: 'AgentLoop', pending: ModelCall, *, input_version: int | None = None) -> str:
    """一次尝试计一次预算；保存过的响应不重发，副作用工具不经过此重试路径。"""
    state = loop._current()
    if pending.response is not None:
        return pending.response
    if pending.retry_code and pending.retry_code.startswith("fatal:"):
        raise HarnessError(pending.retry_code[6:], "已保存的模型请求发生非临时错误，不能自动重试")
    while pending.attempts <= loop.limits.model_retries:
        loop._guard()
        if input_version is not None and input_version != state.input_version:
            raise InputSuperseded()
        if state.model_calls >= loop.limits.max_model_calls:
            raise StopRun(RunStatus.LIMIT_REACHED, "model_call_limit", "模型调用次数已达到上限")
        if pending.attempts:
            loop._emit("model.retrying", {"phase": pending.phase, "attempt": pending.attempts + 1,
                                         "code": pending.retry_code or "response_not_saved"})
            await loop._await_operation(lambda: asyncio.sleep(min(0.1 * 2 ** (pending.attempts - 1), 2.0)),
                                        loop.limits.total_timeout, "retry")
        pending.attempts += 1
        if loop.agents is not None:
            loop.agents.charge_model(loop)
        state.model_calls += 1
        pending.exchange_index = len(state.messages)
        state.messages.append(ModelExchange(pending.phase, pending.messages, None))
        pending.retry_code = None
        loop._checkpoint("model.started")
        loop._emit("model.started", {"phase": pending.phase, "call": state.model_calls,
                                     "estimated_input_tokens": loop.context.estimate(pending.messages)})
        try:
            response = await loop._await_operation(lambda: loop.model.complete(pending.messages),
                                                   loop.limits.model_timeout, "model", input_version=input_version)
        except ModelTransientError as exc:
            pending.retry_code = exc.code
            loop._checkpoint("model.retryable")
            if pending.attempts > loop.limits.model_retries:
                raise
            continue
        except StopRun as exc:
            if exc.code != "model_timeout":
                raise
            pending.retry_code = exc.code
            loop._checkpoint("model.retryable")
            if pending.attempts > loop.limits.model_retries:
                raise
            continue
        except HarnessError as exc:
            if isinstance(exc, ModelRejectedResponse) and reshapable(pending.phase, exc.response.text):
                # 适配器只接受 JSON 对象；能解析但顶层不是对象的回复按正常响应保存，由阶段校验反馈纠正。
                response = exc.response
            else:
                if isinstance(exc, ModelRejectedResponse):
                    state.messages[pending.exchange_index] = ModelExchange(
                        pending.phase, pending.messages, exc.response.text, exc.response.usage)
                pending.retry_code = "fatal:" + exc.code
                loop._checkpoint("model.failed")
                if isinstance(exc, ModelRejectedResponse):
                    loop._emit("model.rejected", {"phase": pending.phase, "call": state.model_calls,
                        "code": exc.code, "usage": asdict(exc.response.usage)})
                raise
        if not isinstance(response, ModelResponse):
            pending.retry_code = "fatal:invalid_model_response"
            loop._checkpoint("model.failed")
            raise HarnessError("invalid_model_response", "模型必须返回含文本与用量的 ModelResponse")
        pending.response = response.text
        state.messages[pending.exchange_index] = ModelExchange(pending.phase, pending.messages, response.text, response.usage)
        loop._checkpoint("model.responded")
        loop._emit("model.finished", {"phase": pending.phase, "call": state.model_calls, "usage": asdict(response.usage)})
        return response.text
    raise HarnessError("model_retry_limit", "当前模型请求的有限重试已用尽；累计调用预算保持不变")
