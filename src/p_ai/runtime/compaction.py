"""执行宿主主动发起的上下文压缩；复用摘要协议与预算，不推进任务或执行工具。"""

import asyncio
from dataclasses import dataclass
import time

from p_ai.common.validation import HarnessError
from p_ai.context.manager import CompactionDraft, ContextLimit
from p_ai.runtime.continuation import ModelCall
from p_ai.runtime.control import StopRun
from p_ai.runtime.model_step import call_model
from p_ai.runtime.types import Message
from p_ai.sessions.journal import SessionError


@dataclass
class ManualCompaction:
    """保存摘要请求和来源边界，重启后只有再次显式 compact 才继续此操作。"""

    messages: tuple[Message, ...]
    control: Message
    draft: CompactionDraft
    call: ModelCall


def require_idle(loop):
    """完整的工具交互才能压缩；审批、未消费决策和活动代理都保留原续跑位置。"""
    if loop.state is None or loop._active or loop.agent_link.id != "main":
        raise HarnessError("compaction_unavailable", "主动压缩需要一个空闲的主会话")
    if loop._storage_failed:
        raise SessionError("session_io", "会话写入曾失败，请从最后完整检查点恢复")
    if loop.tools.resources.generation is not loop._resource_generation:
        raise HarnessError("compaction_resources_changed", "会话资源已被重置，请重新恢复会话")
    pending = loop.continuation
    if (any(value is not None for value in (pending.tool, pending.request, pending.decision, pending.verification))
            or any(not turn.closed for turn in loop.context.history)
            or loop.tasks is not None and loop.tasks.active
            or loop.agents is not None and any(not task.done() for task in loop.agents.running.values())):
        raise HarnessError("compaction_pending_action", "仍有未完成的模型或工具交互，请先处理或恢复当前操作")


def current_control(loop):
    """按当前任务、计划和扩展事实核算完整输入，不借用较小的增量控制消息。"""
    state = loop._current()
    if loop.tasks is not None:
        state.tool_tasks = loop.tasks.facts()
    return loop.context.control("deciding" if state.plan else "planning", state, full=True)


def result(loop, before, after, *, compacted):
    """结果只含占用与状态，不把回顾内容或压缩模型正文作为 UI 指令。"""
    if not compacted:
        loop._emit("context.manual_compaction_skipped", {"estimated_input_tokens": before})
    return {"status": "compacted" if compacted else "skipped", "before_tokens": before, "after_tokens": after,
        "target_tokens": loop.context_limits.target_tokens, "compactions": loop.state.context_compactions,
        "notice": "token 为当前计数器估算，原始会话记录保留。" if compacted else "可压缩历史不足，模型上下文保持不变。"}


async def perform(loop):
    """绕过自动触发阈值，但复用来源、摘要长度、证据和完整输入目标的全部校验。"""
    context = loop.context
    while True:
        loop._guard()
        pending = loop.manual_compaction
        if pending is not None and context.messages(pending.control)[:-1] != pending.messages[:-1]:
            loop.manual_compaction = pending = None
            loop._checkpoint("context.manual_compaction_replanned")
        if pending is None:
            control = current_control(loop)
            messages = context.messages(control)
            before = context.estimate(messages)
            if not context.prefix or not context.history:
                return result(loop, before, before, compacted=False)
            draft = context.draft_compaction(control, messages)
            if draft is None:
                return result(loop, before, before, compacted=False)
            pending = loop.manual_compaction = ManualCompaction(messages, control, draft,
                ModelCall("compacting", draft.messages))
            loop._checkpoint("context.manual_compaction_prepared")
        # 再次 /compact 是显式恢复，可开始新的有限请求周期；已收到响应始终复用。
        call = pending.call
        if call.response is None and (call.attempts > loop.limits.model_retries or (call.retry_code or "").startswith("fatal:")):
            call.attempts, call.exchange_index, call.retry_code = 0, None, None
        summary = loop.policy.parse("compacting", await call_model(loop, call))
        loop._guard()
        control = current_control(loop)
        try:
            context.apply_compaction(pending.draft, summary, control)
        except ContextLimit as exc:
            changed = context.messages(pending.control)[:-1] != pending.messages[:-1]
            if not changed or exc.code not in {"context_limit", "compaction_no_reduction", "compaction_target_missed"}:
                raise
            loop.manual_compaction = None
            loop._checkpoint("context.manual_compaction_replanned")
            loop._emit("context.compaction_replanned", {"code": exc.code, "reason": "manual"})
            continue
        loop.state.context_compactions += 1
        loop.manual_compaction = None
        after = context.estimate(context.messages(control))
        loop._checkpoint("context.manual_compacted")
        loop._emit("context.compacted", {"reason": "manual", "count": loop.state.context_compactions,
            "through_turn": pending.draft.through_turn, "estimated_input_tokens": after,
            "target_input_tokens": loop.context_limits.target_tokens})
        return result(loop, pending.draft.before_tokens, after, compacted=True)


async def compact(loop):
    """只维护上下文，沿用本轮调用和活动时间额度，不改原任务的状态、交付或计划。"""
    require_idle(loop)
    resources = loop.tools.resources
    owned = resources._owner is loop._resource_owner
    resources.acquire(loop._resource_owner)
    loop._active = True
    loop._cancel.clear()
    loop._accounted_at = time.monotonic()
    loop._budget_paused = False
    loop._deadline = loop._accounted_at + loop.limits.total_timeout - loop.state.active_seconds
    try:
        # 终端订阅由持续会话持有；独立维护命令不打开用户答复或任务补充通道。
        loop._emit("context.manual_compaction_started", {})
        return await perform(loop)
    except SessionError:
        loop._storage_failed = True
        raise
    except StopRun as exc:
        loop._emit("context.manual_compaction_stopped", {"code": exc.code})
        raise HarnessError(exc.code, str(exc)) from exc
    except asyncio.CancelledError:
        loop._emit("context.manual_compaction_stopped", {"code": "caller_cancelled"})
        raise
    except HarnessError as exc:
        # 无效摘要留在原始模型记录中；下一次显式命令可以重新生成，不能自动修补。
        loop.manual_compaction = None
        if exc.code != "event_sink_error":
            loop._emit("context.manual_compaction_failed", {"code": exc.code})
        raise
    except Exception as exc:
        # 与任务循环使用相同的组件异常边界，原异常正文不能直接进入 CLI 或日志。
        loop.manual_compaction = None
        loop._emit("context.manual_compaction_failed", {"code": "runtime_error"})
        raise HarnessError("runtime_error", "主动压缩发生未处理的组件错误") from exc
    finally:
        loop._account_time()
        loop._active = False
        try:
            if not loop._storage_failed:
                loop._checkpoint("context.manual_compaction_suspended")
        finally:
            if not owned:
                resources.release(loop._resource_owner)
