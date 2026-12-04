"""核验候选交付并保存逐项结果；恢复不会把语义核验误投递给行动分发器。"""

from dataclasses import asdict
from typing import TYPE_CHECKING

from p_ai.runtime.model_step import request
from p_ai.runtime.tool_step import recovery_blocked
from p_ai.runtime.types import CheckResult, RunStatus, StepStatus
from p_ai.common.validation import HarnessError, json_snapshot

if TYPE_CHECKING:
    from p_ai.runtime.loop import AgentLoop


def reject(loop: 'AgentLoop', feedback: str) -> None:
    """核验不通过回到决策，不保留可误用的候选完成或过期检查。"""
    state = loop._current()
    state.feedback, state.phase = feedback, "deciding"
    loop.continuation.verification = None
    loop._checkpoint("finish.rejected")
    loop._emit("finish.rejected", {})


async def verify(loop: 'AgentLoop') -> None:
    """必需程序检查是宿主注册的纯检查；完成的检查和模型 verdict 均可直接复用。"""
    state, pending = loop._current(), loop.continuation.verification
    if loop.tasks is not None and loop.tasks.finish_blocked():
        reject(loop, "仍有后台工作、未读终态或必要待答问题，请先获取真实结果")
        return
    if recovery_blocked(loop):
        reject(loop, "仍有未检查或未获用户确认的未知效果，不能宣布完成")
        return
    if any(step.status != StepStatus.COMPLETED for step in state.plan):
        reject(loop, "仍有未完成的计划项，请核对实际进度后继续")
        return
    for check in loop.checks[len(pending.results):]:
        snapshot, proposed = state.snapshot(), json_snapshot(pending.candidate)
        if loop.tasks is not None:
            snapshot["child_observations"] = [asdict(item) for item in loop.tasks.records.observations]
        result = await loop._await_operation(lambda: check.evaluate(snapshot, proposed), loop.limits.tool_timeout, "check")
        if loop.continuation.verification is not pending:
            return
        if not isinstance(result, CheckResult):
            raise HarnessError("invalid_check_result", "程序检查没有返回 CheckResult")
        pending.results.append(result)
        loop._checkpoint("check.result")
        loop._emit("check.finished", {"name": check.name, "passed": result.passed})
    failures = [item.detail for item in pending.results if not item.passed]
    if failures:
        reject(loop, "必需检查未通过：\n" + "\n".join(failures))
        return
    if pending.verdict is None:
        await request(loop, "verifying", pending.candidate, [asdict(item) for item in pending.results])
        if loop.continuation.verification is not pending or pending.verdict is None:
            return
    if not pending.verdict["approved"]:
        reject(loop, pending.verdict["feedback"])
        return
    loop._guard()
    if loop.tasks is not None and loop.tasks.finish_blocked():
        reject(loop, "核验期间出现新的后台状态或子代理报告，请先读取结果")
        return
    state.final_answer = pending.candidate["answer"]
    loop.continuation.verification = None
    loop._finish(RunStatus.COMPLETED, "goal_satisfied", "完成条件已经核验")
    loop._checkpoint("run.completed")
