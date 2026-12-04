"""事件、语义提案、委托及时间的严格契约；模型引用和版本由服务层继续核对。"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import PurePosixPath
import re
from uuid import uuid4

from p_ai.common.validation import (
    HarnessError, bounded_text, json_object, json_snapshot, object_schema, validate_schema,
)
from personal_assistant.reminder_times import REMINDER_SCHEMA, validate_timing


def identifier(value: str) -> str:
    """限制宿主对象 ID，禁止路径片段和终端控制字符进入对象入口。"""
    if type(value) is not str or re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value) is None:
        raise HarnessError("invalid_identifier", "对象 ID 格式无效")
    return value


def new_id(prefix: str) -> str:
    """正式身份只由宿主产生，提案中的临时引用不会成为文件名。"""
    return prefix + "_" + uuid4().hex


def timestamp(value: datetime) -> str:
    """将已知时刻规范为可排序 UTC 文本，不接受无时区时间。"""
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise HarnessError("invalid_time", "时间必须包含时区")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_time(value: str) -> datetime:
    """外部时间必须采用含时区的 ISO 8601 日期时间；不猜测用户所在时区。"""
    bounded_text(value, "时间", 64)
    if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)", value) is None:
        raise HarnessError("invalid_time", "时间须含日期、秒及明确时区")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        timestamp(result)
        return result.astimezone(timezone.utc)
    except ValueError:
        raise HarnessError("invalid_time", "时间格式或日期无效") from None


def encode(value: object) -> str:
    """稳定 JSON 用于持久内容和指纹，调用者先完成对应契约校验。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: object) -> str:
    """业务指纹不包含接收时间等无关字段，也不在普通日志中展示原文。"""
    return hashlib.sha256(encode(value).encode()).hexdigest()


def text_field(limit: int, *, empty: bool = False) -> dict:
    """构建有字符上限的字段，整个 JSON 另有 UTF-8 字节上限。"""
    return {"type": "string", "minLength": 0 if empty else 1, "maxLength": limit}


ID_FIELD = {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,80}$"}
NULLABLE_ID = {"anyOf": [ID_FIELD, {"type": "null"}]}
TIME_FIELD = {"anyOf": [text_field(64), {"type": "null"}]}
HELP_TYPES = ("planning", "comparison", "checklist", "follow_up")
FEEDBACK_ACTIONS = ("accept", "reject_category", "dismiss", "snooze",
                    "stop_matter", "stop_category", "retract")

MEMORY_SCHEMA = object_schema({
    "id": NULLABLE_ID, "expected_version": {"type": "integer", "minimum": 0},
    "kind": {"enum": ["episodic", "semantic", "procedural"]},
    "subject": {"enum": ["user", "other", "unknown"]},
    "scope": text_field(120), "content": text_field(1200),
    "basis": {"enum": ["episode", "stable_statement", "approved_method", "inference"]},
    "quote": text_field(1200), "valid_until": TIME_FIELD,
}, ["id", "expected_version", "kind", "subject", "scope", "content", "basis", "quote", "valid_until"])
MEMORY_SCHEMA["allOf"] = [
    {"if": {"properties": {"basis": {"const": basis}}},
     "then": {"properties": {"kind": {"const": kind}}}}
    for basis, kind in (("episode", "episodic"), ("stable_statement", "semantic"),
                        ("approved_method", "procedural"))
]

MATTER_SCHEMA = object_schema({
    "ref": ID_FIELD, "id": NULLABLE_ID,
    "expected_version": {"type": "integer", "minimum": 0},
    "title": text_field(160), "scope": text_field(120), "detail": text_field(1200, empty=True),
    "subject": {"enum": ["user", "other", "unknown"]},
    "intent": {"enum": ["mentioned", "tentative", "explicit"]},
    "status": {"enum": ["active", "deferred", "completed", "cancelled"]},
    "quote": text_field(1200),
}, ["ref", "id", "expected_version", "title", "scope", "detail", "subject", "intent", "status", "quote"])
MATTER_SCHEMA["allOf"] = [{
    "if": {"properties": {"subject": {"enum": ["other", "unknown"]}}},
    "then": {"properties": {"id": ID_FIELD, "status": {"const": "cancelled"},
                           "expected_version": {"type": "integer", "minimum": 1}}},
}]

