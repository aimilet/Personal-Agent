"""提醒时间意图与宿主计算；contracts 校验原话，integration 登记意图，completion 在发布时解析完成后延时。"""

from datetime import timedelta
from decimal import Decimal, InvalidOperation
import re

from p_ai.common.validation import HarnessError, object_schema, validate_schema

MAX_OFFSET = 366 * 86400
QUOTE = {"type": "string", "minLength": 1, "maxLength": 400, "pattern": r"\S"}
RELATIVE = object_schema({"basis": {"enum": ["mail_sent", "work_completed"]},
    "offset_seconds": {"type": "integer", "minimum": 1, "maximum": MAX_OFFSET}, "quote": QUOTE},
    ["basis", "offset_seconds", "quote"])
ABSOLUTE = object_schema({"basis": {"const": "absolute"}, "at": {"type": "string", "minLength": 20, "maxLength": 64},
    "offset_seconds": {"type": "integer", "minimum": -MAX_OFFSET, "maximum": MAX_OFFSET}, "quote": QUOTE},
    ["basis", "at", "offset_seconds", "quote"])
TIMING_SCHEMA = {"oneOf": [RELATIVE, ABSOLUTE]}
REMINDER_SCHEMA = {"oneOf": [
    object_schema({"text": {"type": "string", "minLength": 1, "maxLength": 280},
                   "due_at": {"type": "string", "minLength": 20, "maxLength": 64}}, ["text", "due_at"]),
    object_schema({"text": {"type": "string", "minLength": 1, "maxLength": 280}, "timing": TIMING_SCHEMA}, ["text", "timing"]),
]}
DURATION = re.compile(r"(?<![0-9A-Za-z.零〇一二两三四五六七八九十百千万亿])"
                      r"(?P<number>[0-9]+(?:\.[0-9]+)?|[零〇一二两三四五六七八九十百千]+|半)\s*"
                      r"(?P<unit>小时|钟头|分钟?|秒钟?|hours?|minutes?|seconds?)(?![A-Za-z])", re.I)


