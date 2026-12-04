"""逐页同步 QQ 邮件；来源、工作和游标同事务提交，初始快照不触发历史工作。"""

import asyncio
from datetime import timedelta
import json
import logging
from uuid import uuid4

from p_ai.common.validation import HarnessError
from personal_assistant.contracts import encode, timestamp
from personal_assistant.connectors.sources import store_source
from personal_assistant.connectors.content import mail_sent_time
from personal_assistant.contracts import parse_time

LOGGER = logging.getLogger(__name__)


def source_message(value):
    """把固定 MCP 结果转换为现有来源结构，正文保留截断与附件元数据。"""
    fields = ("subject", "sender", "date", "body", "truncated", "attachments")
    if type(value) is not dict or any(name not in value for name in (*fields, "message_id")):
        raise HarnessError("mail_response_invalid", "邮件结构化正文缺少字段")
    for name, limit in (("message_id", 2048), ("subject", 480), ("sender", 254), ("date", 160), ("body", 12288)):
        if type(value[name]) is not str or (len(value[name].encode("utf-8")) if name == "body" else len(value[name])) > limit:
            raise HarnessError("mail_response_invalid", "邮件正文或标识超出上限")
    if type(value["truncated"]) is not bool or type(value["attachments"]) is not list or len(value["attachments"]) > 16:
        raise HarnessError("mail_response_invalid", "邮件附件或截断信息无效")
    sent, issue = mail_sent_time(value["date"])
    if value.get("sent_at_issue") == "duplicate":
        sent, issue = None, "duplicate"
    if "sent_at" in value and value["sent_at"] != sent:
        raise HarnessError("mail_response_invalid", "邮件发送时间与 Date 不一致")
    if "sent_at_issue" in value and value["sent_at_issue"] != issue:
        raise HarnessError("mail_response_invalid", "邮件时间校验结果与 Date 不一致")
    received = value.get("server_received_at")
    if received is not None:
        received = timestamp(parse_time(received))
    return {"id": value["message_id"], "subject": value["subject"], "sender": value["sender"], "active": True,
            "text": encode({name: value[name] for name in fields}),
            "sent_at": sent, "sent_at_issue": issue, "server_received_at": received}


class SourceSync:
    """常驻宿主串行推进 QQ 来源，不依赖 MCP 进程记忆游标。"""

    def __init__(self, database, client, clock):
        """所有账号和周期都从宿主数据库读取，不从邮件正文推导。"""
        self.db, self.client, self.clock = database, client, clock
        self.lock = asyncio.Lock()

    async def recover(self):
        """只恢复未完成同步位置，未确认 RPC 留为 unknown，原请求额度保留。"""
        def commit(connection):
            """唯一宿主启动时才处理遗留状态。"""
            connection.execute("UPDATE source_requests SET state='unknown',error_code='process_interrupted' WHERE state='started'")
            connection.execute("UPDATE source_cursors SET state='pending' WHERE stream='mail' AND state='running'")
        await self.db.call(commit, write=True)

    async def step(self):
        """处理一页到期来源，失败保留游标；认证失效不继续后台请求。"""
        async with self.lock:
            now = timestamp(self.clock())
            def claim(connection):
                """只有 QQ 活跃账号参与轮询，历史 Google 记录不触发网络。"""
                row = connection.execute("""SELECT c.*,a.version AS account_version,a.interval_seconds
                    FROM source_cursors c JOIN source_accounts a ON a.id=c.account_id
                    WHERE a.provider='qq' AND a.status='active' AND c.stream='mail'
                    AND c.state IN ('pending','ready','retry_due') AND (c.next_sync_at IS NULL OR c.next_sync_at<=?)
                    ORDER BY c.next_sync_at,c.account_id LIMIT 1""", (now,)).fetchone()
                if row:
                    connection.execute("UPDATE source_cursors SET state='running',attempts=attempts+1 WHERE account_id=? AND stream='mail'", (row["account_id"],))
                return dict(row) if row else None
            row = await self.db.call(claim, write=True)
            if row is None:
                return False
            saved = json.loads(row["cursor_json"])
            try:
                arguments = {"limit": 20}
                if saved.get("cursor"):
                    arguments["cursor"] = saved["cursor"]
                result = await self.client.request(row["account_id"], "mail_sync", arguments)
                await self.publish(row, saved, result)
            except (HarnessError, ValueError, TypeError, KeyError) as exc:
                code = getattr(exc, "code", "mail_sync_invalid")
                LOGGER.warning("mail.sync_failed account=%s code=%s", row["account_id"], code)
                reset = code == "mail_cursor_expired"
                delay = 3600 if code == "mail_daily_budget" else 60
                def failed(connection):
                    """世代失效重建快照，不把历史邮件重新转换为工作。"""
                    value = {"generation": uuid4().hex, "initialized": saved.get("initialized", False)} if reset else saved
                    connection.execute("""UPDATE source_cursors SET state=?,cursor_json=?,next_sync_at=?,error_code=?
                        WHERE account_id=? AND stream='mail'""", ("pending" if reset else "retry_due", encode(value),
                        None if reset else timestamp(self.clock() + timedelta(seconds=delay)), code, row["account_id"]))
                await self.db.call(failed, write=True)
            return True

    async def publish(self, row, saved, result):
        """先校验整页，再在一个短事务提交来源及下一页游标。"""
        values = result.get("messages")
        if (type(values) is not list or len(values) > 20 or type(result.get("cursor")) is not str
                or len(result["cursor"]) > 2048 or type(result.get("initial")) is not bool or type(result.get("done")) is not bool):
            raise HarnessError("mail_response_invalid", "同步页结构无效")
        values = [source_message(value) for value in values]
        generation = saved.get("generation") or uuid4().hex
        initial, done, now = result["initial"], result["done"], timestamp(self.clock())
        def commit(connection):
            """停用或改授权期间返回的旧页不写入来源，也不推进已提交游标。"""
            account = connection.execute("SELECT status,version,interval_seconds FROM source_accounts WHERE id=?", (row["account_id"],)).fetchone()
            if account["status"] != "active" or account["version"] != row["account_version"]:
                connection.execute("UPDATE source_cursors SET state='pending' WHERE account_id=? AND stream='mail'", (row["account_id"],))
                return
            for value in values:
                store_source(connection, row["account_id"], "mail", value, generation, now, initial=initial)
            if initial and done:
                missing = connection.execute("""SELECT payload_json FROM source_objects WHERE account_id=?
                    AND stream='mail' AND active=1 AND seen_generation!=?""", (row["account_id"], generation)).fetchall()
                for old in missing:
                    store_source(connection, row["account_id"], "mail", {**json.loads(old[0]), "active": False,
                        "text": "旧邮件身份已失效或已离开当前文件夹。"}, generation, now, initial=True)
            # 首次快照结束后立即接一次增量，以接住分页期间到达的邮件。
            due = None if not done or initial else timestamp(self.clock() + timedelta(seconds=account["interval_seconds"]))
            state = {"cursor": result["cursor"], "generation": generation, "initialized": done or saved.get("initialized", False)}
            connection.execute("""UPDATE source_cursors SET state=?,cursor_json=?,next_sync_at=?,error_code=NULL
                WHERE account_id=? AND stream='mail'""", ("pending" if due is None else "ready", encode(state), due, row["account_id"]))
        await self.db.call(commit, write=True)
