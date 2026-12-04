"""可信单用户入口的持久接收与去重；正文不能指定账号或建立执行授权。"""

from datetime import timedelta
import sqlite3
from typing import Callable

from p_ai.common.validation import HarnessError, bounded_text, json_snapshot
from personal_assistant.contracts import Receipt, digest, encode, identifier, new_id, parse_time, timestamp
from personal_assistant.store.database import Database


def accept_event(connection: sqlite3.Connection, *, kind: str, payload: dict, key: str,
                 conversation_id: str | None, now: str, occurred_at: str | None = None,
                 applied: bool = False) -> tuple[Receipt, bool]:
    """必须在调用方短事务内执行；冲突先落审计记录，再由事务外报告错误。"""
    identity = digest({"kind": kind, "payload": payload, "conversation_id": conversation_id,
                       "occurred_at": occurred_at})
    previous = connection.execute(
        "SELECT id, body_hash, state FROM events WHERE source='local' AND account='owner' AND source_event_id=?",
        (key,)).fetchone()
    if previous:
        conflict = previous["body_hash"] != identity and previous["state"] != "excluded"
        if conflict:
            connection.execute("INSERT OR IGNORE INTO event_conflicts VALUES (?,?,?)",
                               (previous["id"], identity, now))
        return Receipt(previous["id"], conversation_id, True), conflict
    excluded = connection.execute(
        "SELECT 1 FROM source_exclusions WHERE source='local' AND account='owner' AND source_event_id=?",
        (key,)).fetchone()
    event_id = new_id("event")
    state = "excluded" if excluded else "applied" if applied else "received"
    connection.execute(
        """INSERT INTO events(id,source,account,source_event_id,kind,conversation_id,body,body_hash,
           occurred_at,received_at,state) VALUES (?,'local','owner',?,?,?,?,?,?,?,?)""",
        (event_id, key, kind, conversation_id, "{}" if excluded else encode(payload), identity,
         occurred_at or now, now, state))
    return Receipt(event_id, conversation_id, False), False


def check_conflict(result: tuple[Receipt, bool]) -> Receipt:
    """事件身份冲突不覆盖已接收正文，错误信息不回显任何一份内容。"""
    receipt, conflict = result
    if conflict:
        raise HarnessError("event_conflict", "同一事件 ID 对应不同内容，原事件已保留")
    return receipt


class Ingestion:
    """用户消息和直接控制共享事件身份，取消及反馈不经过模型队列。"""

    def __init__(self, database: Database, clock: Callable, wake: Callable, secrets: tuple[str, ...] = ()):
        """时钟、通知和已知凭据由宿主注入，正文永不进入普通日志。"""
        self.db, self.clock, self.wake, self.secrets = database, clock, wake, secrets

    def clean_text(self, text: str, limit: int = 16000) -> str:
        """限制输入字节数，并复用宿主凭据集合防止意外粘贴到模型及持久记录。"""
        bounded_text(text, "用户输入", limit)
        for secret in self.secrets:
            if secret:
                text = text.replace(secret, "[已隐藏凭据]")
        return text

    async def message(self, text: str, *, conversation_id: str = "main", event_key: str | None = None,
                      occurred_at: str | None = None) -> Receipt:
        """先提交原始用户消息，再唤醒语义 worker；调用者无需等待模型响应。"""
        text = self.clean_text(text)
        identifier(conversation_id)
        key = identifier(event_key) if event_key is not None else new_id("input")
        now = self.clock()
        if occurred_at is not None:
            occurred = parse_time(occurred_at)
            if occurred > now + timedelta(minutes=5):
                raise HarnessError("invalid_time", "消息发生时间不能显著晚于当前时刻")
            occurred_at = timestamp(occurred)

        def commit(connection):
            """只允许主会话自动建立；其他会话必须已经由对话入口建立。"""
            if conversation_id == "main":
                connection.execute("INSERT OR IGNORE INTO conversations VALUES ('main',?,NULL,?)",
                                   ("日常对话", timestamp(now)))
            elif not connection.execute("SELECT 1 FROM conversations WHERE id=?", (conversation_id,)).fetchone():
                raise HarnessError("conversation_not_found", "关联对话不存在")
            return accept_event(connection, kind="message", payload={"text": text}, key=key,
                                conversation_id=conversation_id, now=timestamp(now), occurred_at=occurred_at)

        result = await self.db.call(commit, write=True)
        self.wake()
        return check_conflict(result)

    async def control(self, kind: str, payload: dict, operation: Callable,
                      *, event_key: str | None = None) -> Receipt:
        """控制事实与其事件原子提交；重放不再次执行状态变化或增加贡献。"""
        payload = json_snapshot(payload, 32000)
        key = identifier(event_key) if event_key is not None else new_id("input")
        now = timestamp(self.clock())

        def commit(connection):
            """操作失败回滚接收；事件冲突则保存冲突证据且跳过操作。"""
            result = accept_event(connection, kind=kind, payload=payload, key=key,
                                  conversation_id=None, now=now, applied=True)
            if not result[0].duplicate and not result[1]:
                operation(connection, result[0].event_id, now)
            return result

        result = await self.db.call(commit, write=True)
        self.wake()
        return check_conflict(result)

    async def event(self, event_id: str) -> dict:
        """向本地用户返回处理状态和答复；接收成功与语义应用明确分开。"""
        identifier(event_id)
        def read(connection):
            """只公开交互需要的字段，分析审计在私有数据库中保留。"""
            result = connection.execute(
                "SELECT id,kind,conversation_id,state,attempts,reply,error_code,next_attempt_at FROM events WHERE id=?",
                (event_id,)).fetchone()
            if result is None:
                raise HarnessError("event_not_found", "事件不存在")
            return dict(result)
        return await self.db.call(read)