def chinese_number(value: str) -> int:
    """只接受明确的中文整数；一两、十十和一百二等模糊或缺位写法要求澄清。"""
    digits = dict(zip("零〇一二两三四五六七八九", (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
    if not any(char in "十百千" for char in value):
        if len(value) != 1:
            raise ValueError("中文数字必须明确")
        return digits[value]
    result, digit, last_unit, zero = 0, None, 10000, False
    for char in value:
        if char in digits:
            number = digits[char]
            if digit is not None and not (digit == 0 and number > 0):
                raise ValueError("中文数字不能连续省略单位")
            if number == 0:
                if result == 0 or zero:
                    raise ValueError("零的位置无效")
                zero = True
            digit = number
        else:
            unit = {"十": 10, "百": 100, "千": 1000}[char]
            if unit >= last_unit or digit == 0 or digit is None and (result != 0 or unit != 10):
                raise ValueError("中文数位顺序无效")
            result += (1 if digit is None else digit) * unit
            digit, last_unit, zero = None, unit, False
    if digit == 0 or digit is not None and last_unit > 10 and not zero:
        raise ValueError("中文末位存在歧义")
    return result + (digit or 0)


def duration_seconds(quote: str) -> int:
    """引文必须包含唯一明确时长；几分钟、多个时长和不足一秒均要求补充信息。"""
    if type(quote) is not str or not 1 <= len(quote) <= 400:
        raise HarnessError("reminder_duration_ambiguous", "提醒时长需要有界的原文引述")
    matches = list(DURATION.finditer(quote))
    if len(matches) != 1:
        raise HarnessError("reminder_duration_ambiguous", "需要唯一明确的时长；几分钟或过一会儿须先询问具体数字")
    match = matches[0]
    before, after = quote[:match.start()], quote[match.end():]
    if (re.search(r"(?:约|大概|近|至少|至多|不超过|几)\s*$", before)
            or re.search(r"[0-9零〇一二两三四五六七八九十百千]\s*(?:[~～〜–—-]|至|到|或)\s*$", before)
            or re.match(r"\s*(?:左右|上下|多|余|以内|以上|以下|来)", after)):
        raise HarnessError("reminder_duration_ambiguous", "近似时长或范围需要先确认具体数字")
    value, unit = match["number"], match["unit"].lower()
    try:
        number = Decimal("0.5") if value == "半" else Decimal(value) if value[0].isascii() else Decimal(chinese_number(value))
        factor = 3600 if unit in ("小时", "钟头", "hour", "hours") else 60 if unit in ("分", "分钟", "minute", "minutes") else 1
        result = number * factor
    except (InvalidOperation, ValueError, KeyError):
        raise HarnessError("reminder_duration_ambiguous", "提醒时长无法明确解析") from None
    if result != result.to_integral_value() or not 1 <= result <= MAX_OFFSET:
        raise HarnessError("invalid_reminder_offset", "提醒时长须为一秒至一年内的完整秒数")
    return int(result)


def validate_timing(value: dict) -> dict:
    """数值同时受 schema 和原话时长约束，模型不能把几分钟虚构成确定秒数。"""
    from personal_assistant.contracts import parse_time, timestamp
    validate_schema(value, TIMING_SCHEMA, "提醒时间意图")
    if type(value["offset_seconds"]) is not int:
        raise HarnessError("invalid_reminder_offset", "提醒秒数须为实际整数")
    if abs(value["offset_seconds"]) != duration_seconds(value["quote"]):
        raise HarnessError("reminder_duration_mismatch", "提醒秒数与时长引文不一致")
    duration = DURATION.search(value["quote"])
    before, after = value["quote"][:duration.start()], value["quote"][duration.end():]
    earlier = re.search(r"(?:提前|前|before)\s*$", before, re.I) or re.match(r"\s*(?:前|before|earlier)", after, re.I)
    later = re.search(r"(?:后|after)\s*$", before, re.I) or re.match(r"\s*(?:后|after|later)", after, re.I)
    if earlier and value["offset_seconds"] > 0 or later and value["offset_seconds"] < 0:
        raise HarnessError("reminder_duration_mismatch", "提前或延后的方向与时长引文不一致")
    result = dict(value)
    if value["basis"] == "absolute":
        result["at"] = timestamp(parse_time(value["at"]))
    return result


def anchored_reminder(text: str, timing: dict, anchor) -> dict:
    """按已经校验的规范意图计算时刻；登记解析与发布后重定位共用同一处算术。"""
    from personal_assistant.contracts import timestamp
    try:
        due = anchor + timedelta(seconds=timing["offset_seconds"])
    except OverflowError:
        raise HarnessError("invalid_reminder_time", "提醒时刻超出支持范围") from None
    return {"text": text, "due_at": timestamp(due), "timing": timing, "basis_at": timestamp(anchor)}


def publication_reminders(checked: list[dict], published_at) -> list[dict]:
    """只消费已经解析校验的提醒；最后一次引用复核之后再定位完成后延时，不重跑耗时的 schema/引文解析。"""
    from personal_assistant.contracts import parse_time
    result = []
    for value in checked:
        item = dict(value)
        elapsed_allowed = item.pop("allow_elapsed")
        if item.get("timing", {}).get("basis") == "work_completed":
            item = anchored_reminder(item["text"], item["timing"], published_at)
        due = parse_time(item["due_at"])
        if due > published_at + timedelta(days=366) or due <= published_at and not elapsed_allowed:
            raise HarnessError("invalid_reminder_time", "发布时提醒已过期或超出一年")
        item["elapsed"] = due <= published_at
        result.append(item)
    return result


def resolve_reminder(value: dict, published_at, *, sent_at: str | None = None, allow_elapsed: bool = False) -> dict:
    """完成后延时仅在实际发布时解析；邮件发送时间缺失时不换用发现或服务器接收时间。"""
    from personal_assistant.contracts import parse_time, timestamp
    published_at = parse_time(timestamp(published_at))
    if "timing" not in value:
        due = parse_time(value["due_at"])
        result = {"text": value["text"], "due_at": timestamp(due)}
    else:
        timing = validate_timing(value["timing"])
        basis = timing["basis"]
        if basis == "work_completed":
            anchor = published_at
        elif basis == "mail_sent":
            if sent_at is None:
                raise HarnessError("mail_time_unavailable", "邮件发送时间缺失或异常，须先补充明确时刻")
            anchor = parse_time(sent_at)
            if anchor > published_at:
                raise HarnessError("mail_time_unavailable", "邮件发送时刻晚于当前时间，须先确认明确时刻")
        else:
            anchor = parse_time(timing["at"])
        result = anchored_reminder(value["text"], timing, anchor)
        due = parse_time(result["due_at"])
    if due > published_at + timedelta(days=366) or due <= published_at and not allow_elapsed:
        raise HarnessError("invalid_reminder_time", "提醒时刻须在未来一年内；过期邮件不能重新从读信时刻计时")
    result["elapsed"] = due <= published_at
    return result
