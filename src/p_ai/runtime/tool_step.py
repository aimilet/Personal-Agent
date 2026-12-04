"""工具阶段的持久化状态机；未知结果只交由现场检查，绝不自动重复副作用。"""

import asyncio
import json
from dataclasses import asdict
import time
from typing import TYPE_CHECKING

from p_ai.runtime.continuation import ToolCall
from p_ai.runtime.control import StopRun
from p_ai.runtime.types import Observation, RunStatus
from p_ai.security.policy import AccessKind
from p_ai.sessions.journal import SessionError
from p_ai.tools.executor import AuthorizedTool, PreparedTool, ToolOutcome
from p_ai.agents.types import AGENT_TOOLS
from p_ai.runtime.references import InputSuperseded

if TYPE_CHECKING:
    from p_ai.runtime.loop import AgentLoop


def record_unknown(loop: 'AgentLoop') -> None:
    """开始已落盘但没有结果：保留 unknown 观测，后续不得自动沿用原调用。"""
    pending = loop.continuation.tool
    if pending is None or pending.stage != "started":
        return
    if loop.tasks is not None and pending.name in {"parallel_tools", *AGENT_TOOLS}:
        return  # 编排本身无副作用；子调用按各自已保存阶段继续，绝不重跑 started 子调用。
    continuation, state = loop.continuation, loop._current()
    scope = pending.approved_request
    continuation.unknown_calls.append(pending.call_id)
    root = loop.tools.permissions.root if loop.tools.permissions else None
    # 未知联网或工作区外操作无法只靠本地文件检查确认，需要用户核对外部现场。
    continuation.unknown_external |= (loop.tasks.external_scope(scope) if loop.tasks is not None and scope else bool(scope and (scope.network or scope.read_paths or scope.write_paths
                                        or (root is not None and not scope.resolved_path.startswith(str(root) + "/")
                                            and scope.resolved_path != str(root) and scope.kind != AccessKind.LOCAL))))
    continuation.inspected = False
    # REMOTE 与 MCP 都保留原冻结请求，可信宿主才能按调用身份核对，其他 unknown 仍需现场检查。
    frozen = {"request": json.loads(json.dumps(asdict(scope)))} if scope and scope.kind in (AccessKind.REMOTE, AccessKind.MCP) else None
    pending.outcome = ToolOutcome("unknown", output=frozen, error_code="execution_unsettled",
                                 message="已记录执行开始但没有可复用结果，外部效果未知；必须先检查现场，再决定下一步")
    pending.stage = "result"
    state.feedback = (f"调用 {pending.call_id} 的效果未知，不能自动重放。先用文件、目录、搜索或 Git 工具检查当前现场。"
                      + ("外部效果还需要用户明确确认。" if continuation.unknown_external else ""))
    loop._checkpoint("tool.unknown")
    consume_result(loop)


def recovery_blocked(loop: 'AgentLoop') -> bool:
    """历史 unknown 保留原样；检查/确认只解除后续副作用门槛，不伪造成功结果。"""
    continuation = loop.continuation
    from p_ai.runtime.effects import resolved_calls
    unresolved = set(continuation.unknown_calls) - resolved_calls(loop)
    return bool(unresolved and (not continuation.inspected or continuation.unknown_external))


def consume_result(loop: 'AgentLoop') -> None:
    """将已提交结果恰好消费一次，重新打开文件的恢复路径也不调用原工具。"""
    pending, state = loop.continuation.tool, loop._current()
    if pending is None or pending.outcome is None:
        raise RuntimeError("工具结果尚未提交")
    observation = Observation(pending.call_id, pending.step_id, pending.name, pending.arguments, **asdict(pending.outcome))
    state.observations.append(observation)
    loop.context.record_observation(observation)
    if loop.tasks is not None and pending.name == "apply_patch":
        loop.tasks.patch_unsettled(pending.call_id)
    if loop.tools.is_inspection(pending.name) and observation.status == "success" and loop.continuation.unknown_calls:
        loop.continuation.inspected = True
        state.feedback = "已经取得新的现场检查结果；请依据现状决定下一步，历史 unknown 不等于原操作失败。"
    loop.continuation.tool = None
    state.phase = "deciding"
    loop._checkpoint("tool.applied")
    loop._emit("tool.finished", {"call_id": pending.call_id, "status": observation.status})


async def advance_tool(loop: 'AgentLoop') -> None:
    """给根工具绑定宿主调用身份；子任务不能由模型自行指定归属。"""
    if loop.tasks is None:
        return await _advance_tool(loop)
    pending = loop.continuation.tool
    with loop.tasks.call_scope(pending.call_id, pending.step_id):
        loop.tasks.charge(pending.call_id, pending.name, pending.arguments, pending.step_id)
        if pending.stage == "started" and pending.name in {"parallel_tools", *AGENT_TOOLS}:
            pending.stage = "prepared"
        return await _advance_tool(loop)


