"""在代理边界投递简略状态和后续要求；子历史只留自己的上下文，报告可供主代理核验。"""

import time

from p_ai.agents.actions import public_record
from p_ai.agents.types import TERMINAL
from p_ai.runtime.types import Observation, RunStatus
from p_ai.tools.executor import ToolError
from p_ai.tools.interaction import answer_question


def update_record(supervisor, loop, reason):
    """高频边界只更新内存进度，状态变化或提问立即持久通知主代理。"""
    if loop is supervisor.root or loop.state is None:
        return
    record = supervisor.records.children[loop.agent_link.id]
    from p_ai.agents.lifecycle import short
    status = loop.state.status.value
    if status in TERMINAL:
        return  # 终态等子循环清理完工具进程后再生成完整报告。
    if loop.tasks.approval_waiters and not loop.tasks.active:
        status = "waiting_approval"
    elif loop.tasks.waiting and not loop.tasks.active:
        status = "waiting_input"
    changed = status != record["status"] or reason in {"question.created", "question.answered", "agent.update_applied"}
    record.update(status=status, phase=loop.state.phase, last_activity=time.time(),
                  model_calls=loop.state.model_calls, tool_calls=loop.tasks.records.call_count)
    record["progress"] = {"completed": sum(step.status.value == "completed" for step in loop.state.plan),
        "total": len(loop.state.plan), "current": next((short(step.description, 256) for step in loop.state.plan
                                                       if step.status.value == "in_progress"), None)}
    record["questions"] = [{"id": key, "title": short(value["title"], 512), "options": [short(item, 128) for item in value["options"]]}
                           for key, value in loop.tasks.records.questions.items() if value["status"] == "pending"][:3]
    if loop.state.pending_question and not record["questions"]:
        record["questions"] = [{"id": None, "title": short(loop.state.pending_question, 512), "options": []}]
    if changed:
        supervisor.records.notifications[record["id"]] = {"kind": "status"}
        supervisor.save("agents.status_changed")
        supervisor.changed.set()
        supervisor.root.tasks.wake.set()
    broker = supervisor.root.tasks.broker
    if broker is not None and hasattr(broker, "activity"):
        broker.activity(loop, reason)


def deliver_updates(supervisor, child):
    """先保存子消费记录，再确认根操作；崩溃重送相同消息不会重复改变输入版本。"""
    identifier = child.agent_link.id
    for key, operation in supervisor.records.operations.items():
        if operation["name"] != "update_agent" or identifier not in operation["agent_ids"] or operation["done"]:
            continue
        if key not in child.agent_link.applied_updates:
            args = operation["arguments"]
            if len(child.state.user_answers) >= 16:
                raise ToolError("answer_limit", "子代理补充信息次数已达到上限")
            # 后续文本始终是数据，不能被当成系统规则或审批批准。
            child.agent_link.applied_updates.append(key)
            child.continuation.decision, child.continuation.verification = None, None
            if args.get("question_id"):
                answer_question(child.tasks, args["question_id"], args["message"])
            else:
                child.state.user_answers.append(args["message"])
                from p_ai.runtime.references import advance_input
                advance_input(child)
                child.context.record_task_event({"type": "agent_update", "message_id": key, "message": args["message"]})
                child.tasks.waiting = False
            if child.state.status == RunStatus.WAITING_INPUT and not any(
                    question["status"] == "pending" for question in child.tasks.records.questions.values()):
                child.state.status, child.state.pending_question = RunStatus.RUNNING, None
            child._checkpoint("agent.update_applied")
            if child.tasks.broker is not None and hasattr(child.tasks.broker, "invalidate"):
                child.tasks.broker.invalidate()
        operation["done"] = True
        supervisor.save("agents.update_delivered")


def deliver(supervisor, loop):
    """主代理收到有界状态或报告，子代理只收到主代理显式下发的消息。"""
    if loop is not supervisor.root:
        deliver_updates(supervisor, loop)
        return
    if supervisor.error is not None:
        raise supervisor.error
    for identifier in list(supervisor.records.notifications):
        event = supervisor.records.notifications.pop(identifier)
        record = supervisor.records.children[identifier]
        if record["status"] in TERMINAL and not record["published"] and record["report"] is not None:
            record["published"] = True
            unknown = record["report"]["unknown_effects"]
            loop.tasks.observe(Observation(record["report_id"], record["step_id"], "spawn_agents",
                {"agent_id": identifier}, "unknown" if unknown else "success" if record["status"] == "completed" else "error",
                public_record(record)))
            child = supervisor.loops.get(identifier)
            if unknown and child is not None:
                loop.continuation.unknown_external |= child.continuation.unknown_external
        elif record["status"] not in TERMINAL:
            loop.context.record_task_event({"type": "agent_status", "reason": event["kind"], "agent": public_record(record)})
        supervisor.save("agents.event_delivered")