SUGGESTION_SCHEMA = object_schema({
    "matter_ref": ID_FIELD, "help_type": {"enum": list(HELP_TYPES)},
    "text": text_field(280), "reason": text_field(400),
    "relevance": {"enum": ["low", "high"]}, "importance": {"enum": ["normal", "high"]},
    "not_before": TIME_FIELD,
}, ["matter_ref", "help_type", "text", "reason", "relevance", "importance", "not_before"])

FEEDBACK_SCHEMA = object_schema({
    "suggestion_id": ID_FIELD, "action": {"enum": list(FEEDBACK_ACTIONS)},
    "quote": text_field(1200), "until": TIME_FIELD,
}, ["suggestion_id", "action", "quote", "until"])

# 条目由分析阶段引用用户原话提出；执行模型只能声明实际文件，不能改变必需性或格式。
DELIVERABLE_SCHEMA = object_schema({
    "id": ID_FIELD, "kind": {"enum": ["text", "file", "reminder"]}, "required": {"type": "boolean"},
    "format": {"enum": ["text", "markdown", "json", "csv", None]},
    "path": {"anyOf": [text_field(240), {"type": "null"}]},
    "source_event_id": ID_FIELD, "quote": text_field(1200),
    "contains": {"type": "array", "maxItems": 8, "uniqueItems": True, "items": text_field(120)},
    "reminder": {"anyOf": [REMINDER_SCHEMA, {"type": "null"}]},
}, ["id", "kind", "required", "format", "path", "source_event_id", "quote", "contains", "reminder"])
DELIVERABLES_SCHEMA = {"type": "array", "maxItems": 16, "items": DELIVERABLE_SCHEMA}

# 委托只能来自可信用户消息中的明确要求；宿主核对原话、引用和时间后才建立。
MANDATE_SCHEMA = object_schema({
    "kind": {"enum": ["one_off", "ongoing"]}, "title": text_field(160),
    "request": text_field(1200), "quote": text_field(1200), "matter_ref": NULLABLE_ID,
    "trigger": {"anyOf": [text_field(400), {"type": "null"}]},
    "work": {"type": "boolean"}, "allow_reminders": {"type": "boolean"},
    "reminders": {"type": "array", "maxItems": 4, "items": REMINDER_SCHEMA},
    "deliverables": DELIVERABLES_SCHEMA,
}, ["kind", "title", "request", "quote", "matter_ref", "trigger", "work", "allow_reminders", "reminders", "deliverables"])
MANDATE_SCHEMA["allOf"] = [
    {"if": {"properties": {"kind": {"const": "ongoing"}}},
     "then": {"properties": {"trigger": text_field(400), "work": {"const": True}, "reminders": {"maxItems": 0}}}},
    {"if": {"properties": {"kind": {"const": "one_off"}}}, "then": {"properties": {"trigger": {"type": "null"}}}},
    {"if": {"properties": {"work": {"const": False}}}, "then": {"properties": {"reminders": {"minItems": 1}}}},
    {"if": {"properties": {"work": {"const": True}}}, "then": {"properties": {"deliverables": {"minItems": 1}}}},
]

MANDATE_MATCH_SCHEMA = object_schema({
    "mandate_id": ID_FIELD, "expected_version": {"type": "integer", "minimum": 1},
    "request": text_field(1200), "quote": text_field(1200),
    "deliverables": DELIVERABLES_SCHEMA,
}, ["mandate_id", "expected_version", "request", "quote", "deliverables"])

MANDATE_CHANGE_SCHEMA = object_schema({
    "mandate_id": ID_FIELD, "expected_version": {"type": "integer", "minimum": 1},
    "status": {"enum": ["active", "paused", "cancelled"]}, "quote": text_field(1200),
}, ["mandate_id", "expected_version", "status", "quote"])

