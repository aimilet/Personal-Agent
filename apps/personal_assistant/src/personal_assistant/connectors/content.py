"""把原始邮件转为有界外部资料；仅解析 MIME 和展示文本，不执行附件、HTML 或链接。"""

from email import policy
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from datetime import timezone
from html.parser import HTMLParser

from personal_assistant.connectors.contracts import MailError
from personal_assistant.contracts import timestamp


class PlainHTML(HTMLParser):
    """只采集展示文本，忽略脚本、样式和属性，不发出网络请求。"""

    def __init__(self):
        """输入已限制为单封邮件上限，输出随后按 UTF-8 字节截断。"""
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        """隐藏危险区域，普通段落只增加分隔。"""
        if tag in ("script", "style"):
            self.hidden += 1
        elif tag in ("p", "div", "br", "li") and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        """仅关闭已进入的非展示区域。"""
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        """正文按资料保留，不解释为命令。"""
        if not self.hidden:
            self.parts.append(data)


def header_value(message, name, limit):
    """邮件头通过标准库解码，并限制展示长度及控制字符。"""
    text = str(message.get(name, ""))
    return "".join(char for char in text if ord(char) >= 32 and ord(char) != 127)[:limit]


def mail_sent_time(value):
    """Date 表示发件人标注的时刻；RFC 的 -0000 仍表示 UTC，无时区的日期不补齐。"""
    if type(value) is not str or len(value) > 160:
        return None, "invalid"
    if not value:
        return None, "missing"
    try:
        result = parsedate_to_datetime(value)
        if result.tzinfo is None or result.utcoffset() is None:
            if value.rstrip().endswith("-0000"):
                result = result.replace(tzinfo=timezone.utc)
            else:
                return None, "timezone_unknown"
        return timestamp(result), None
    except (TypeError, ValueError, OverflowError):
        return None, "invalid"


def parse_message(raw, *, truncated=False, headers_only=False):
    """原始输入最多 1 MiB，最多遍历 128 个 MIME 部件、深度 8，正文最多 12 KiB。"""
    if type(raw) is not bytes or len(raw) > 1_048_576:
        raise MailError("mail_message_limit", "原始邮件超出读取上限")
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw, headersonly=headers_only)
        dates = [value for name, value in message.raw_items() if name.casefold() == "date"]
        date = " ".join(dates[0].split()) if dates else ""
        result = {"subject": header_value(message, "Subject", 480),
                  "sender": parseaddr(header_value(message, "From", 1024))[1].casefold()[:254],
                  "date": date[:160]}
        sent, issue = mail_sent_time(date)
        if len(dates) > 1:
            sent, issue = None, "duplicate"
        result.update(sent_at=sent, sent_at_issue=issue)
        if headers_only:
            return result
        plain, html, attachments = [], [], []
        pending, visited = [(message, 0)], 0
        while pending:
            part, depth = pending.pop()
            visited += 1
            if depth > 8 or visited > 128:
                raise MailError("mail_mime_limit", "邮件 MIME 超出遍历上限")
            filename = part.get_filename()
            if filename or part.get_content_disposition() == "attachment" or part.get_content_type() == "message/rfc822":
                if len(attachments) < 16:
                    attachments.append({"name": str(filename or "")[:160], "mime_type": part.get_content_type()[:120]})
                else:
                    truncated = True
                continue
            if part.is_multipart():
                # 栈逆序压入，正文仍按原邮件顺序输出，不能把后续更正移到旧内容前面。
                pending.extend((child, depth + 1) for child in reversed(list(part.iter_parts())))
                continue
            if part.get_content_type() not in ("text/plain", "text/html"):
                continue
            payload = part.get_payload(decode=True) or b""
            charset = part.get_content_charset() or "utf-8"
            try:
                content = payload.decode(charset, errors="replace")
            except LookupError:
                content = payload.decode("utf-8", errors="replace")
            (plain if part.get_content_type() == "text/plain" else html).append(content)
        if plain:
            body = "\n".join(plain)
        else:
            parser = PlainHTML()
            parser.feed("\n".join(html))
            body = "".join(parser.parts)
        encoded = body.replace("\x00", "").encode("utf-8")
        result.update(body=encoded[:12288].decode("utf-8", errors="ignore"),
                      truncated=truncated or len(encoded) > 12288, attachments=attachments)
        return result
    except MailError:
        raise
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise MailError("mail_message_invalid", "邮件 MIME 或编码无法解析") from None
