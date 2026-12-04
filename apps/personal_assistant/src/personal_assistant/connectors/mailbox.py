"""QQ IMAP 只读后端；固定 TLS 服务、UID 身份和分页边界，供独立 MCP 服务调用。"""

from contextlib import contextmanager
import imaplib
import json
import logging
import re
import socket
import ssl
import threading
from datetime import datetime

from personal_assistant.connectors.content import parse_message
from personal_assistant.connectors.contracts import MailAccount, MailError, MAX_RESULT, MAX_UID, page_limit, uid_number
from personal_assistant.contracts import timestamp

LOGGER = logging.getLogger(__name__)


class ImapMailbox:
    """每个业务调用独立打开只读连接；游标完全由客户端持有，不依赖进程内状态。"""

    def __init__(self, account: MailAccount, *, connector=None):
        """connector 只供可信测试宿主注入；产品配置不能指定任意地址或关闭 TLS 校验。"""
        self.account = account
        self.connector = connector or imaplib.IMAP4_SSL
        self.lock = threading.Lock()

    @contextmanager
    def connection(self):
        """使用 QQ 固定端点、系统 CA 和超时，登录结果及异常不泄露授权码。"""
        client = None
        with self.lock:
            try:
                client = self.connector("imap.qq.com", 993, ssl_context=ssl.create_default_context(), timeout=20)
                try:
                    client.login(self.account.email, self.account.code)
                except imaplib.IMAP4.error:
                    raise MailError("mail_auth_required", "QQ 拒绝授权，请检查 IMAP 服务开关和客户端授权码") from None
                status, _ = client.select('"' + self.account.mailbox + '"', readonly=True)
                if status != "OK":
                    raise MailError("mail_mailbox_unavailable", "无法只读打开指定邮箱文件夹")
                validity = self.number(client.response("UIDVALIDITY")[1])
                next_uid = self.number(client.response("UIDNEXT")[1], next_uid=True)
                yield client, validity, next_uid
            except MailError:
                raise
            except imaplib.IMAP4.error:
                raise MailError("mail_imap_rejected", "QQ IMAP 拒绝请求，请检查服务开关、授权码与文件夹") from None
            except (OSError, ssl.SSLError, socket.timeout):
                raise MailError("mail_connection_failed", "QQ 邮箱连接或 TLS 校验失败，已提交进度保留") from None
            finally:
                if client is not None:
                    try:
                        client.logout()
                    except (imaplib.IMAP4.error, OSError):
                        # 业务结果已经独立取得；关闭失败不能将它改成未完成或回显服务端响应。
                        try:
                            client.shutdown()
                        except OSError:
                            LOGGER.warning("mail.close_failed")

    @staticmethod
    def number(values, *, next_uid=False):
        """SELECT 返回的 UID 元信息必须是明确数值，缺失时不猜测世代。"""
        if not values or len(values) != 1 or type(values[0]) is not bytes or not values[0].isdigit():
            raise MailError("mail_response_invalid", "邮箱 UID 元信息无效")
        value = int(values[0])
        if not 1 <= value <= MAX_UID + int(next_uid):
            raise MailError("mail_response_invalid", "邮箱 UID 元信息越界")
        return value

    @staticmethod
    def search(client, first, last):
        """只生成已校验的 UID 范围；空区间不向 IMAP 发送反向范围。"""
        if first > last:
            return []
        status, values = client.uid("SEARCH", None, "UID", f"{first}:{last}")
        if status != "OK" or len(values) != 1 or type(values[0]) is not bytes or len(values[0]) > 900_000:
            raise MailError("mail_response_invalid", "邮箱 UID 列表无效或超出上限")
        parts = values[0].split()
        if len(parts) > 100_000 or any(not item.isdigit() for item in parts):
            raise MailError("mail_response_invalid", "邮箱 UID 列表无效或超出上限")
        result = sorted({int(item) for item in parts})
        if any(not first <= item <= last for item in result):
            raise MailError("mail_response_invalid", "邮箱返回了请求范围外的 UID")
        return result

    def fetch(self, client, validity, uid, *, headers_only=False):
        """BODY.PEEK 和服务端局部读取同时保持只读，并限制原始 MIME 的实际传输大小。"""
        uid_number(uid)
        section = "HEADER.FIELDS (FROM SUBJECT DATE)" if headers_only else ""
        maximum = 16384 if headers_only else 1_048_576
        status, response = client.uid("FETCH", str(uid), f"(UID RFC822.SIZE INTERNALDATE BODY.PEEK[{section}]<0.{maximum}>)")
        if status != "OK":
            raise MailError("mail_message_unavailable", "指定邮件无法读取")
        literals = [part for part in response if isinstance(part, tuple)]
        if not literals:
            return None  # 邮件在 SEARCH 后被移除，不使用另一个 UID 或序号代替。
        if len(literals) != 1 or len(literals[0]) != 2:
            raise MailError("mail_response_invalid", "邮件 FETCH 结构无效")
        header, raw = literals[0]
        if type(header) is not bytes or type(raw) is not bytes or len(raw) > maximum:
            raise MailError("mail_message_limit", "邮件 FETCH 超出读取上限")
        # IMAP 允许元信息出现在正文 literal 之后；只拼接属性片段，不把 MIME 正文当元信息解析。
        tails = [part for part in response if type(part) is bytes]
        if sum(map(len, tails)) + len(header) > 16384:
            raise MailError("mail_response_invalid", "邮件 FETCH 元信息超出上限")
        metadata = b" ".join([header, *tails])
        identities = re.findall(rb"\bUID ([0-9]{1,10})\b", metadata, re.I)
        sizes = re.findall(rb"\bRFC822\.SIZE ([0-9]{1,20})\b", metadata, re.I)
        if len(identities) != 1 or int(identities[0]) != uid or len(sizes) != 1:
            raise MailError("mail_response_invalid", "邮件 FETCH 身份与请求不一致")
        size = int(sizes[0])
        if not len(raw) <= size <= 18_446_744_073_709_551_615:
            raise MailError("mail_response_invalid", "邮件大小与返回字节不一致或超出范围")
        value = parse_message(raw, truncated=size > maximum, headers_only=headers_only)
        internal = re.findall(rb'\bINTERNALDATE "([^"]{1,80})"', metadata, re.I)
        if len(internal) != 1:
            raise MailError("mail_response_invalid", "服务器邮件接收时间缺失或重复")
        try:
            received = timestamp(datetime.strptime(internal[0].decode("ascii"), "%d-%b-%Y %H:%M:%S %z"))
        except (ValueError, UnicodeError):
            raise MailError("mail_response_invalid", "服务器邮件接收时间无效") from None
        value["server_received_at"] = received
        value.update(message_id=self.account.identity("message", validity, uid=uid))
        return value

    def status(self):
        """验证实际只读连接，返回账号和世代，不返回凭据或服务端原文。"""
        with self.connection() as (_, validity, next_uid):
            return {"ok": True, "account_id": self.account.account_id, "email": self.account.email,
                    "mailbox": self.account.mailbox, "state": "ready", "uidvalidity": validity, "uidnext": next_uid}

    def read(self, message_id):
        """指定身份必须属于当前连接和 UID 世代，读取不会改变已读标记。"""
        identity = self.account.decode(message_id, "message")
        uid_number(identity["uid"])
        with self.connection() as (client, validity, _):
            self.account.decode(message_id, "message", validity)
            value = self.fetch(client, validity, identity["uid"])
            if value is None:
                raise MailError("mail_message_missing", "指定邮件已不存在")
            return {"ok": True, **value}

    def list_messages(self, limit=20, cursor=None):
        """按 UID 倒序读取有界邮件头，正文留给指定邮件读取工具。"""
        page_limit(limit)
        with self.connection() as (client, validity, next_uid):
            before = next_uid
            if cursor is not None:
                before = self.account.decode(cursor, "list", validity)["before"]
                if type(before) is not int or not 1 <= before <= MAX_UID + 1:
                    raise MailError("mail_identity_invalid", "邮件分页位置无效")
            uids = self.search(client, 1, before - 1)
            selected = list(reversed(uids))[:limit]
            values = [value for uid in selected if (value := self.fetch(client, validity, uid, headers_only=True)) is not None]
            following = self.account.identity("list", validity, before=min(selected)) if len(uids) > len(selected) else None
            return {"ok": True, "messages": values, "next_cursor": following}

    def sync(self, limit=20, cursor=None):
        """首次固定快照上界，后续仅接收更大的 UID；每页游标由应用与来源事务一同提交。"""
        page_limit(limit)
        with self.connection() as (client, validity, next_uid):
            after, until, initial = 0, next_uid - 1, True
            if cursor is not None:
                saved = self.account.decode(cursor, "sync", validity)
                after, until, initial = saved["after"], saved["until"], saved["initial"]
                uid_number(after, zero=True)
                if type(initial) is not bool:
                    raise MailError("mail_identity_invalid", "同步游标的初始状态无效")
                until = next_uid - 1 if until is None else uid_number(until, zero=True)
                if until < after or until >= next_uid:
                    raise MailError("mail_identity_invalid", "同步游标的位置越界")
            uids = self.search(client, after + 1, until)
            values, consumed = [], after
            for uid in uids[:limit]:
                value = self.fetch(client, validity, uid)
                if value is not None:
                    if len(json.dumps([*values, value], ensure_ascii=False).encode()) > MAX_RESULT:
                        break
                    values.append(value)
                consumed = uid
            done = not uids or consumed >= uids[-1]
            if done:
                consumed = until
            following = self.account.identity("sync", validity, after=consumed,
                                              until=None if done else until, initial=False if done else initial)
            return {"ok": True, "messages": values, "cursor": following, "initial": initial, "done": done}
