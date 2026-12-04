"""处理提交前可纠正的决策错误（回复不合阶段 schema、计划冲突、未注册工具、参数不合 schema）；记录拒绝事实并清除坏决策，不执行工具或改写证据。"""

from p_ai.common.validation import HarnessError, ProtocolError, SchemaMismatch, json_value


class PlanError(ProtocolError):
    """决策与已有计划或已注册工具声明不一致，需要模型重新决策；仅在动作尚未提交时抛出。"""

    def __init__(self, code: str, message: str, violations: list[dict] | None = None) -> None:
        """violations 是参数校验给出的违规位置，只含字段名和 schema 侧约束。"""
        super().__init__(code, message)
        self.violations = violations


FEEDBACK_PREFIX = "上一条决策被拒绝 ["

HINTS = {
    "inactive_step": "使用当前计划中存在的 step_id；若需要新步骤，先 update_plan。已完成步骤可以直接继续工作。",
    "invalid_progress": "progress 中的 step_id 必须已存在且不能重复；新增步骤先加入计划，下一次决策再更新进度。",
    "duplicate_step": "每个计划步骤必须使用不同的 id，请重新提交没有重复标识的计划。",
    "unknown_evidence": "只引用实际收到的观测 call_id；缺少依据时先取得真实结果，不能编造证据。",
    "completed_step_removed": "保留已完成步骤的记录；需要返工可将其重新标为 in_progress，也可直接对该步骤调用工具。",
    "retired_step_reused": "已撤下的步骤标识仍属于历史；新增步骤请使用未占用的 id。",
    "step_meaning_changed": "同一 id 保留原描述；不同含义的步骤请使用新 id，旧记录不能被改写为新的工作。",
    "unknown_tool": "tool 必须是工具目录中已注册的名称；改用已列出的工具完成这一步。",
    "schema_mismatch": "按该工具声明的参数 schema 重新给出 arguments：只使用已声明的字段，不需要的可选字段直接省略而不是填 null，"
                       "补齐必填字段并满足类型与取值范围；violations 列出了违规位置。",
}


ACTIONS = frozenset({"plan", "call_tool", "update_plan", "request_input", "propose_finish"})
RESPONSE_HINT = ("只输出一个符合当前 phase 对应 response_schemas 的 JSON 对象本身：planning 与 deciding 必须带 action，"
                 "verifying 只有 approved 和 feedback；不要把对象放进数组或包在其他字段里，也不要添加 schema 之外的字段。"
                 "violations 列出了具体的违规位置。")


def current_plan(state) -> list[dict]:
    """拒绝反馈附带宿主的真实步骤状态，模型不必凭记忆重建计划。"""
    return [{"id": step.id, "status": step.status.value} for step in state.plan]


def reject_response(loop, control, text: str, phase: str, error: SchemaMismatch) -> None:
    """回复能严格解析为 JSON 但形状或字段不符合阶段 schema：原文与拒绝一起留档并清除请求位置，在原预算内重新请求同一阶段。

    与 reject_decision 的区别是此时还没有形成决策；核验阶段保留候选与已完成的检查结果，只重新取 verdict。
    """
    state, pending = loop._current(), loop.continuation
    value = json_value(text)
    action = value.get("action") if type(value) is dict else None
    # 事件日志只含安全元数据：action 取自模型原文，只有属于封闭动作集合时才记录。
    feedback = {"type": "decision_error", "action": action if type(action) is str and action in ACTIONS else None,
        "phase": phase, "code": error.code, "message": str(error), "correction": RESPONSE_HINT,
        "violations": error.violations, "current_plan": current_plan(state),
        "notice": "本次回复未被采纳，其中的动作与进度更新均未应用，工具未执行；请重新输出完整的对象。"}
    loop.context.record_response(control, text, {"action": "rejected"}, state)
    loop.context.record_decision_error(feedback)
    state.feedback = f"{FEEDBACK_PREFIX}{error.code}]：{error}。{RESPONSE_HINT} 本次回复未被采纳。"
    pending.request = None
    loop._checkpoint("decision.rejected")
    loop._emit("decision.rejected", {"code": error.code, "action": feedback["action"], "phase": phase})


def reject_decision(loop, decision, error: PlanError) -> None:
    """将完整拒绝和清除续跑位置一起提交，恢复后不会反复执行相同的坏决策。"""
    pending = loop.continuation
    if any(item is not None for item in (pending.tool, pending.request, pending.verification)):
        raise HarnessError("decision_recovery_conflict", "计划纠错不能覆盖已有工具、模型请求或核验位置")
    state = loop._current()
    correction = HINTS[error.code]
    feedback = {"type": "decision_error", "action": decision["action"], "code": error.code,
        "message": str(error), "correction": correction,
        "current_plan": current_plan(state),
        "notice": "本次决策及其中的进度更新均未应用，工具未执行；请依据当前计划和真实观测重新决策。"}
    if error.violations:
        feedback["violations"] = error.violations
    loop.context.record_decision_error(feedback)
    state.feedback = f"{FEEDBACK_PREFIX}{error.code}]：{error}。{correction} 本次动作与进度更新均未应用。"
    state.phase = "deciding" if state.plan else "planning"
    pending.decision = None
    loop._checkpoint("decision.rejected")
    loop._emit("decision.rejected", {"code": error.code, "action": decision["action"], "phase": state.phase})


def clear_rejection_feedback(loop) -> None:
    """接受新动作后清除带专用前缀的活动纠错说明，避免旧错误在压缩后重新成为待办。"""
    state = loop._current()
    if state.feedback is not None and state.feedback.startswith(FEEDBACK_PREFIX):
        state.feedback = None
