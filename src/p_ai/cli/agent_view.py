"""子代理复用唯一终端输入源；视图只读，问题交主代理，审批按原请求回到来源运行时。"""

from p_ai.common.validation import bounded_text
from p_ai.tools.executor import ToolError


class AgentBroker:
    """每个子代理的输入代理仅做路由，不注册第二个 stdin reader。"""

    def __init__(self, parent, identifier):
        """绑定根 Broker 与宿主分配的 ID，调用方不能改变来源身份。"""
        self.parent, self.id, self.runtime = parent, identifier, None

    @property
    def connected(self):
        """根终端关闭后所有子审批保持等待，不自行推断用户答复。"""
        return bool(self.parent and self.parent.connected)

    def start(self, runtime):
        """子生命周期不会替换根运行时或终端输入目标。"""
        self.runtime = runtime

    async def approve(self, request):
        """原始冻结请求交给全局审批 ID，不经过主模型重新描述。"""
        if self.parent is None:
            return None
        return await self.parent.approve_for(self.runtime, request, self.id)

    def deliver(self, runtime):
        """子消息只由 Supervisor 的 update_agent 通道投递，终端没有直接答复入口。"""
        return None

    def show_questions(self, runtime):
        """完整问题已经保存在子日志，主代理会收到状态事件并决定如何回答。"""
        return None

    def close(self):
        """子代理结束不关闭整个终端，也不取消兄弟的审批 future。"""
        return None

    def invalidate(self):
        """主代理更新要求时撤销该分支的过期询问，兄弟请求保持原样。"""
        if self.parent is not None:
            self.parent.invalidate(self.runtime)


def select_view(broker, identifier, offset=None):
    """切换展示来源，输入权限保持根代理专属；接受名称作为用户界面的快捷标识。"""
    supervisor = broker.runtime.supervisor if broker.runtime else None
    if supervisor is None:
        raise ToolError("agents_disabled", "当前会话未启用多代理")
    if identifier != "main" and identifier not in supervisor.loops:
        matches = [key for key, value in supervisor.records.children.items() if value["name"] == identifier]
        if matches:
            identifier = matches[0]
        else:
            from p_ai.cli.history_view import archived_agent
            state, context, path = archived_agent(supervisor, identifier)
            show_record(broker, identifier, state, context, path, offset)
            return
    if identifier not in supervisor.loops or supervisor.loops[identifier].state is None:
        raise ToolError("agent_starting", "子代理正在初始化，请稍后查看")
    loop = supervisor.loops[identifier]
    show_record(broker, identifier, loop.state, loop.context, loop.session.journal.path, offset)


def show_record(broker, identifier, state, context, path, offset):
    """活动与历史代理使用相同有界只读视图，切换不会向主模型发送记录。"""
    rows = [message for turn in (*context.archive, *context.history) for message in turn.messages]
    if offset is not None and (not offset.isascii() or not offset.isdigit() or len(offset) > 8 or int(offset) > len(rows)):
        raise ToolError("invalid_offset", "记录页偏移无效")
    start = int(offset) if offset is not None else max(0, len(rows) - 8)
    broker.view_id = identifier
    broker.view_count = len(rows)
    broker.show("代理记录", {"agent_id": identifier, "read_only": identifier != "main",
        "status": state.status.value, "session": str(path),
        "offset": start, "total_messages": len(rows), "next_offset": start + 8 if start + 8 < len(rows) else None,
        "messages": [{"role": item.role, "content": item.content[:4000]} for item in rows[start:start + 8]],
        "notice": "完整记录位于该代理的 JSONL；/agent main 返回主代理，审批命令在所有视图可用。"})


def show_agents(broker):
    """UI 查看不会向模型上下文写入消息，也不会把报告标记为模型已读。"""
    supervisor = broker.runtime.supervisor if broker.runtime else None
    if supervisor is None:
        raise ToolError("agents_disabled", "当前会话未启用多代理")
    broker.show("代理列表", {"main": supervisor.root.state.status.value,
        "agents": [{"id": key, "name": record["name"], "status": record["status"]}
                   for key, record in supervisor.records.children.items()], "current_view": broker.view_id,
        "previous_turns": [{"turn": index + 1, "agent_ids": list(item.agents)[:16], "total": len(item.agents)}
                           for index, item in enumerate(supervisor.root.conversation.history)
                           if item.agents and index >= len(supervisor.root.conversation.history) - 10]})


def root_message(broker, message):
    """新增用户要求只提交给主代理，主模型通过 update_agent 显式同步相关子任务。"""
    bounded_text(message, "用户补充要求", 16_384)
    runtime, loop = broker.runtime, broker.runtime.loop
    if len(loop.state.user_answers) >= 16:
        raise ToolError("answer_limit", "主会话补充信息次数已达到上限")
    loop.state.user_answers.append(message)
    from p_ai.runtime.references import advance_input
    advance_input(loop)
    loop.context.record_task_event({"type": "user_update", "message": message})
    loop.continuation.decision, loop.continuation.verification = None, None
    runtime.waiting = False
    runtime.checkpoint("user.updated")
    broker.invalidate(runtime)
    runtime.wake.set()


def activity(broker, loop, reason):
    """当前只读视图追加新消息或压缩提示，输出经根 Broker 转义与脱敏。"""
    if broker.view_id == "main" or broker.view_id != loop.agent_link.id:
        return
    rows = [message for turn in (*loop.context.archive, *loop.context.history) for message in turn.messages]
    if len(rows) > broker.view_count:
        broker.show("子代理新增记录", {"agent_id": broker.view_id,
            "messages": [{"role": item.role, "content": item.content[:4000]} for item in rows[broker.view_count:][-8:]]})
        broker.view_count = len(rows)
    if reason == "context.compacted":
        broker.show("子代理上下文已压缩", {"agent_id": broker.view_id, "count": loop.state.context_compactions})
