"""验证计划和行动决策；工具执行与持久核验由独立阶段负责。"""

from dataclasses import replace
from typing import Any

from p_ai.runtime.continuation import ToolCall, Verification
from p_ai.runtime.plan_feedback import PlanError, clear_rejection_feedback, reject_decision
from p_ai.runtime.types import PlanStep, RunStatus, StepStatus
from p_ai.common.validation import ProtocolError, SchemaMismatch


def dispatch(loop, decision: dict[str, Any]) -> None:
    """计划冲突、未注册工具和参数不合 schema 反馈给模型重新决策；其余协议、权限及存储错误保持原有边界。"""
    try:
        apply_decision(loop, decision)
    except PlanError as exc:
        reject_decision(loop, decision, exc)


def apply_decision(loop, decision: dict[str, Any]) -> None:
    """校验并提交唯一行动，先保存续跑位置，下一轮才执行有副作用的工具。"""
    state = loop._current()
    previous = {step.id: step.status for step in state.plan}
    action = decision["action"]
    if action == "plan" and not state.plan:
        initial_plan(loop, decision)
    elif action == "request_input":
        state.pending_question = decision["question"]
        if loop.tasks is not None and (any(q["status"] == "pending" for q in loop.tasks.records.questions.values())
                or loop.agents is not None and loop.agent_link.id == "main" and loop.agents.finish_blocked()):
            loop.tasks.waiting = True
        else:
            loop._finish(RunStatus.WAITING_INPUT, "input_required", "等待必要的用户信息")
    else:
        plan = progress(loop, decision)
        if action == "update_plan":
            replan(loop, decision, plan)
        elif action == "call_tool":
            step_id = decision["step_id"]
            step = next((item for item in plan if item.id == step_id), None)
            if step is None:
                raise PlanError("inactive_step", "工具调用关联的步骤不在当前计划中")
            prepared = prepare_tool(loop, decision)
            # completed 是可修正的进度判断；继续工作先重开步骤，授权和真实执行仍交给工具阶段。
            state.plan = [replace(item, status=StepStatus.IN_PROGRESS) if item.id == step_id else item for item in plan]
            loop.continuation.tool = ToolCall(loop.call_id(len(state.observations) + 1), step_id, prepared.tool.name, prepared.arguments)
            loop.continuation.tool.input_version = state.input_version
            state.phase = "authorizing"
        elif action == "propose_finish":
            check_evidence(loop, decision["evidence_ids"])
            state.plan = plan
            loop.continuation.verification = Verification(decision)
            state.phase = "verifying"
        else:
            raise ProtocolError("invalid_action", "当前阶段不能执行此类决策")
    clear_rejection_feedback(loop)
    loop.continuation.decision = None
    loop._checkpoint("decision.applied")
    reopened = [step.id for step in state.plan
                if previous.get(step.id) == StepStatus.COMPLETED and step.status != StepStatus.COMPLETED]
    if reopened:
        loop._emit("plan.steps_reopened", {"step_ids": reopened, "action": action})


def prepare_tool(loop, decision: dict[str, Any]):
    """工具名未注册或参数不合 schema 时工具尚未执行，可由模型在原预算内纠正；JSON 边界等其他协议错误照常失败。"""
    try:
        return loop.tools.prepare(decision["tool"], decision["arguments"])
    except ProtocolError as exc:
        if exc.code not in ("unknown_tool", "schema_mismatch"):
            raise
        raise PlanError(exc.code, str(exc), exc.violations if isinstance(exc, SchemaMismatch) else None) from None


def initial_plan(loop, decision: dict[str, Any]) -> None:
    """固定初始完成条件；后续计划修订只能修改执行步骤。"""
    state = loop._current()
    steps = unique_steps(decision["steps"])
    state.plan = [PlanStep(item["id"], item["description"]) for item in steps]
    state.criteria = tuple(dict.fromkeys((*state.task.acceptance_criteria, *decision["success_criteria"])))
    state.plan_revision = 1
    state.phase = "deciding"
    loop._emit("plan.created", {"revision": 1, "steps": len(state.plan)})


def unique_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """额外检查 schema 无法表达的步骤标识唯一性。"""
    if len({step["id"] for step in steps}) != len(steps):
        raise PlanError("duplicate_step", "计划步骤标识不能重复")
    return steps


def check_evidence(loop, ids: list[str]) -> tuple[str, ...]:
    """进度与交付只能引用执行器已经产生的观测。"""
    known = {item.call_id for item in loop._current().observations}
    if loop.agent_link.id != "main" or loop.conversation.number > 1:
        known.update(loop.tools.resources.observations)
    if loop.tasks is not None:
        known.update(item.call_id for item in loop.tasks.records.observations)
    if not set(ids).issubset(known):
        raise PlanError("unknown_evidence", "决策引用了不存在的执行证据")
    return tuple(ids)


def progress(loop, decision: dict[str, Any]) -> list[PlanStep]:
    """先验证所有更新再返回新计划，非法决策不能留下半次状态修改。"""
    steps = {step.id: step for step in loop._current().plan}
    seen: set[str] = set()
    for update in decision.get("progress", []):
        step_id = update["step_id"]
        if step_id not in steps or step_id in seen:
            raise PlanError("invalid_progress", "进度更新的步骤不存在或重复")
        seen.add(step_id)
        status = StepStatus(update["status"])
        previous = steps[step_id]
        evidence = check_evidence(loop, update["evidence_ids"])
        steps[step_id] = replace(previous, status=status,
                                 evidence_ids=tuple(dict.fromkeys((*previous.evidence_ids, *evidence))))
    return list(steps.values())


def replan(loop, decision: dict[str, Any], plan: list[PlanStep]) -> None:
    """保留完成项及标识含义，撤下的未完成项保存在运行历史中。"""
    state = loop._current()
    existing = {step.id: step for step in plan}
    retired = {step.id for step in state.retired_steps}
    specs = unique_steps(decision["steps"])
    retained = {item["id"] for item in specs}
    if any(step.status == StepStatus.COMPLETED and step.id not in retained for step in plan):
        raise PlanError("completed_step_removed", "重规划必须保留已完成步骤")
    revised: list[PlanStep] = []
    for item in specs:
        step_id = item["id"]
        if step_id in retired:
            raise PlanError("retired_step_reused", "已撤下的步骤标识不能用于新的计划项")
        if step_id in existing:
            if item["description"] != existing[step_id].description:
                raise PlanError("step_meaning_changed", "改变步骤含义时需要使用新的标识")
            revised.append(existing[step_id])
        else:
            revised.append(PlanStep(step_id, item["description"]))
    state.retired_steps.extend(step for step in plan if step.id not in retained)
    state.plan = revised
    state.plan_revision += 1
    state.feedback = "计划已调整：" + decision["reason"]
    state.phase = "deciding"
    loop._emit("plan.updated", {"revision": state.plan_revision, "steps": len(revised)})
