"""宿主提供给终端和原生窗口的只读视图；来源按当前版本复核，文件只能从已登记产物中有界读取。"""

import json

from p_ai.common.validation import HarnessError
from personal_assistant.completion_files import read_artifact
from personal_assistant.contracts import identifier, timestamp
from personal_assistant.store.database import rows


async def conversations(app):
    """返回最近的话题；空库中的日常对话是可输入视图，不伪造消息或工作。"""
    result = await app.db.call(lambda c: rows(c, "SELECT id,title,suggestion_id,created_at FROM conversations ORDER BY created_at DESC LIMIT 100"))
    if not any(item["id"] == "main" for item in result):
        result.insert(0, {"id": "main", "title": "日常对话", "suggestion_id": None, "created_at": None})
    return result


async def conversation(app, key):
    """保留完整的近期消息；超过显示预算时只省略最早整条消息，原记录仍在库中。"""
    identifier(key)
    try:
        value = await app.interaction.conversation(key)
    except HarnessError as exc:
        if exc.code != "conversation_not_found" or key != "main":
            raise
        value = {"id": "main", "title": "日常对话", "messages": []}
    value["omitted"] = 0
    while len(json.dumps(value, ensure_ascii=False).encode()) > 524288 and value["messages"]:
        value["messages"].pop(0)
        value["omitted"] += 1
    return value


async def memory(app, key, version):
    """查看当前有效记忆及原始来源；过时窗口不能读取已经撤回的来源正文。"""
    identifier(key)
    def read(connection):
        """来源、版本和有效期在同一次数据库读取中核对。"""
        found = connection.execute("""SELECT v.*,e.body,e.kind AS source_kind,e.conversation_id FROM memories m
            JOIN memory_versions v ON v.memory_id=m.id AND v.version=m.version
            JOIN events e ON e.id=v.source_event_id WHERE m.id=? AND m.version=? AND v.status='active'
            AND e.state!='excluded' AND (v.valid_until IS NULL OR v.valid_until>?)""", (key, version, timestamp(app.clock()))).fetchone()
        if found is None:
            raise HarnessError("stale_input", "这条记忆已改变或撤回，请刷新列表")
        value = dict(found)
        source = json.loads(value.pop("body"))
        value["source_text"] = source.get("text", source.get("content", ""))
        return value
    return await app.db.call(read)


async def artifact(app, job_id, relative):
    """只预览当前登记的 UTF-8 产物，不把返回路径交给 shell 或桌面程序执行。"""
    job = await app.job(job_id)
    if job["state"] != "completed" or not any(item["path"] == relative for item in job["artifacts"]):
        raise HarnessError("artifact_unavailable", "只能查看该工作已经交付的文件")
    metadata, raw = read_artifact(app.root / "workspaces" / job_id, relative, 131072)
    try:
        content = raw.decode("utf-8")
    except UnicodeError:
        raise HarnessError("artifact_encoding", "该文件不是可预览的 UTF-8 文本") from None
    current = await app.job(job_id)
    if current["state"] != "completed" or current["artifacts"] != job["artifacts"]:
        raise HarnessError("artifact_unavailable", "读取期间工作或交付范围已改变")
    registered = next(item for item in job["artifacts"] if item["path"] == relative)
    return {"path": relative, "content": content, "bytes": metadata["bytes"], "changed": registered.get("sha256") != metadata["sha256"]}
