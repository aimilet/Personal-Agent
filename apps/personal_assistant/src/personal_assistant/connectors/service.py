"""QQ 来源连接、委托绑定和只读准入；业务事实由应用持久化，MCP 不能建立或扩大授权。"""

import json
import logging
from uuid import uuid4
from datetime import timedelta

from p_ai.common.validation import HarnessError
from personal_assistant.contracts import encode, identifier, parse_time, timestamp
from personal_assistant.connectors.content import mail_sent_time
from personal_assistant.connectors.client import MailClient
from personal_assistant.connectors.contracts import (
    DEFAULT_DAILY_REQUESTS, MailError, email_address, mailbox_name, grant_scope, polling_settings, uid_number,
)
from personal_assistant.connectors.sources import source_checksum, store_source
from personal_assistant.connectors.sync import SourceSync, source_message
from personal_assistant.proactivity.mandates import withdraw_sources

LOGGER = logging.getLogger(__name__)


class MailConnections:
    """应用宿主拥有账号、过滤范围、预算及来源同步，提醒不依赖邮箱连接状态。"""

    def __init__(self, root, database, clock, *, server_command=None):
        """构造不连接外部账号。"""
        self.db, self.clock = database, clock
        self.client = MailClient(root, database, clock, server_command=server_command)
        self.sync = SourceSync(database, self.client, clock)

    async def recover(self):
        """宿主恢复只接续已提交来源位置。"""
        await self.sync.recover()

    async def step(self):
        """先接续丢失读取结果的原工作，每张收据只调度一次，再推进到期来源页。"""
        def resume(connection):
            """只读结果核对不发送邮件 RPC；其他未知命令仍由 Harness 保留阻塞。"""
            row = connection.execute("""SELECT r.id,j.id AS job_id FROM source_requests r
                JOIN jobs j ON j.id=r.job_id JOIN mandates m ON m.id=j.mandate_id
                JOIN source_accounts a ON a.id=r.account_id WHERE j.state='waiting_effect' AND m.status='active'
                AND a.provider='qq' AND a.status='active' AND r.kind='mail_read_message' AND r.reconciled=0
                AND r.state IN ('unknown','confirmed') ORDER BY r.id LIMIT 1""").fetchone()
            if row:
                connection.execute("UPDATE source_requests SET reconciled=1 WHERE id=?", (row["id"],))
                connection.execute("UPDATE jobs SET state='queued' WHERE id=?", (row["job_id"],))
            return bool(row)
        if await self.db.call(resume, write=True):
            return True
        return await self.sync.step()

    async def next_delay(self):
        """按已持久的下次同步时刻等待，空邮箱不会以固定心跳反复检查数据库。"""
        now = self.clock()
        def read(connection):
            """只有活跃 QQ 和可继续的来源游标能安排下一次检查。"""
            row = connection.execute("""SELECT min(coalesce(c.next_sync_at,?)) FROM source_cursors c
                JOIN source_accounts a ON a.id=c.account_id WHERE a.provider='qq' AND a.status='active'
                AND c.stream='mail' AND c.state IN ('pending','ready','retry_due')""", (timestamp(now),)).fetchone()
            return row[0]
        due = await self.db.call(read)
        if due is None:
            return None
        return max(0.0, (parse_time(due) - now).total_seconds())

    async def configure_polling(self, ingestion, account_id, version, interval_seconds, daily_requests,
                                expected_interval, expected_daily, *, event_key=None):
        """周期和额度只由用户修改，保留 UID 游标、认证版本和已经消耗的请求数。"""
        identifier(account_id)
        uid_number(version)
        polling_settings(interval_seconds, daily_requests)
        polling_settings(expected_interval, expected_daily)
        def commit(connection, event_id, now):
            """旧窗口不能覆盖另一窗口改过的设置；设置更改不重新导入授权或创建邮件工作。"""
            row = connection.execute("SELECT * FROM source_accounts WHERE id=? AND provider='qq'", (account_id,)).fetchone()
            if (row is None or row["version"] != version or row["interval_seconds"] != expected_interval
                    or row["daily_requests"] != expected_daily):
                raise MailError("stale_input", "QQ 连接或轮询设置已改变，请刷新后保存")
            connection.execute("UPDATE source_accounts SET interval_seconds=?,daily_requests=? WHERE id=?",
                               (interval_seconds, daily_requests, account_id))
            connection.execute("""UPDATE source_cursors SET next_sync_at=? WHERE account_id=? AND stream='mail'
                AND state='ready'""", (timestamp(ingestion.clock() + timedelta(seconds=interval_seconds)), account_id))
            if daily_requests > expected_daily:
                connection.execute("""UPDATE source_cursors SET next_sync_at=NULL WHERE account_id=? AND stream='mail'
                    AND state='retry_due' AND error_code='mail_daily_budget'""", (account_id,))
        receipt = await ingestion.control("mail_polling", {"account_id": account_id, "version": version,
            "interval_seconds": interval_seconds, "daily_requests": daily_requests,
            "expected_interval": expected_interval, "expected_daily": expected_daily}, commit, event_key=event_key)
        LOGGER.info("mail.polling_saved account=%s interval=%d daily=%d duplicate=%s", account_id,
                    interval_seconds, daily_requests, receipt.duplicate)
        return receipt

    async def check_now(self, ingestion, account_id=None, *, event_key=None):
        """手动检查只推进到期时刻，不重置分页位置；在途检查继续完成原请求。"""
        if account_id is not None:
            identifier(account_id)
        def commit(connection, event_id, now):
            """请求回执持久去重，重试原按钮操作不会额外消耗一次邮箱额度。"""
            if account_id is not None and not connection.execute("SELECT 1 FROM source_accounts WHERE id=? AND provider='qq' AND status='active'", (account_id,)).fetchone():
                raise MailError("mail_account_unavailable", "此 QQ 连接未激活，请先恢复连接")
            connection.execute("""UPDATE source_cursors SET next_sync_at=NULL WHERE stream='mail'
                AND state IN ('pending','ready','retry_due') AND account_id IN
                (SELECT id FROM source_accounts WHERE provider='qq' AND status='active' AND (? IS NULL OR id=?))""", (account_id, account_id))
        receipt = await ingestion.control("mail_check", {"account_id": account_id}, commit, event_key=event_key)
        LOGGER.info("mail.check_requested account=%s duplicate=%s", account_id, receipt.duplicate)
        return receipt

    async def connect(self, email, authorization_file, mailbox="INBOX", *, account_id=None, interval_seconds=None):
        """可信独占维护入口导入 QQ 授权码并验证实际 MCP/IMAP 连接，不把凭据交给模型。"""
        email, mailbox = email_address(email), mailbox_name(mailbox)
        if interval_seconds is not None:
            polling_settings(interval_seconds, DEFAULT_DAILY_REQUESTS)
        code = self.client.credentials.import_code(authorization_file)
        if account_id:
            identifier(account_id)
            await self.client.close_account(account_id)
        now = timestamp(self.clock())
        def prepare(connection):
            """账号身份与文件夹不能通过重新导入授权码替换。"""
            previous = connection.execute("SELECT * FROM source_accounts WHERE id=?", (account_id,)).fetchone() if account_id else None
            if account_id and (previous is None or previous["provider"] != "qq" or previous["email"] != email or previous["mailbox"] != mailbox):
                raise MailError("mail_account_changed", "重新连接只能更新原 QQ 账号与文件夹的授权码")
            if not account_id and connection.execute("SELECT 1 FROM source_accounts WHERE provider='qq' AND email=? AND mailbox=?", (email, mailbox)).fetchone():
                raise MailError("mail_account_exists", "该邮箱已连接，请指定原连接 ID 重新导入")
            interval = interval_seconds if interval_seconds is not None else previous["interval_seconds"] if previous else 60
            return {"id": account_id or "qq_" + uuid4().hex, "version": previous["version"] + 1 if previous else 1,
                    "email": email, "mailbox": mailbox, "interval_seconds": interval}
        account = await self.db.call(prepare)
        reference = self.client.credentials.write(account, code)
        def register(connection):
            """待验证账号不参与后台同步；旧账号游标和来源仍保留。"""
            connection.execute("""INSERT INTO source_accounts VALUES (?,?,'qq',?,?,'pending',?,?,?,NULL,?)
                ON CONFLICT(id) DO UPDATE SET version=excluded.version,credential_ref=excluded.credential_ref,
                status='pending',interval_seconds=excluded.interval_seconds,error_code=NULL""",
                (account["id"], account["version"], email, reference, mailbox, account["interval_seconds"], DEFAULT_DAILY_REQUESTS, now))
        await self.db.call(register, write=True)
        try:
            await self.client.request(account["id"], "mail_status", {})
            def activate(connection):
                """仅在连接验证完成后激活，首次快照不排入历史工作。"""
                connection.execute("UPDATE source_accounts SET status='active',error_code=NULL WHERE id=?", (account["id"],))
                connection.execute("INSERT OR IGNORE INTO source_cursors(account_id,stream,cursor_json) VALUES (?,'mail','{}')", (account["id"],))
                connection.execute("UPDATE source_cursors SET state='pending',next_sync_at=NULL,error_code=NULL WHERE account_id=? AND stream='mail'", (account["id"],))
            await self.db.call(activate, write=True)
        except HarnessError as exc:
            await self.db.call(lambda c: c.execute("UPDATE source_accounts SET status='auth_required',error_code=? WHERE id=?", (exc.code, account["id"])), write=True)
            raise
        return {"id": account["id"], "email": email, "mailbox": mailbox, "state": "active"}

    async def bind(self, ingestion, mandate_id, account_id, scope, *, event_key=None):
        """明确绑定已存在的持续工作委托；已执行委托不能热扩张账号或范围。"""
        identifier(mandate_id)
        identifier(account_id)
        scope = grant_scope(scope)
        def commit(connection, event_id, now):
            """外部邮件和模型工具没有进入这个可信控制函数的入口。"""
            mandate = connection.execute("SELECT * FROM mandates WHERE id=?", (mandate_id,)).fetchone()
            account = connection.execute("SELECT * FROM source_accounts WHERE id=?", (account_id,)).fetchone()
            if (mandate is None or mandate["status"] != "active" or mandate["kind"] != "ongoing" or not mandate["work"]
                    or account is None or account["provider"] != "qq" or account["status"] != "active"):
                raise MailError("mail_binding_unavailable", "需要有效持续工作委托及已连接 QQ 账号")
            if connection.execute("SELECT 1 FROM retired_google_mandates WHERE mandate_id=?", (mandate_id,)).fetchone():
                raise MailError("mail_binding_unavailable", "旧 Google 委托已退出，请建立新的 QQ 委托")
            if connection.execute("SELECT 1 FROM jobs WHERE mandate_id=? AND budget_day IS NOT NULL", (mandate_id,)).fetchone():
                raise MailError("mail_scope_frozen", "已开始的委托不能扩张范围，请建立新委托")
            connection.execute("""INSERT INTO source_grants VALUES (?,?,1,?,?) ON CONFLICT(mandate_id)
                DO UPDATE SET account_id=excluded.account_id,version=source_grants.version+1,
                scope_json=excluded.scope_json,source_event_id=excluded.source_event_id""", (mandate_id, account_id, encode(scope), event_id))
        return await ingestion.control("mail_bind", {"mandate_id": mandate_id, "account_id": account_id, "scope": scope}, commit, event_key=event_key)

    async def context(self, job):
        """只把当前工作对应的邮件身份和已绑定范围交给工具，不能遍历其他邮件。"""
        def read(connection):
            """历史 Google 工作没有可执行账号上下文。"""
            row = connection.execute("""SELECT g.account_id,g.version AS grant_version,g.scope_json,a.version AS account_version,
                a.mailbox,m.version AS mandate_version,m.id AS mandate_id FROM source_grants g
                JOIN source_accounts a ON a.id=g.account_id JOIN mandates m ON m.id=g.mandate_id
                WHERE g.mandate_id=? AND a.provider='qq' AND a.status='active'""", (job["mandate_id"],)).fetchone()
            if row is None:
                return None
            origin = connection.execute("SELECT object_id,account_id,stream FROM source_versions WHERE event_id=?", (job["trigger_event_id"],)).fetchone()
            if origin is None or origin["account_id"] != row["account_id"] or origin["stream"] != "mail":
                return None
            source = connection.execute("SELECT payload_json FROM source_objects WHERE account_id=? AND stream='mail' AND object_id=?",
                                        (row["account_id"], origin["object_id"])).fetchone()
            value = json.loads(source[0]) if source else {}
            body = json.loads(value["text"]) if value.get("text") else {}
            sent, issue = mail_sent_time(body.get("date", ""))
            if value.get("sent_at_issue") == "duplicate":
                sent, issue = None, "duplicate"
            return {**dict(row), "scope": grant_scope(json.loads(row["scope_json"])),
                    "message_id": origin["object_id"], "job_id": job["id"], "sent_at": sent,
                    "sent_at_issue": issue, "server_received_at": value.get("server_received_at"), "source_text": body.get("body", "")}
        context = await self.db.call(read)
        if context:
            context.pop("scope_json")
            context["_server"] = self.client.config(await self.client.account(context["account_id"]))
        return context

    @staticmethod
    def admitted(connection, context, revision):
        """每次 RPC 前后都复核工作、委托、账号、绑定与来源修订，暂停和遗忘立即生效。"""
        row = connection.execute("""SELECT j.state,j.reference_revision,j.reference_dirty,m.status,m.version,
            g.version AS grant_version,g.account_id,a.version AS account_version,a.status AS account_status
            FROM jobs j JOIN mandates m ON m.id=j.mandate_id JOIN source_grants g ON g.mandate_id=m.id
            JOIN source_accounts a ON a.id=g.account_id WHERE j.id=?""", (context["job_id"],)).fetchone()
        return bool(row and row["state"] == "running" and row["status"] == "active" and row["account_status"] == "active"
                    and row["version"] == context["mandate_version"] and row["grant_version"] == context["grant_version"]
                    and row["account_version"] == context["account_version"] and row["account_id"] == context["account_id"]
                    and not row["reference_dirty"] and row["reference_revision"] == revision)

    async def approve(self, context, request):
        """批准只适用于本工作邮件的冻结 MCP 调用，不能借此获得任意进程或网络范围。"""
        scope = json.loads(request.arguments_json)
        if scope.get("method") != "tools/call" or scope.get("parameters") != {
                "name": "mail_read_message", "arguments": {"message_id": context["message_id"]}}:
            return False
        account = await self.client.account(context["account_id"])
        expected = self.client.config(account).scope("tools/call", scope["parameters"])
        if any(scope.get(key) != value for key, value in expected.items()):
            return False
        return await self.db.call(lambda c: self.admitted(c, context, scope.get("reference_revision")))

    async def read(self, context, message_id, call_id, scope):
        """只能读取当前触发邮件；返回前再次检查来源，遗忘不会被在途响应复活。"""
        if message_id != context["message_id"] or not await self.db.call(lambda c: self.admitted(c, context, scope["reference_revision"])):
            raise MailError("mail_call_scope", "邮件不属于当前工作，或委托及来源已改变")
        result = await self.client.request(context["account_id"], "mail_read_message", {"message_id": message_id},
                                           job_id=context["job_id"], call_id=call_id, frozen=scope,
                                           admission=lambda c: self.admitted(c, context, scope["reference_revision"]))
        value = source_message(result)
        def consume(connection):
            """实际正文改变时提交来源更正，当前调用不能继续使用旧参考发布结果。"""
            if not self.admitted(connection, context, scope["reference_revision"]):
                return False
            current = connection.execute("SELECT content_hash,active FROM source_objects WHERE account_id=? AND stream='mail' AND object_id=?",
                                         (context["account_id"], message_id)).fetchone()
            if current is None or not current["active"]:
                return False
            checksum = source_checksum(value)
            if checksum != current["content_hash"]:
                store_source(connection, context["account_id"], "mail", value, uuid4().hex, timestamp(self.clock()))
                return False
            return True
        if not await self.db.call(consume, write=True):
            raise MailError("reference_changed", "邮件来源或委托已改变，请使用更新后的资料")
        return result

    def verifier(self, context):
        """只核对本服务的读取收据；没有写入能力的读取不会被恢复成外部副作用重放。"""
        async def verify(observation, request):
            """证据绑定原调用与完整 MCP 范围，其他服务器的 unknown 继续保留。"""
            scope = json.loads(request.arguments_json)
            if (observation.tool != "mail_read_message" or scope.get("binding") != context["_server"].digest
                    or observation.arguments != {"message_id": context["message_id"]}):
                return None
            expected = context["_server"].scope("tools/call", {"name": "mail_read_message", "arguments": observation.arguments})
            if any(scope.get(key) != value for key, value in expected.items()):
                return None
            row = await self.db.call(lambda c: c.execute("SELECT * FROM source_requests WHERE job_id=? AND call_id=?",
                (context["job_id"], observation.call_id)).fetchone())
            if row and row["request_json"] != encode(scope):
                return None
            # 只读后端固定使用 EXAMINE/BODY.PEEK；缺失结果不代表修改过邮箱，也不自动重新发出读取。
            proof = {"state": "read_result_unavailable", "readonly": True, "message_id": context["message_id"]}
            if row and row["state"] == "confirmed" and row["result_json"]:
                value = json.loads(row["result_json"])
                body = value["body"].encode("utf-8")
                proof.update(state="read_confirmed", request_id=row["id"], result_hash=digest(value),
                             body=body[:1024].decode("utf-8", errors="ignore"),
                             body_truncated=len(body) > 1024 or value["truncated"])
            return proof
        return verify

    async def disable(self, ingestion, account_id, *, event_key=None):
        """停止后续邮件请求和相关工作，已提交本地提醒继续按原明确委托投递。"""
        identifier(account_id)
        def commit(connection, event_id, now):
            """断开连接不取消用户已经要求的本地提醒。"""
            cursor = connection.execute("UPDATE source_accounts SET status='disabled',version=version+1 WHERE id=? AND provider='qq'", (account_id,))
            if cursor.rowcount != 1:
                raise MailError("mail_account_missing", "QQ 连接不存在")
            connection.execute("""UPDATE jobs SET state='paused',stop_code='mail_account_disabled'
                WHERE mandate_id IN (SELECT mandate_id FROM source_grants WHERE account_id=?)
                AND state IN ('queued','running','waiting_input','waiting_approval','waiting_effect')""", (account_id,))
        result = await ingestion.control("mail_disconnect", {"account_id": account_id}, commit, event_key=event_key)
        await self.client.close_account(account_id)
        return result

    async def forget(self, ingestion, account_id, message_id, *, event_key=None):
        """遗忘本地邮件及派生工作和提醒，排除身份阻止后续同步复活。"""
        identifier(account_id)
        def commit(connection, event_id, now):
            """不删除 QQ 远端邮件。"""
            sources = {row[0] for row in connection.execute("SELECT event_id FROM source_versions WHERE account_id=? AND stream='mail' AND object_id=?", (account_id, message_id))}
            if not sources:
                raise MailError("mail_source_missing", "本地未记录该邮件")
            withdraw_sources(connection, sources, now)
        return await ingestion.control("mail_forget", {"account_id": account_id, "message_id": message_id}, commit, event_key=event_key)

    async def status(self):
        """只返回 QQ 配置、健康和历史退出数量，授权码及邮件正文不进入状态视图。"""
        def read(connection):
            """有界查询，不自动连接服务器。"""
            day = timestamp(self.clock())[:10]
            return {"accounts": [dict(row) for row in connection.execute("""SELECT a.id,a.version,a.email,a.status,a.mailbox,
                        a.error_code,a.interval_seconds,a.daily_requests,
                        (SELECT count(*) FROM source_requests r WHERE r.account_id=a.id AND r.day=?) AS used_requests
                        FROM source_accounts a WHERE a.provider='qq' LIMIT 100""", (day,))], "budget_day": day,
                    "sync": [dict(row) for row in connection.execute("SELECT account_id,stream,state,next_sync_at,error_code,attempts FROM source_cursors WHERE stream='mail' LIMIT 100")],
                    "retired_google_accounts": connection.execute("SELECT count(*) FROM retired_google_connections").fetchone()[0]}
        return await self.db.call(read)

    async def close(self):
        """宿主退出回收邮箱 MCP 子进程。"""
        await self.client.close()