# 用户控制和模型提案共用的委托状态迁移；完成和取消是终态。
MANDATE_TRANSITIONS = {("active", "paused"), ("active", "cancelled"), ("paused", "active"), ("paused", "cancelled")}

PROPOSAL_SCHEMA = object_schema({
    "reply": text_field(2000),
    "request_kind": {"enum": ["conversation", "work_request"]},
    "memories": {"type": "array", "maxItems": 8, "items": MEMORY_SCHEMA},
    "matters": {"type": "array", "maxItems": 4, "items": MATTER_SCHEMA},
    "suggestions": {"type": "array", "maxItems": 3, "items": SUGGESTION_SCHEMA},
    "feedback": {"anyOf": [FEEDBACK_SCHEMA, {"type": "null"}]},
    "mandate": {"anyOf": [MANDATE_SCHEMA, {"type": "null"}]},
    "mandate_matches": {"type": "array", "maxItems": 2, "items": MANDATE_MATCH_SCHEMA},
    "mandate_changes": {"type": "array", "maxItems": 4, "items": MANDATE_CHANGE_SCHEMA},
}, ["reply", "request_kind", "memories", "matters", "suggestions", "feedback",
    "mandate", "mandate_matches", "mandate_changes"])


@dataclass(frozen=True)
class Receipt:
    """接收成功仅表示事件已持久化，语义应用状态需要另行读取。"""

    event_id: str
    conversation_id: str | None
    duplicate: bool


def parse_proposal(raw: str, context: dict) -> dict:
    """验证完整提案及来源引用；任何一项不合法都不能部分写入业务状态。"""
    value = json_object(raw)
    validate_schema(value, PROPOSAL_SCHEMA, "事件提案")
    source = context["event"]["text"]
    available = {name: {item["id"]: item for item in context[name]}
                 for name in ("memories", "matters", "suggestions")}
    refs = set(available["matters"])
    changed = set()
    for group in ("memories", "matters"):
        for item in value[group]:
            if not item["quote"].strip() or item["quote"] not in source:
                raise HarnessError("unsupported_evidence", "提案必须引用当前用户消息中的原文")
            key = item["id"]
            if key is None:
                if item["expected_version"] != 0:
                    raise HarnessError("invalid_version", "新对象的预期版本必须为零")
            elif (key not in available[group] or key in changed
                  or item["expected_version"] != available[group][key]["version"]):
                raise HarnessError("invalid_reference", "提案引用了不可用对象、重复修改或错误版本")
            if key is not None:
                changed.add(key)
            if group == "matters":
                if item["subject"] != "user" and (key is None or item["status"] != "cancelled"):
                    raise HarnessError("invalid_matter_subject", "非本人事项只能用于撤销已有的误归属记录")
                if item["ref"] in refs and item["ref"] != key:
                    raise HarnessError("invalid_reference", "事项临时引用不能覆盖已有身份")
                refs.add(item["ref"])
                if key is None and item["status"] != "active":
                    raise HarnessError("invalid_transition", "新事项必须从活跃状态建立")
            else:
                valid_kind = {"episode": "episodic", "stable_statement": "semantic",
                              "approved_method": "procedural"}.get(item["basis"])
                if valid_kind and item["kind"] != valid_kind:
                    raise HarnessError("invalid_memory_basis", "记忆类型与支持依据不一致")
                if item["subject"] != "user" and item["basis"] != "episode":
                    raise HarnessError("invalid_memory_subject", "他人或未知主体不能确认为用户长期事实")
                if item["valid_until"] is not None:
                    item["valid_until"] = timestamp(parse_time(item["valid_until"]))
    if len({item["ref"] for item in value["matters"]}) != len(value["matters"]):
        raise HarnessError("invalid_reference", "事项临时引用重复")
    for candidate in value["suggestions"]:
        if candidate["matter_ref"] not in refs:
            raise HarnessError("invalid_reference", "建议必须关联输入中或本次提案中的事项")
        if candidate["not_before"] is not None:
            candidate["not_before"] = timestamp(parse_time(candidate["not_before"]))
    feedback = value["feedback"]
    if feedback is not None:
        key = feedback["suggestion_id"]
        if (key not in available["suggestions"] or feedback["quote"] not in source
                or not feedback["quote"].strip()
                or key != context["conversation"]["suggestion_id"] and key not in source):
            raise HarnessError("ambiguous_feedback", "反馈对象或原文不明确，不能产生偏好贡献")
        if feedback["until"] is not None:
            feedback["until"] = timestamp(parse_time(feedback["until"]))
            now = parse_time(context["now"])
            if not now < parse_time(feedback["until"]) <= now + timedelta(days=30):
                raise HarnessError("invalid_feedback_time", "延后时间必须在未来三十天内")
        if feedback["action"] != "snooze" and feedback["until"] is not None:
            raise HarnessError("invalid_feedback", "只有延后反馈可以指定时间")
        if feedback["action"] != "retract" and available["suggestions"][key]["state"] in ("invalidated", "expired"):
            raise HarnessError("stale_suggestion", "反馈建议已失效，不能继续应用旧状态")
    check_mandates(value, context, refs)
    return json_snapshot(value)