async def _advance_tool(loop: 'AgentLoop') -> None:
    """prepared/approval/authorized 可按权限继续，started 只能收敛为未知，result 直接复用。"""
    pending, state = loop.continuation.tool, loop._current()
    if pending.stage == "started":
        record_unknown(loop)
        return
    if pending.stage == "result":
        consume_result(loop)
        return
    if pending.input_version != state.input_version:
        pending.outcome = ToolOutcome("error", error_code="input_changed", message="任务信息已更新，旧工具请求未执行，请重新决策")
        pending.stage = "result"
        pending.approved_request, pending.explicit_approval = None, False
        loop._checkpoint("tool.superseded")
        consume_result(loop)
        return
    prepared = loop.tools.prepare(pending.name, pending.arguments)
    controls = pending.name == "read_reference" or loop.tasks is not None and (pending.name in {"parallel_tools", "exec_script", "wait_script", "request_user_input_async", *AGENT_TOOLS}
        or pending.name == "write_stdin" and not pending.arguments.get("chars") and not pending.arguments.get("close_stdin"))
    if recovery_blocked(loop) and prepared.tool.access != AccessKind.READ and not controls:
        pending.outcome = ToolOutcome("error", error_code="recovery_inspection_required",
                                     message="存在效果未知的调用，先检查现场；外部效果需用户确认后才能执行后续修改")
        pending.stage = "result"
        loop._checkpoint("tool.blocked_for_recovery")
        consume_result(loop)
        return
    authorized = None
    try:
        if pending.stage == "authorized" and pending.approved_request is not None:
            authorized = loop.tools.restore_authorization(prepared, pending.approved_request, pending.explicit_approval)
        if authorized is None:
            authorized = await authorize(loop, prepared, pending)
        if loop.tasks is not None:
            loop.tasks.sync_events()
        if pending.input_version != state.input_version:
            raise InputSuperseded()
        if authorized.decision.action == "ask":
            state.pending_question = f"工具 {pending.name}（{pending.call_id}）仍待批准；恢复时会再次展示具体范围。"
            loop._finish(RunStatus.WAITING_APPROVAL, "approval_required", "等待用户明确批准当前操作")
            loop._checkpoint("tool.waiting_approval")
            return
        if authorized.decision.action == "deny":
            pending.outcome = await loop.tools.execute(authorized)
        else:
            pending.approved_request, pending.explicit_approval = authorized.request, authorized.explicit_approval
            pending.stage = "authorized"
            loop._checkpoint("tool.authorized")
            loop._guard()
            if pending.input_version != state.input_version:
                raise InputSuperseded()
            pending.stage, state.phase = "started", "executing"
            # 必须先 fsync，再进入 handler；其间崩溃也只能保守地标记结果未知。
            loop._checkpoint("tool.started")
            loop._emit("tool.started", {"call_id": pending.call_id, "tool": pending.name})
            pending.outcome = await loop._await_operation(lambda: loop.tools.execute(authorized), loop.limits.tool_timeout, "tool")
        pending.stage = "result"
        loop._checkpoint("tool.result")
    except SessionError:
        raise  # 记录通道坏掉后不能再用新的检查点掩盖失败。
    except StopRun as exc:
        if pending.name == "parallel_tools" and exc.status == RunStatus.WAITING_APPROVAL:
            raise
        record_unknown(loop)
        raise
    except (Exception, asyncio.CancelledError):
        record_unknown(loop)
        raise
    finally:
        if authorized is not None:
            loop.tools.revoke(authorized)
    consume_result(loop)


async def authorize(loop: 'AgentLoop', prepared: PreparedTool, pending: ToolCall) -> AuthorizedTool:
    """只有人工确认不计活动时间；EOF 保留待审批，取消不进入 handler。"""
    loop._guard()
    scope, decision = loop.tools.permission(prepared)
    waiting = decision.action == "ask" or pending.stage == "approval"
    if not waiting:
        return await loop.tools.authorize(prepared)
    pending.stage = "approval"
    loop._current().phase = "authorizing"
    loop._checkpoint("tool.approval")
    loop._emit("permission.requested", {"call_id": pending.call_id, "kind": scope.kind.value})
    loop._account_time()
    started = time.monotonic()
    operation = asyncio.create_task((loop.tasks or loop.tools).authorize(prepared, force_approval=True))
    cancellation = asyncio.create_task(loop._reference_wake.wait())
    authorized = None
    superseded = False
    try:
        done, _ = await asyncio.wait((operation, cancellation), return_when=asyncio.FIRST_COMPLETED)
        if operation in done:
            authorized = operation.result()
        if loop._cancel.is_set():
            raise StopRun(RunStatus.CANCELLED, "user_cancelled", "等待权限确认时取消了运行")
        if cancellation in done or pending.input_version != loop.state.input_version:
            superseded = True
            raise InputSuperseded()
        loop._emit("permission.resolved", {"call_id": pending.call_id, "decision": authorized.decision.action,
                                           "kind": scope.kind.value, "code": authorized.decision.code})
        return authorized
    except BaseException:
        if authorized is not None:
            loop.tools.revoke(authorized)
        raise
    finally:
        if loop.tasks is None:
            loop._deadline += time.monotonic() - started
            loop._accounted_at = time.monotonic()
        else:
            loop._account_time()
        for child in (operation, cancellation):
            if not child.done():
                child.cancel()
        results = await asyncio.gather(operation, cancellation, return_exceptions=True)
        if (loop._cancel.is_set() or asyncio.current_task().cancelling() or superseded) and isinstance(results[0], AuthorizedTool):
            loop.tools.revoke(results[0])
