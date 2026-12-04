"""QQ 邮箱配置、邮件身份及游标校验；供 MCP 服务与应用宿主共用，不执行网络。"""

import base64
from dataclasses import dataclass, field
import json
import re

from p_ai.common.validation import HarnessError, bounded_text, json_object

MAX_UID = 4_294_967_295
MAX_RESULT = 240_000
OPERATIONS = ("mail_read_message",)
POLL_INTERVAL = {"type": "integer", "minimum": 15, "maximum": 3600}
DAILY_REQUESTS = {"type": "integer", "minimum": 1, "maximum": 100000}
DEFAULT_DAILY_REQUESTS = 3000


class MailError(HarnessError):
    """只携带可公开的错误码与固定说明，不回显 IMAP 响应或授权码。"""


def polling_settings(interval_seconds, daily_requests):
    """维护入口与窗口共用轮询边界，布尔值和数值字符串不能绕过实际整数校验。"""
    if (type(interval_seconds) is not int or not POLL_INTERVAL["minimum"] <= interval_seconds <= POLL_INTERVAL["maximum"]
            or type(daily_requests) is not int or not DAILY_REQUESTS["minimum"] <= daily_requests <= DAILY_REQUESTS["maximum"]):
        raise MailError("mail_polling_invalid", "轮询周期须为 15—3600 秒，日额度须为 1—100000 次")


def email_address(value):
    """限定个人 QQ 地址，拒绝显示名、控制字符和多个地址。"""
    bounded_text(value, "QQ 邮箱", 254)
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}@qq\.com", value, re.I) is None:
        raise MailError("mail_email_invalid", "请填写个人 QQ 邮箱地址，例如账号名@qq.com")
    return value.casefold()


def authorization_code(value):
    """QQ 第三方客户端授权码为十六个字母；错误信息不包含输入。"""
    if type(value) is not str or re.fullmatch(r"[A-Za-z]{16}", value) is None:
        raise MailError("mail_authorization_invalid", "QQ 授权码须为十六个字母，请从私有文件导入")
    return value


def mailbox_name(value):
    """首批使用有界 ASCII 文件夹名，拒绝 IMAP 引号、分隔和控制字符。"""
    bounded_text(value, "邮箱文件夹", 120)
    if re.fullmatch(r"[A-Za-z0-9_. /-]+", value) is None or value.strip() != value:
        raise MailError("mail_mailbox_invalid", "文件夹名称只接受字母、数字、空格及下划线、点、斜线、连字符")
    return value


def page_limit(value):
    """分页数量必须是实际整数，布尔值或字符串不会转换为整数。"""
    if type(value) is not int or not 1 <= value <= 100:
        raise MailError("mail_limit_invalid", "limit 须为 1 到 100 的整数")
    return value


def uid_number(value, *, zero=False):
    """校验 UID 及世代，空邮箱的推进位置可以为零。"""
    if type(value) is not int or not (0 if zero else 1) <= value <= MAX_UID:
        raise MailError("mail_identity_invalid", "邮件 UID 或世代无效")
    return value


@dataclass(frozen=True)
class MailAccount:
    """固定服务账号及文件夹；授权码不参与 repr 或任何模型可见结果。"""
    account_id: str
    account_version: int
    email: str
    mailbox: str
    code: str = field(repr=False)

    @classmethod
    def from_dict(cls, value):
        """私有账号文件字段必须齐全，不能携带服务地址或额外运行参数。"""
        required = {"version", "account_id", "account_version", "email", "mailbox", "authorization_code"}
        if type(value) is not dict or set(value) != required or type(value["version"]) is not int or value["version"] != 1:
            raise MailError("mail_config_invalid", "邮箱配置版本或字段无效")
        key = value["account_id"]
        if type(key) is not str or re.fullmatch(r"qq_[a-f0-9]{32}", key) is None:
            raise MailError("mail_config_invalid", "邮箱连接身份无效")
        return cls(key, uid_number(value["account_version"]), email_address(value["email"]),
                   mailbox_name(value["mailbox"]), authorization_code(value["authorization_code"]))

    def identity(self, kind, validity, **fields):
        """身份同时绑定账号、文件夹和 UID 世代，禁止跨连接复用。"""
        value = {"v": 1, "kind": kind, "account": self.account_id, "mailbox": self.mailbox,
                 "validity": uid_number(validity), **fields}
        return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode()).decode().rstrip("=")

    def decode(self, value, kind, validity=None):
        """只解析有界游标；调用者继续验证各类位置字段和当前服务器世代。"""
        if type(value) is not str or len(value) > 2048 or re.fullmatch(r"[A-Za-z0-9_-]+", value) is None:
            raise MailError("mail_identity_invalid", "邮件身份或游标格式无效")
        try:
            raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
            result = json_object(raw.decode(), 2048)
        except (ValueError, UnicodeError, HarnessError):
            raise MailError("mail_identity_invalid", "邮件身份或游标格式无效") from None
        expected = {"v", "kind", "account", "mailbox", "validity"}
        expected |= {"uid"} if kind == "message" else {"after", "until", "initial"} if kind == "sync" else {"before"}
        if (set(result) != expected or type(result.get("v")) is not int or result["v"] != 1
                or result.get("kind") != kind or result.get("account") != self.account_id or result.get("mailbox") != self.mailbox):
            raise MailError("mail_identity_invalid", "邮件身份或游标不属于当前账号和文件夹")
        uid_number(result["validity"])
        if validity is not None and result["validity"] != validity:
            raise MailError("mail_cursor_expired", "邮箱 UID 世代已改变，旧身份不能继续读取")
        return result


def grant_scope(value):
    """邮件委托只接受发件人、标题过滤及固定只读操作，不接受原始 IMAP 查询。"""
    if type(value) is not dict or set(value) != {"sender", "subject_contains", "operations"}:
        raise MailError("mail_scope_invalid", "邮箱委托范围字段不完整")
    sender = value["sender"]
    if sender is not None:
        bounded_text(sender, "发件人", 254)
        if re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_\x60{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}", sender) is None:
            raise MailError("mail_scope_invalid", "发件人须为单一邮箱地址")
        sender = sender.casefold()
    subject = bounded_text(value["subject_contains"], "标题过滤", 280, empty=True)
    if type(value["operations"]) is not list or value["operations"] != list(OPERATIONS):
        raise MailError("mail_scope_invalid", "本期只支持 mail_read_message")
    return {"sender": sender, "subject_contains": subject, "operations": list(OPERATIONS)}