def reminder_time(value: str, now: datetime) -> str:
    """提醒必须晚于当前时刻且在一年内；不能确定时间时不应建立提醒。"""
    due = parse_time(value)
    if not now < due <= now + timedelta(days=366):
        raise HarnessError("invalid_reminder_time", "提醒时间必须晚于当前时刻且在一年内")
    return timestamp(due)


def delivery_path(value: str) -> str:
    """只接受工作目录内的规范相对路径；实际读取还须逐级拒绝链接和非普通文件。"""
    bounded_text(value, "交付路径", 240)
    path = PurePosixPath(value)
    if (path.is_absolute() or path.as_posix() != value or len(path.parts) > 16
            or any(part in (".", "..") for part in path.parts) or not path.parts
            or "\\" in value or ":" in value or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or len(value.encode("utf-8")) > 240):
        raise HarnessError("invalid_delivery_path", "交付路径须是工作目录内的规范相对路径，不能包含越界或控制字符")
    return value


def check_deliverables(items: list, sources: dict[str, str], *, allow_reminders: bool,
                       now: datetime | None = None, required: bool = True, dynamic_reminders: bool = False) -> list:
    """验证条目身份、原话和可判定条件；不把类型校验宣称为自然语言语义已被证明。"""
    validate_schema(items, DELIVERABLES_SCHEMA, "交付条目")
    if len({item["id"] for item in items}) != len(items) or required and not any(item["required"] for item in items):
        raise HarnessError("invalid_deliverables", "交付条目 ID 不得重复，工作至少需要一项必需交付")
    for item in items:
        source = sources.get(item["source_event_id"], "")
        if not item["quote"].strip() or item["quote"] not in source:
            raise HarnessError("invalid_deliverables", "交付要求须引用指定用户消息的逐字原文")
        if any(not value.strip() or value not in item["quote"] for value in item["contains"]):
            raise HarnessError("invalid_delivery_contains", "contains 须逐字来自要求引文，不能把参考资料中的事实冻结为交付条件")
        if item["kind"] == "reminder":
            if (not allow_reminders or item["reminder"] is None and not dynamic_reminders or item["format"] is not None
                    or item["path"] is not None or item["contains"]):
                raise HarnessError("invalid_deliverables", "提醒条目须在委托范围内并包含明确提醒，不使用文件字段")
            reminder = item["reminder"]
            if reminder is None:
                continue  # 持续委托只冻结提醒要求，当次工作在当前参考资料下登记实际时间。
            if not reminder["text"].strip():
                raise HarnessError("invalid_deliverables", "提醒内容不能为空白")
            if "timing" in reminder:
                reminder["timing"] = validate_timing(reminder["timing"])
                if reminder["timing"]["quote"] not in item["quote"]:
                    raise HarnessError("invalid_deliverables", "提醒时长必须逐字来自用户要求")
                if reminder["timing"]["basis"] == "mail_sent" and not dynamic_reminders:
                    raise HarnessError("invalid_deliverables", "邮件相对提醒须绑定持续邮件委托")
            else:
                reminder["due_at"] = (reminder_time(reminder["due_at"], now) if now is not None
                                      else timestamp(parse_time(reminder["due_at"])))
        else:
            if item["format"] is None or item["reminder"] is not None:
                raise HarnessError("invalid_deliverables", "文本和文件条目须指定受支持的格式，不使用提醒字段")
            if item["kind"] == "text" and item["path"] is not None:
                raise HarnessError("invalid_deliverables", "纯文本交付不绑定文件路径")
            if item["path"] is not None:
                delivery_path(item["path"])
                if item["path"] not in item["quote"]:
                    raise HarnessError("invalid_deliverables", "只有用户明确指定的文件路径才能冻结；否则 path 应为 null")
    return json_snapshot(items)


