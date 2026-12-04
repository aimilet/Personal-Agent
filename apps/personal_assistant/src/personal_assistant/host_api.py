"""固定宿主命令与参数契约；终端和 UI 共用原应用控制入口，请求 ID 进入持久事件去重。"""

from dataclasses import asdict

from p_ai.common.validation import HarnessError, object_schema, validate_schema
from personal_assistant.contracts import FEEDBACK_ACTIONS, identifier
from personal_assistant.connectors.contracts import DAILY_REQUESTS, POLL_INTERVAL
from personal_assistant import host_views

ID = {"type": "string", "minLength": 1, "maxLength": 160, "pattern": "^[A-Za-z0-9_.:-]+$"}
TEXT = {"type": "string", "minLength": 1, "maxLength": 16000}
BOOL = {"type": "boolean"}
VERSION = {"type": "integer", "minimum": 1, "maximum": 1000000000}
NULL_ID = {"anyOf": [ID, {"type": "null"}]}
EMPTY = object_schema({}, [])
HISTORY = object_schema({"history": BOOL}, [])
CONFIG_REVISION = {"type": "string", "pattern": "^(missing|[0-9a-f]{64})$"}
SERVER_NAME = {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,31}$"}
SCHEMAS = {
    **{key: EMPTY for key in ("hello", "status", "conversations", "memories", "matters", "mandates", "jobs", "sources", "shutdown", "drain")},
    "watch": object_schema({"instance": NULL_ID, "after": {"type": "integer", "minimum": -1, "maximum": 9007199254740991}}, ["instance", "after"]),
    "send": object_schema({"text": TEXT, "conversation_id": ID}, ["text", "conversation_id"]),
    "event": object_schema({"event_id": ID}, ["event_id"]),
    "conversation": object_schema({"conversation_id": ID}, ["conversation_id"]),
    "suggestions": HISTORY, "notices": HISTORY,
    "open": object_schema({"suggestion_id": ID}, ["suggestion_id"]),
    "shown": object_schema({"kind": {"enum": ["notice", "suggestion"]}, "id": ID}, ["kind", "id"]),
    "feedback": object_schema({"suggestion_id": ID, "action": {"enum": list(FEEDBACK_ACTIONS)}, "until": {"anyOf": [TEXT, {"type": "null"}]}}, ["suggestion_id", "action"]),
    "memory": object_schema({"memory_id": ID, "version": VERSION}, ["memory_id", "version"]),
    "edit": object_schema({"memory_id": ID, "version": VERSION, "content": TEXT}, ["memory_id", "version", "content"]),
    "forget": object_schema({"memory_id": ID, "version": VERSION}, ["memory_id", "version"]),
    "cancel": object_schema({"matter_id": ID}, ["matter_id"]),
    "mandate": object_schema({"mandate_id": ID, "status": {"enum": ["active", "paused", "cancelled"]}, "version": {"anyOf": [VERSION, {"type": "null"}]}}, ["mandate_id", "status"]),
    "answer": object_schema({"job_id": ID, "text": TEXT, "question_token": NULL_ID}, ["job_id", "text"]),
    "job": object_schema({"job_id": ID}, ["job_id"]),
    "artifact": object_schema({"job_id": ID, "path": {"type": "string", "minLength": 1, "maxLength": 240}}, ["job_id", "path"]),
    "mail_bind": object_schema({"mandate_id": ID, "account_id": ID, "scope": {"type": "object"}}, ["mandate_id", "account_id", "scope"]),
    "mail_disable": object_schema({"account_id": ID}, ["account_id"]),
    "mail_polling": object_schema({"account_id": ID, "version": VERSION, "interval_seconds": POLL_INTERVAL,
        "daily_requests": DAILY_REQUESTS, "expected_interval": POLL_INTERVAL, "expected_daily": DAILY_REQUESTS},
        ["account_id", "version", "interval_seconds", "daily_requests", "expected_interval", "expected_daily"]),
    "source_forget": object_schema({"account_id": ID, "message_id": {"type": "string", "minLength": 1, "maxLength": 2048,
        "pattern": "^[A-Za-z0-9_-]+$"}}, ["account_id", "message_id"]),
    "source_sync": object_schema({"account_id": ID}, []),
    "import_note": object_schema({"memory_id": ID}, ["memory_id"]),
    "memory_search": object_schema({"query": TEXT, "scopes": {"type": "array", "maxItems": 32, "items": TEXT}, "as_of": {"anyOf": [TEXT, {"type": "null"}]}}, ["query"]),
    "settings": EMPTY,
    "settings_save": object_schema({"section": {"enum": ["model", "skills", "assistant"]}, "expected": CONFIG_REVISION,
        "values": {"type": "object"}}, ["section", "expected", "values"]),
    "settings_mcp_save": object_schema({"expected": CONFIG_REVISION, "name": SERVER_NAME,
        "original_name": {"anyOf": [SERVER_NAME, {"type": "null"}]}, "definition": {"type": "object"}},
        ["expected", "name", "original_name", "definition"]),
    "settings_mcp_remove": object_schema({"expected": CONFIG_REVISION, "name": SERVER_NAME}, ["expected", "name"]),
    "settings_mcp_authorize": object_schema({"expected": CONFIG_REVISION, "assistant_expected": CONFIG_REVISION,
        "name": SERVER_NAME, "allowed": BOOL}, ["expected", "assistant_expected", "name", "allowed"]),
    "settings_mcp_test": object_schema({"expected": CONFIG_REVISION, "name": SERVER_NAME}, ["expected", "name"]),
    "settings_skills": object_schema({"expected": CONFIG_REVISION}, ["expected"]),
}
READ_ONLY = {"hello", "watch", "status", "conversations", "conversation", "event", "suggestions", "notices", "memories", "memory", "matters", "mandates", "jobs", "job", "artifact", "sources", "memory_search", "settings", "settings_skills"}


