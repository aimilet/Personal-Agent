"""读取同一会话过去轮次的子代理记录；不恢复执行、不修复文件，也不调用模型。"""

from p_ai.sessions.journal import SessionError, SessionJournal
from p_ai.sessions.state import SessionStore
from p_ai.tools.executor import ToolError


def archived_agent(supervisor, identifier):
    """只允许轮次索引中已登记的 ID，路径不能来自任意用户输入。"""
    previous = next((item for item in supervisor.root.conversation.history if identifier in item.agents), None)
    if previous is None:
        raise ToolError("agent_not_found", "没有这个代理视图；历史代理可用 /agents 中的 ID 查看")
    path = supervisor.directory / (identifier + ".jsonl")
    with SessionJournal(path, create=False, readonly=True) as journal:
        store = SessionStore(journal)
        origin = store.metadata.get("agent", {})
        if (type(origin) is not dict or origin.get("id") != identifier or origin.get("parent_id") != previous.id
                or origin.get("parent_session") != str(supervisor.root.session.journal.path)):
            raise SessionError("agent_session_mismatch", "历史子代理的来源与当前会话不匹配")
        snapshot = store.read_snapshot()
        if snapshot.agent.id != identifier:
            raise SessionError("agent_session_mismatch", "历史子代理身份不匹配")
        return snapshot.state, snapshot.context, path