def check_mandates(value: dict, context: dict, refs: set) -> None:
    """委托、匹配和状态变更只能引用当前输入；全部通过后才允许进入事务。"""
    source, now = context["event"]["text"], parse_time(context["now"])
    mandate = value["mandate"]
    if mandate is not None:
        if (value["request_kind"] != "work_request" or not mandate["quote"].strip()
                or mandate["quote"] not in source):
            raise HarnessError("invalid_mandate", "委托必须来自明确的工作要求，并引用当前消息原文")
        if mandate["matter_ref"] is not None and mandate["matter_ref"] not in refs:
            raise HarnessError("invalid_mandate_reference", "mandate.matter_ref 必须完整引用已有事项 ID 或本次事项 ref")
        for item in mandate["reminders"]:
            if "timing" in item:
                raise HarnessError("invalid_reminder_time", "直接提醒需要明确时刻；完成后延时须作为后台交付条目")
            item["due_at"] = reminder_time(item["due_at"], now)
        check_deliverables(mandate["deliverables"], {context["event"]["id"]: source},
                           allow_reminders=mandate["allow_reminders"], now=now, required=mandate["work"],
                           dynamic_reminders=mandate["kind"] == "ongoing")
        if not mandate["work"] and mandate["deliverables"]:
            raise HarnessError("invalid_deliverables", "直接提醒使用 reminders，后台交付条目只用于 work=true")
    available = {item["id"]: item for item in context["mandates"]}
    touched = set()
    for match in value["mandate_matches"]:
        current = available.get(match["mandate_id"])
        if (current is None or current["kind"] != "ongoing" or current["status"] != "active"
                or current["version"] != match["expected_version"] or match["mandate_id"] in touched
                or not match["quote"].strip() or match["quote"] not in source):
            raise HarnessError("invalid_mandate_match", "只能匹配输入中仍有效的持续委托，并引用当前消息原文")
        touched.add(match["mandate_id"])
        check_deliverables(match["deliverables"], {context["event"]["id"]: source},
                           allow_reminders=bool(current["allow_reminders"]), now=now, required=False, dynamic_reminders=True)
        combined = json.loads(current["deliverables_json"]) + match["deliverables"]
        if len(combined) > 16 or len({item["id"] for item in combined}) != len(combined):
            raise HarnessError("invalid_deliverables", "新增交付条目不能覆盖持续委托原有 ID，也不能超过总数上限")
    for change in value["mandate_changes"]:
        current = available.get(change["mandate_id"])
        if (current is None or current["version"] != change["expected_version"]
                or (current["status"], change["status"]) not in MANDATE_TRANSITIONS
                or change["mandate_id"] in touched
                or not change["quote"].strip() or change["quote"] not in source):
            raise HarnessError("invalid_mandate_change", "委托状态变更引用了无效版本、迁移或原文")
        touched.add(change["mandate_id"])