def validate_request(packet):
    """在业务入口之前拒绝未知方法、额外字段、错误类型及不透明身份越界。"""
    if type(packet) is not dict or set(packet) != {"version", "id", "instance", "method", "params"}:
        raise HarnessError("host_request_invalid", "本地请求字段不完整或包含额外字段")
    if type(packet["version"]) is not int or packet["version"] != 1:
        raise HarnessError("host_protocol_version", "客户端与宿主的通信版本不一致")
    identifier(packet["id"])
    if packet["instance"] is not None:
        identifier(packet["instance"])
    method = packet["method"]
    if type(method) is not str or method not in SCHEMAS:
        raise HarnessError("host_method_unknown", "宿主不支持这项操作")
    validate_schema(packet["params"], SCHEMAS[method], "宿主参数")
    return method, packet["params"]


async def dispatch(app, method, value, identity):
    """控制仍由原事务校验授权和版本；正文不能选择 Python 方法、账号或文件系统根。"""
    match method:
        case "settings": return app.configuration.snapshot()
        case "settings_save": return app.configuration.save(value["section"], value["expected"], value["values"])
        case "settings_mcp_save": return app.configuration.save_server(value["expected"], value["name"], value["definition"], value["original_name"])
        case "settings_mcp_remove": return app.configuration.remove_server(value["expected"], value["name"])
        case "settings_mcp_authorize": return app.configuration.authorize_server(value["expected"], value["assistant_expected"], value["name"], value["allowed"])
        case "settings_mcp_test": return await app.configuration.test_server(value["expected"], value["name"])
        case "settings_skills": return app.configuration.skill_catalog(value["expected"])
        case "status": return await app.status()
        case "conversations": return await host_views.conversations(app)
        case "conversation": return await host_views.conversation(app, value["conversation_id"])
        case "send": return asdict(await app.submit_message(value["text"], conversation_id=value["conversation_id"], event_key=identity))
        case "event": return await app.ingestion.event(value["event_id"])
        case "suggestions":
            items = await app.list_suggestions(history=value.get("history", False))
            return [{key: item[key] for key in ("id", "state", "text", "help_type", "matter_id", "created_at", "delivery_id", "shown_at", "conversation_id")} for item in items]
        case "notices": return await app.list_notices(history=value.get("history", False))
        case "open": return await app.open_suggestion(value["suggestion_id"])
        case "shown":
            if value["kind"] == "notice": await app.delivery.notice_shown(value["id"])
            else: await app.delivery.displayed(value["id"])
            return {"saved": True}
        case "feedback": return asdict(await app.submit_feedback(value["suggestion_id"], value["action"], until=value.get("until"), event_key=identity))
        case "memories": return await app.list_memories()
        case "memory": return await host_views.memory(app, value["memory_id"], value["version"])
        case "edit": return asdict(await app.edit_memory(value["memory_id"], value["version"], value["content"], event_key=identity))
        case "forget": return asdict(await app.forget_memory(value["memory_id"], value["version"], event_key=identity))
        case "cancel": return asdict(await app.cancel_matter(value["matter_id"], event_key=identity))
        case "matters": return await app.list_matters()
        case "mandates": return await app.list_mandates()
        case "mandate": return asdict(await app.change_mandate(value["mandate_id"], value["status"], expected_version=value.get("version"), event_key=identity))
        case "jobs": return await app.list_jobs()
        case "job": return await app.job(value["job_id"])
        case "answer": return asdict(await app.answer_job(value["job_id"], value["text"], question_token=value.get("question_token"), event_key=identity))
        case "artifact": return await host_views.artifact(app, value["job_id"], value["path"])
        case "sources": return await app.mail.status()
        case "mail_polling":
            result = await app.mail.configure_polling(app.ingestion, **value, event_key=identity)
            app._source_wake.set()
            return asdict(result)
        case "mail_bind": return asdict(await app.mail.bind(app.ingestion, value["mandate_id"], value["account_id"], value["scope"], event_key=identity))
        case "mail_disable":
            result = await app.mail.disable(app.ingestion, value["account_id"], event_key=identity)
            await app._changed()
            return asdict(result)
        case "source_forget":
            result = await app.mail.forget(app.ingestion, value["account_id"], value["message_id"], event_key=identity)
            await app._changed()
            return asdict(result)
        case "source_sync":
            await app.mail.check_now(app.ingestion, value.get("account_id"), event_key=identity)
            app._source_wake.set()
            return await app.mail.status()
        case "import_note": return asdict(await app.import_note(value["memory_id"], event_key=identity))
        case "memory_search": return await app.search_memories(value["query"], scopes=value.get("scopes", []), as_of=value.get("as_of"))
        case "drain":
            await app.drain(jobs=False)
            return {"flushed": True}
    raise HarnessError("host_method_unknown", "宿主不支持这项操作")
