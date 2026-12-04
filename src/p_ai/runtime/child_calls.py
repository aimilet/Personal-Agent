"""执行已登记的并行/脚本子调用；每项独立授权、持久化、计费并保留未知效果。"""

import asyncio
from dataclasses import asdict
from uuid import uuid4

from p_ai.common.validation import ProtocolError
from p_ai.runtime.control import StopRun
from p_ai.runtime.types import Observation, RunStatus
from p_ai.security.policy import AccessKind
from p_ai.tools.executor import ToolError, ToolOutcome
from p_ai.runtime.references import InputSuperseded


async def execute_child(runtime, name, arguments, index, *, publish=True):
    """相同父调用和序号只对应一个冻结请求，恢复只复用结果或继续明确未开始的工作。"""
    parent, step_id = runtime.current
    prepared = runtime.executor.prepare(name, arguments)
    if name in ("parallel_tools", "exec_script", "wait_script"):
        raise ToolError("nested_orchestration", "编排内部不能递归创建或等待编排任务")
    found = [(key, value) for key, value in runtime.records.calls.items()
             if value["parent"] == parent and value["index"] == index]
    identifier = found[0][0] if found else "s_" + uuid4().hex
    runtime.charge(identifier, name, prepared.arguments, step_id, parent=parent, index=index)
    record = runtime.records.calls[identifier]
    if record["name"] != name or record["arguments"] != prepared.arguments:
        raise ProtocolError("child_changed", "恢复的子调用与已保存请求不一致")
    if record["stage"] == "result":
        return {"call_id": identifier, **record["outcome"]}
    if record["stage"] == "started":
        outcome = ToolOutcome("unknown", error_code="execution_unsettled", message="子调用已经开始但没有结果，必须先检查现场")
        return finish(runtime, identifier, record, outcome, publish)
    if record["input_version"] != runtime.input_version:
        return finish(runtime, identifier, record, ToolOutcome("error", error_code="input_changed", message="用户信息已经变化，旧子调用未执行，请重新决策"), publish)
    authorized = None
    try:
        with runtime.call_scope(identifier, step_id):
            runtime.guard(prepared)
            request, decision = runtime.executor.permission(prepared)
            record["external"] = runtime.external_scope(request) or prepared.tool.access == AccessKind.MCP
            if decision.action == "ask" or record["stage"] == "approval":
                record["stage"] = "approval"
                runtime.checkpoint("child.approval")
            authorized = await runtime.authorize(prepared, force_approval=record["stage"] == "approval")
            if authorized.decision.action == "ask":
                raise StopRun(RunStatus.WAITING_APPROVAL, "approval_required", "子调用仍等待明确批准")
            if record["input_version"] != runtime.input_version:
                raise ToolError("input_changed", "审批期间收到新用户信息，旧子调用未执行")
            async with runtime.semaphore:
                # 只读子调用共享并行槽；其他子调用串行，命令存活期另由 guard 保护。
                if prepared.tool.parallel_safe:
                    return await invoke(runtime, identifier, record, prepared, authorized, publish)
                async with runtime.exclusive:
                    return await invoke(runtime, identifier, record, prepared, authorized, publish)
    except ToolError as exc:
        return finish(runtime, identifier, record, ToolOutcome("error", error_code=exc.code, message=str(exc)), publish)
    except InputSuperseded:
        return finish(runtime, identifier, record, ToolOutcome("error", error_code="input_changed",
                      message="参考资料已更新，旧子调用未执行"), publish)
    finally:
        if authorized is not None:
            runtime.executor.revoke(authorized)


async def invoke(runtime, identifier, record, prepared, authorized, publish):
    """副作用前提交 started；非业务异常也先保存 unknown，再向上收敛取消。"""
    runtime.guard(prepared)
    if record["input_version"] != runtime.input_version:
        raise ToolError("input_changed", "等待执行槽时资料已更新，旧子调用未执行")
    record["stage"] = "started"
    runtime.checkpoint("child.started")
    try:
        timeout = runtime.loop.limits.tool_timeout if runtime.loop is not None else 120
        async with asyncio.timeout(timeout):
            outcome = await runtime.executor.execute(authorized)
    except BaseException:
        finish(runtime, identifier, record, ToolOutcome("unknown", error_code="execution_unsettled",
               message="子调用中断且效果未知，不能自动重跑"), publish)
        raise
    return finish(runtime, identifier, record, outcome, publish)


def finish(runtime, identifier, record, outcome, publish):
    """子调用结果和证据同时提交，wrapper 自己的文本不替代这条事实。"""
    record["stage"], record["outcome"] = "result", asdict(outcome)
    runtime.observe(Observation(identifier, record["step_id"], record["name"], record["arguments"], **asdict(outcome)), publish=publish)
    return {"call_id": identifier, **record["outcome"]}
