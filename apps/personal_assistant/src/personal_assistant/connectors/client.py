"""QQ 邮箱 MCP 客户端与私有凭据；复用 Harness 的 SDK 连接、逐请求预算和安全日志。"""

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import sys

import p_ai

from p_ai.app.storage import directory, open_file, publish_json, read_json
from p_ai.common.validation import HarnessError, json_snapshot, validate_schema
from p_ai.extensions.config import ServerConfig
from p_ai.mcp.connection import Connection
from p_ai.security.policy import AccessKind, PermissionMode, PermissionPolicy, PermissionRequest
from p_ai.security.sandbox import BubblewrapSandbox
from p_ai.tools.workspace import Workspace
from personal_assistant.contracts import encode, timestamp
from personal_assistant.connectors.contracts import MailAccount, MailError, MAX_RESULT, MAX_UID, authorization_code, uid_number
from personal_assistant.connectors.server import SCHEMAS
from personal_assistant.connectors.content import mail_sent_time
from personal_assistant.contracts import parse_time

LOGGER = logging.getLogger(__name__)


class Credentials:
    """账号文件与授权码只留在宿主私有目录；数据库保存受控文件名。"""

    def __init__(self, root):
        """构造不创建目录、不读取账号。"""
        self.root = root / "state" / "mail-credentials"

    @staticmethod
    def import_code(path):
        """私有普通文件有界读取，禁止链接、管道、硬链接及读中改写。"""
        path = Path(path).absolute()
        with directory(path.parent) as parent, open_file(parent, path.name, os.O_RDONLY) as fd:
            before = os.fstat(fd)
            if before.st_size > 256:
                raise MailError("mail_authorization_invalid", "QQ 授权码文件不得超过 256 字节")
            raw = os.read(fd, 257)
            after = os.fstat(fd)
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise MailError("mail_credentials_changed", "读取期间授权文件发生变化")
        try:
            return authorization_code(raw.decode("ascii").strip())
        except UnicodeError:
            raise MailError("mail_authorization_invalid", "QQ 授权码文件须为 ASCII 文本") from None

    def write(self, account, code):
        """每个版本使用独立私有文件，避免在途旧连接读取新授权身份。"""
        name = f"{account['id']}.v{account['version']}.json"
        with directory(self.root, create=True, private=True):
            value = {"version": 1, "account_id": account["id"], "account_version": account["version"],
                     "email": account["email"], "mailbox": account["mailbox"], "authorization_code": code}
            if not publish_json(self.root / name, value):
                raise MailError("mail_credentials_exist", "该版本授权文件已存在，请重新连接")
        return name

    def path(self, account):
        """数据库文件引用也必须验证，不能成为任意路径。"""
        name = account["credential_ref"]
        if type(name) is not str or re.fullmatch(r"qq_[a-f0-9]{32}\.v[1-9][0-9]{0,9}\.json", name) is None:
            raise MailError("mail_credentials_invalid", "邮箱凭据引用无效")
        path = self.root / name
        value = MailAccount.from_dict(read_json(path, limit=4096))
        if (value.account_id, value.account_version, value.email, value.mailbox) != (
                account["id"], account["version"], account["email"], account["mailbox"]):
            raise MailError("mail_credentials_changed", "邮箱凭据版本或账号不一致")
        return path


