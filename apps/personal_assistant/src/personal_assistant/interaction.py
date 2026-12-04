"""持久建议对话入口；点击只关联来源，不提交用户任务、调用模型或建立委托。"""

import json

from p_ai.common.validation import HarnessError
from personal_assistant.contracts import identifier, new_id, timestamp
from personal_assistant.delivery import has_pending_input
from personal_assistant.proactivity.policy import current_suggestion
from personal_assistant.store.database import rows


class Interaction:
    """对话身份存在业务库中；后台工作结果以助手结果事件写回原对话，不另开用户轮次。"""

    def __init__(self, database, clock):
        """只接收可信本地对象 ID，没有从正文读取账号的入口。"""
        self.db, self.clock = database, clock

    async def open_suggestion(self, suggestion_id: str) -> dict:
        """首次点击建立话题会话，重复点击返回同一会话；不添加任何用户消息。"""
        identifier(suggestion_id)
        now = timestamp(self.clock())

        def commit(connection):
            """已有对话仍可查看历史，新打开必须依据当前有效且已入箱的建议。"""
            suggestion = connection.execute("SELECT * FROM suggestions WHERE id=?", (suggestion_id,)).fetchone()
            if suggestion is None:
                raise HarnessError("suggestion_not_found", "建议不存在")
            conversation = connection.execute("SELECT * FROM conversations WHERE suggestion_id=?",
                                              (suggestion_id,)).fetchone()
            if conversation is None:
                if (suggestion["state"] not in ("available", "opened")
                        or not current_suggestion(connection, suggestion, now)
                        or has_pending_input(connection, suggestion)):
                    raise HarnessError("stale_suggestion", "建议尚未可用或正在等待新的输入核对")
                conversation_id = new_id("conversation")
                matter = connection.execute("SELECT title FROM matters WHERE id=?", (suggestion["matter_id"],)).fetchone()
                connection.execute("INSERT INTO conversations VALUES (?,?,?,?)",
                                   (conversation_id, matter["title"], suggestion_id, now))
                connection.execute("UPDATE suggestions SET state='opened' WHERE id=?", (suggestion_id,))
                connection.execute("""UPDATE deliveries SET opened_at=COALESCE(opened_at,?)
                    WHERE suggestion_id=? AND generation=?""", (now, suggestion_id, suggestion["generation"]))
                conversation = connection.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
            source = connection.execute("SELECT body FROM events WHERE id=?", (suggestion["source_event_id"],)).fetchone()
            return {**dict(conversation), "suggestion": suggestion["text"],
                    "source": json.loads(source["body"]).get("text"), "matter_id": suggestion["matter_id"]}

        return await self.db.call(commit, write=True)

    async def conversation(self, conversation_id: str) -> dict:
        """用户可重新进入既有对话；查看历史不会重放模型请求。"""
        identifier(conversation_id)

        def read(connection):
            """最多返回最近六十四条输入与工作结果，其他原始记录继续保存在数据库。"""
            conversation = connection.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
            if conversation is None:
                raise HarnessError("conversation_not_found", "对话不存在")
            history = rows(connection, """SELECT id,kind,body,reply,state FROM events WHERE conversation_id=?
                AND kind IN ('message','job_result') AND state!='excluded' ORDER BY sequence DESC LIMIT 64""", (conversation_id,))
            return {**dict(conversation), "messages": [
                {"id": item["id"], "work_result": item["reply"], "state": item["state"]} if item["kind"] == "job_result" else
                {"id": item["id"], "text": json.loads(item["body"])["text"], "reply": item["reply"], "state": item["state"]}
                for item in reversed(history)]}

        return await self.db.call(read)