class MailClient:
    """由常驻宿主持有的可信 MCP 客户端；请求串行执行，SDK 不重放业务调用。"""

    def __init__(self, root, database, clock, *, server_command=None):
        """测试可注入固定服务器启动命令；应用配置和模型不能控制这个接口。"""
        self.root, self.db, self.clock = root, database, clock
        self.credentials = Credentials(root)
        self.command = tuple(server_command or (sys.executable, "-m", "personal_assistant.connectors.server"))
        self.connections, self.lock = {}, asyncio.Lock()

    async def account(self, key):
        """只允许 QQ 活跃或显式连接中的账号，历史 Google 身份不可执行。"""
        value = await self.db.call(lambda c: c.execute("SELECT * FROM source_accounts WHERE id=?", (key,)).fetchone())
        if value is None or value["provider"] != "qq" or value["status"] not in ("active", "pending"):
            raise MailError("mail_account_unavailable", "QQ 账号不可用，请查看连接状态")
        return dict(value)

    def config(self, account):
        """真实 argv 仅包含受控私有文件路径，不包含授权码。"""
        return ServerConfig("qq_mail", "stdio", "绑定 QQ 账号的只读邮箱服务",
            (*self.command, "--account-file", str(self.credentials.path(account))),
            cwd=str(self.root), network=True, timeout=30,
            env={"PYTHONPATH": os.pathsep.join((str(Path(__file__).resolve().parents[2]),
                                               str(Path(p_ai.__file__).resolve().parents[1])))})

    async def _connection(self, account):
        """SDK 上下文由既有 Connection 工作任务进入和关闭，避免跨任务 CancelScope。"""
        config = self.config(account)
        previous = self.connections.get(account["id"])
        if previous and (previous[0] != config.digest or previous[1].closed):
            await previous[1].close()
            self.connections.pop(account["id"])
            previous = None
        if previous is None:
            # 这是可信应用服务进程，权限在宿主账号/委托门复核；模型的 coding 工具仍使用 default 沙箱。
            sandbox = BubblewrapSandbox(Workspace(PermissionPolicy(self.root, mode=PermissionMode.FULL)))
            scope = PermissionRequest("qq_mail_host", AccessKind.MCP, str(self.root),
                resolved_path=str(self.root), network=True, directory=True, mode=PermissionMode.FULL)
            connection = Connection(config, sandbox, scope, 120, lambda: None)
            self.connections[account["id"]] = (config.digest, connection)
            catalog = await connection.request("tools/list", {})
            tools = {item["name"]: item for item in catalog.get("tools", [])}
            if set(tools) != set(SCHEMAS) or any(tools[name].get("inputSchema") != schema for name, schema in SCHEMAS.items()):
                await connection.close()
                self.connections.pop(account["id"], None)
                raise MailError("mail_tool_contract_changed", "邮箱 MCP 工具契约不一致")
            return connection
        return previous[1]

    @staticmethod
    def validate_result(name, result, account, arguments):
        """严格限制结构化输出，未知字段、过大正文或额外凭据不能进入会话。"""
        json_snapshot(result, MAX_RESULT + 4096)
        expected = {"mail_status": {"ok", "account_id", "email", "mailbox", "state", "uidvalidity", "uidnext"},
                    "mail_list_messages": {"ok", "messages", "next_cursor"},
                    "mail_read_message": {"ok", "message_id", "subject", "sender", "date", "body", "truncated", "attachments",
                                          "sent_at", "sent_at_issue", "server_received_at"},
                    "mail_sync": {"ok", "messages", "cursor", "initial", "done"}}[name]
        if set(result) != expected or result["ok"] is not True:
            raise MailError("mail_response_invalid", "邮箱 MCP 结果字段不符合契约")
        if name == "mail_status":
            if ((result["account_id"], result["email"], result["mailbox"]) != (account["id"], account["email"], account["mailbox"])
                    or result["state"] != "ready" or type(result["uidvalidity"]) is not int or type(result["uidnext"]) is not int):
                raise MailError("mail_response_invalid", "邮箱 MCP 账号身份不一致")
            uid_number(result["uidvalidity"])
            if not 1 <= result["uidnext"] <= MAX_UID + 1:
                raise MailError("mail_response_invalid", "邮箱 MCP UIDNEXT 超出范围")
            return
        # 身份校验只使用公开账号字段，授权码不需要读入或参与这条数据流。
        identity = MailAccount(account["id"], account["version"], account["email"], account["mailbox"], "")
        identifiers, generations = set(), set()
        full = name != "mail_list_messages"
        values = [result] if name == "mail_read_message" else result["messages"]
        if type(values) is not list or len(values) > arguments.get("limit", 20):
            raise MailError("mail_response_invalid", "邮箱 MCP 邮件页超出范围")
        fields = {"message_id", "subject", "sender", "date", "sent_at", "sent_at_issue", "server_received_at"}
        fields |= {"body", "truncated", "attachments"} if full else set()
        for item in values:
            if type(item) is not dict or set(item) != fields | ({"ok"} if name == "mail_read_message" else set()):
                raise MailError("mail_response_invalid", "邮件结构化字段不符合契约")
            for key, maximum in (("message_id", 2048), ("subject", 480), ("sender", 254), ("date", 160)):
                if type(item[key]) is not str or len(item[key]) > maximum:
                    raise MailError("mail_response_invalid", "邮件元信息超出范围")
            sent, issue = mail_sent_time(item["date"])
            if item["sent_at_issue"] == "duplicate":
                sent, issue = None, "duplicate"
            if item["sent_at"] != sent or item["sent_at_issue"] != issue:
                raise MailError("mail_response_invalid", "邮件发送时间与 Date 不一致")
            received = item["server_received_at"]
            if received is not None and (type(received) is not str or len(received) > 64
                                        or timestamp(parse_time(received)) != received):
                raise MailError("mail_response_invalid", "服务器邮件接收时间无效")
            decoded = identity.decode(item["message_id"], "message")
            uid_number(decoded["uid"])
            if item["message_id"] in identifiers:
                raise MailError("mail_response_invalid", "邮箱 MCP 返回重复邮件身份")
            identifiers.add(item["message_id"])
            generations.add(decoded["validity"])
            if full:
                if type(item["body"]) is not str or len(item["body"].encode("utf-8")) > 12288 or type(item["truncated"]) is not bool:
                    raise MailError("mail_response_invalid", "邮件正文超出范围")
                if type(item["attachments"]) is not list or len(item["attachments"]) > 16:
                    raise MailError("mail_response_invalid", "邮件附件元信息超出范围")
                for attachment in item["attachments"]:
                    if (type(attachment) is not dict or set(attachment) != {"name", "mime_type"}
                            or type(attachment["name"]) is not str or len(attachment["name"]) > 160
                            or type(attachment["mime_type"]) is not str or len(attachment["mime_type"]) > 120):
                        raise MailError("mail_response_invalid", "邮件附件字段不符合契约")
        if name == "mail_read_message" and result["message_id"] != arguments["message_id"]:
            raise MailError("mail_response_invalid", "邮箱 MCP 返回了另一封邮件")
        if name == "mail_sync" and (type(result["cursor"]) is not str or len(result["cursor"]) > 2048
                or type(result["initial"]) is not bool or type(result["done"]) is not bool):
            raise MailError("mail_response_invalid", "邮箱 MCP 同步游标无效")
        if name == "mail_list_messages" and result["next_cursor"] is not None and (
                type(result["next_cursor"]) is not str or len(result["next_cursor"]) > 2048):
            raise MailError("mail_response_invalid", "邮箱 MCP 分页游标无效")
        cursor = result.get("cursor", result.get("next_cursor"))
        if cursor is not None:
            saved = identity.decode(cursor, "sync" if name == "mail_sync" else "list")
            generations.add(saved["validity"])
            if name == "mail_sync":
                uid_number(saved["after"], zero=True)
                if saved["until"] is not None:
                    uid_number(saved["until"], zero=True)
                if (type(saved["initial"]) is not bool or saved["initial"] != (False if result["done"] else result["initial"])
                        or (saved["until"] is None) != result["done"]
                        or saved["until"] is not None and saved["after"] > saved["until"]):
                    raise MailError("mail_response_invalid", "邮箱 MCP 同步位置不一致")
            elif type(saved["before"]) is not int or not 1 <= saved["before"] <= MAX_UID + 1:
                raise MailError("mail_response_invalid", "邮箱 MCP 分页位置越界")
        if len(generations) > 1:
            raise MailError("mail_response_invalid", "邮箱 MCP 返回混合 UID 世代")

    async def request(self, key, name, arguments, *, job_id=None, call_id=None, frozen=None, admission=None):
        """发送前预留每日调用额度；结果先保存收据，恢复不得刷新额度或重复记账。"""
        if name not in SCHEMAS:
            raise MailError("mail_tool_unknown", "未注册的邮箱工具")
        validate_schema(arguments, SCHEMAS[name], "邮箱工具参数")
        async with self.lock:
            account = await self.account(key)
            now = timestamp(self.clock())
            def reserve(connection):
                """状态与额度在同一短事务复核，不把网络请求放进 SQLite 事务。"""
                current = connection.execute("SELECT * FROM source_accounts WHERE id=?", (key,)).fetchone()
                if current["version"] != account["version"] or current["status"] not in ("active", "pending"):
                    raise MailError("mail_account_changed", "邮箱状态已改变，本次请求未发送")
                if admission is not None and not admission(connection):
                    raise MailError("mail_call_scope", "等待期间委托或来源发生变化，本次请求未发送")
                if call_id is not None:
                    previous = connection.execute("SELECT * FROM source_requests WHERE job_id=? AND call_id=?", (job_id, call_id)).fetchone()
                    if previous:
                        if previous["request_json"] == encode(frozen) and previous["state"] == "confirmed" and previous["result_json"]:
                            return {"result": json.loads(previous["result_json"])}
                        raise MailError("mail_result_unknown", "原读取未有可复用的收据，不自动重发")
                used = connection.execute("SELECT count(*) FROM source_requests WHERE account_id=? AND day=?", (key, now[:10])).fetchone()[0]
                if used >= current["daily_requests"]:
                    raise MailError("mail_daily_budget", "QQ 邮箱当日调用额度已用尽")
                return connection.execute("""INSERT INTO source_requests
                    (account_id,day,kind,state,started_at,job_id,call_id,request_json)
                    VALUES (?,?,?,'started',?,?,?,?)""",
                    (key, now[:10], name, now, job_id, call_id, encode(frozen) if frozen else None)).lastrowid
            receipt = await self.db.call(reserve, write=True)
            if isinstance(receipt, dict):
                return receipt["result"]
            code, state, result = None, "unknown", None
            try:
                client = await self._connection(account)
                response = await client.request("tools/call", {"name": name, "arguments": arguments})
                result = response.get("structuredContent")
                if type(result) is not dict or type(result.get("ok")) is not bool:
                    raise MailError("mail_response_invalid", "邮箱 MCP 没有返回有效结构化结果")
                if response.get("isError") or result["ok"] is not True:
                    error = result.get("error")
                    code = error.get("code", "mail_request_failed") if type(error) is dict else "mail_request_failed"
                    if type(code) is not str or re.fullmatch(r"[a-z_]{1,80}", code) is None:
                        code = "mail_request_failed"
                    state = "failed"
                    raise MailError(code, "QQ 邮箱请求未成功，请查看连接状态")
                self.validate_result(name, result, account, arguments)
                state = "confirmed"
                return result
            except asyncio.CancelledError:
                code = "mail_request_cancelled"
                if asyncio.current_task().cancelling():
                    raise
                raise MailError(code, "邮箱读取已停止，已提交进度保留") from None
            except HarnessError as exc:
                code = exc.code
                LOGGER.warning("mail.request_failed account=%s code=%s", key, code)
                raise
            finally:
                def finish(connection):
                    """遗忘期间返回的正文不再持久保存；原请求状态仍如实保留。"""
                    keep = job_id is not None and connection.execute(
                        "SELECT 1 FROM jobs WHERE id=? AND state!='withdrawn'", (job_id,)).fetchone() is not None
                    connection.execute("UPDATE source_requests SET state=?,error_code=?,result_json=? WHERE id=?",
                                       (state, code, encode(result) if keep and state == "confirmed" else None, receipt))
                    if code == "mail_auth_required":
                        connection.execute("UPDATE source_accounts SET status='auth_required',error_code=? WHERE id=? AND version=?",
                                           (code, key, account["version"]))
                await asyncio.shield(self.db.call(finish, write=True))

    async def close_account(self, key):
        """停用或更换账号时关闭旧进程，不改变来源和请求历史。"""
        previous = self.connections.pop(key, None)
        if previous:
            await previous[1].close()

    async def close(self):
        """宿主退出按账号回收全部 SDK 连接和子进程。"""
        for key in tuple(self.connections):
            await self.close_account(key)
