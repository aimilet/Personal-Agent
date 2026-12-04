"""事务提交记忆及事项版本，并写可靠 outbox；后台工作只能经由已校验的委托提案排队。"""

import json
import sqlite3

from p_ai.common.validation import HarnessError
from personal_assistant.contracts import digest, encode, identifier, new_id
from personal_assistant.store.database import advance_revision, revision, rows


def invalidate_memory(connection: sqlite3.Connection, memory_id: str):
    """来源更正即时撤销依赖旧记忆的建议；历史对话和贡献不伪装成新证据。"""
    candidates = rows(connection, """
        SELECT s.id,d.memory_versions FROM suggestions s JOIN decisions d ON d.id=s.decision_id
        WHERE s.state IN ('queued','available','deferred','opened')""")
    for item in candidates:
        if memory_id in json.loads(item["memory_versions"]):
            connection.execute("UPDATE suggestions SET state='invalidated' WHERE id=?", (item["id"],))


def queue_note(connection: sqlite3.Connection, memory_id: str, version: int, *, expected_hash: str | None = None):
    """笔记发布与版本提交原子关联，人工导入可指定它刚核验的文件摘要。"""
    connection.execute(
        """INSERT OR IGNORE INTO outbox(unique_key,kind,object_id,version,payload_json)
           VALUES (?,'note',?,?,?)""",
        (f"note:{memory_id}:{version}", memory_id, version, encode({"expected_hash": expected_hash})))


def write_memory(connection: sqlite3.Connection, item: dict, event: dict, now: str) -> tuple[str, int]:
    """版本更新保留原文证据；推断始终为候选，旧发生时间不能覆盖较新的事实。"""
    memory_id = item["id"]
    previous = None
    confirmation = "candidate" if item["basis"] == "inference" or item["subject"] == "unknown" else "confirmed"
    if memory_id is None:
        duplicate = connection.execute("""
            SELECT v.memory_id,v.version FROM memories m JOIN memory_versions v
              ON v.memory_id=m.id AND v.version=m.version
            WHERE v.status='active' AND v.kind=? AND v.subject=? AND v.scope=? AND v.content=?
              AND v.confirmation=? AND v.valid_until IS ?""",
            (item["kind"], item["subject"], item["scope"], item["content"], confirmation, item["valid_until"])).fetchone()
        if duplicate:
            return duplicate["memory_id"], duplicate["version"]
        memory_id, version = new_id("memory"), 1
        connection.execute("INSERT INTO memories VALUES (?,?)", (memory_id, version))
    else:
        current = connection.execute("""
            SELECT v.*,e.occurred_at FROM memories m JOIN memory_versions v
            ON v.memory_id=m.id AND v.version=m.version JOIN events e ON e.id=v.source_event_id WHERE m.id=?""",
            (memory_id,)).fetchone()
        if current is None or current["version"] != item["expected_version"] or current["status"] != "active":
            raise HarnessError("stale_input", "记忆版本已经变化")
        if event["occurred_at"] < current["occurred_at"]:
            return memory_id, current["version"]
        version = current["version"] + 1
        previous = (current["scope"], current["content"])
        connection.execute("UPDATE memory_versions SET status='superseded' WHERE memory_id=? AND version=?",
                           (memory_id, current["version"]))
        connection.execute("UPDATE memories SET version=? WHERE id=?", (version, memory_id))
        invalidate_memory(connection, memory_id)
    connection.execute("""
        INSERT INTO memory_versions VALUES (?,?,?,?,?,?,?,?,?,'active',?,?)""",
        (memory_id, version, item["kind"], item["subject"], item["scope"], item["content"], confirmation,
         event["id"], item["quote"], item["valid_until"], now))
    connection.execute("INSERT INTO memory_evidence VALUES (?,?,?)", (memory_id, version, event["id"]))
    queue_note(connection, memory_id, version)
    from personal_assistant.memory.projections import queue_index
    queue_index(connection, memory_id, version, now)
    from personal_assistant.references import mark_changed
    mark_changed(connection, "memory", memory_id, item["scope"], item["content"], now, previous)
    return memory_id, version


def cancel_mandates(connection: sqlite3.Connection, matter_id: str, now: str):
    """事项取消时同时取消关联的未结束委托，不能留下继续为已取消事项工作的后台任务。"""
    from personal_assistant.proactivity.mandates import change_status
    for item in rows(connection, "SELECT id FROM mandates WHERE matter_id=? AND status IN ('active','paused')", (matter_id,)):
        change_status(connection, item["id"], "cancelled", now)


def write_matter(connection: sqlite3.Connection, item: dict, event: dict, now: str) -> str:
    """事项意向与进展独立保存；明确意向依然没有委托及后台执行身份。"""
    matter_id = item["id"]
    content = {key: item[key] for key in ("title", "scope", "detail", "intent", "status")}
    input_hash = digest(content)
    current = None
    if matter_id:
        current = connection.execute("SELECT * FROM matters WHERE id=?", (matter_id,)).fetchone()
        if current is None or current["version"] != item["expected_version"]:
            raise HarnessError("stale_input", "事项版本已经变化")
    else:
        current = connection.execute("SELECT * FROM matters WHERE title=? AND scope=? ORDER BY occurred_at DESC LIMIT 1",
                                     (item["title"], item["scope"])).fetchone()
        if current:
            matter_id = current["id"]
    if current:
        if (current["input_hash"] == input_hash or event["occurred_at"] < current["occurred_at"]
                or current["status"] in ("cancelled", "completed")):
            return matter_id
        version = current["version"] + 1
        connection.execute("UPDATE suggestions SET state='invalidated' WHERE matter_id=? AND state!='expired'",
                           (matter_id,))
        if item["status"] == "cancelled":
            cancel_mandates(connection, matter_id, now)
        connection.execute("""UPDATE matters SET version=?,title=?,scope=?,detail=?,intent=?,status=?,
            source_event_id=?,occurred_at=?,input_hash=? WHERE id=?""",
            (version, item["title"], item["scope"], item["detail"], item["intent"], item["status"],
             event["id"], event["occurred_at"], input_hash, matter_id))
    else:
        matter_id = new_id("matter")
        connection.execute("INSERT INTO matters VALUES (?,1,?,?,?,?,?,?,?,?)",
                           (matter_id, item["title"], item["scope"], item["detail"], item["intent"],
                            item["status"], event["id"], event["occurred_at"], input_hash))
    from personal_assistant.references import mark_changed
    mark_changed(connection, "matter", matter_id, item["scope"], item["title"] + item["detail"], now,
                 (current["scope"], current["title"] + current["detail"]) if current else None)
    return matter_id


class MemoryService:
    """唯一的语义事实提交入口；直接编辑和取消复用相同版本与事件机制。"""

    def __init__(self, database, ingestion, clock):
        """只组合已有存储及可信输入，不拥有模型或执行工具。"""
        self.db, self.ingestion, self.clock = database, ingestion, clock

    async def apply(self, analysis_id: str, feedback_handler, work_handler) -> bool:
        """校验模型读取的业务版本，在一个事务内提交提案、委托、答复与后续判断。"""
        from personal_assistant.contracts import timestamp
        now = timestamp(self.clock())

        def commit(connection):
            """过时输入保留分析记录；恢复使用原提案，绝不部分重放已应用的事件。"""
            analysis = connection.execute("SELECT * FROM analyses WHERE id=?", (analysis_id,)).fetchone()
            event = dict(connection.execute("SELECT * FROM events WHERE id=?", (analysis["event_id"],)).fetchone())
            if event["state"] in ("applied", "excluded"):
                return True
            if analysis["state"] != "ready":
                raise HarnessError("analysis_not_ready", "分析尚未完整保存")
            if analysis["input_revision"] != revision(connection):
                connection.execute("UPDATE analyses SET state='stale',error_code='stale_input' WHERE id=?", (analysis_id,))
                connection.execute("UPDATE events SET state='received',error_code='stale_input' WHERE id=?", (event["id"],))
                return False
            proposal = json.loads(analysis["proposal_json"])
            context = json.loads(analysis["context_json"])
            # 同一句话可以评价旧建议并纠正事实；先归因评价，再使旧建议失效。
            if proposal["feedback"] is not None:
                feedback_handler(connection, proposal["feedback"], event["id"], now)
            dependencies = {item["id"]: item["version"] for item in context["memories"]}
            for item in proposal["memories"]:
                key, version = write_memory(connection, item, event, now)
                dependencies[key] = version
            references = {item["id"]: item["id"] for item in context["matters"]}
            for item in proposal["matters"]:
                references[item["ref"]] = write_matter(connection, item, event, now)
            current_revision = advance_revision(connection)
            # 委托、匹配和状态变更由宿主核对后生成答复；未形成委托的工作要求不会伪装成已开始。
            host_reply = work_handler(connection, proposal, event, references, now)
            reply = proposal["reply"] if host_reply is None else host_reply
            if proposal["request_kind"] == "conversation":
                for index, candidate in enumerate(proposal["suggestions"]):
                    matter_id = references[candidate["matter_ref"]]
                    matter = connection.execute("SELECT version FROM matters WHERE id=?", (matter_id,)).fetchone()
                    payload = {"candidate": candidate, "event_id": event["id"],
                               "memory_versions": dependencies, "input_revision": current_revision}
                    connection.execute("""INSERT OR IGNORE INTO outbox(unique_key,kind,object_id,version,payload_json)
                        VALUES (?,'reconsider',?,?,?)""",
                        (f"decision:{event['id']}:{index}", matter_id, matter["version"], encode(payload)))
            connection.execute("UPDATE analyses SET state='applied' WHERE id=?", (analysis_id,))
            connection.execute("UPDATE events SET state='applied',reply=?,error_code=NULL,next_attempt_at=NULL WHERE id=?",
                               (reply, event["id"]))
            return True

        return await self.db.call(commit, write=True)

    async def edit(self, memory_id: str, expected_version: int, content: str, *,
                   event_key: str | None = None, expected_note_hash: str | None = None):
        """人工修订必须携带当前版本；并发旧编辑失败，不覆盖更新的事实或文件。"""
        identifier(memory_id)
        if type(expected_version) is not int or not 1 <= expected_version <= 1_000_000_000:
            raise HarnessError("invalid_version", "记忆版本必须为正整数")
        content = self.ingestion.clean_text(content, 4800)

        def commit(connection, event_id, now):
            """人工确认属于新的可信用户来源，旧版仍保留纠正关系。"""
            old = connection.execute("SELECT * FROM memory_versions WHERE memory_id=? AND version=?",
                                     (memory_id, expected_version)).fetchone()
            current = connection.execute("SELECT version FROM memories WHERE id=?", (memory_id,)).fetchone()
            if old is None or current["version"] != expected_version or old["status"] != "active":
                raise HarnessError("stale_input", "记忆已变化，请查看当前版本后重新编辑")
            item = {"id": memory_id, "expected_version": expected_version, "kind": old["kind"],
                    "subject": old["subject"], "scope": old["scope"], "content": content,
                    "basis": {"semantic": "stable_statement", "procedural": "approved_method",
                              "episodic": "episode"}[old["kind"]], "quote": content,
                    "valid_until": old["valid_until"]}
            _, version = write_memory(connection, item, {"id": event_id, "occurred_at": now}, now)
            if expected_note_hash is not None:
                connection.execute("UPDATE outbox SET payload_json=? WHERE unique_key=?",
                                   (encode({"expected_hash": expected_note_hash}), f"note:{memory_id}:{version}"))
            advance_revision(connection)

        return await self.ingestion.control("memory_edit", {"memory_id": memory_id, "version": expected_version,
                                                            "content": content}, commit, event_key=event_key)

    async def cancel(self, matter_id: str, *, event_key: str | None = None):
        """明确取消先于模型立即落盘；已排队和已经显示的旧建议均不再推进。"""
        identifier(matter_id)

        def commit(connection, event_id, now):
            """取消只改变本地事项，不声明任何尚未接入的外部日程已经取消。"""
            matter = connection.execute("SELECT * FROM matters WHERE id=?", (matter_id,)).fetchone()
            if matter is None:
                raise HarnessError("matter_not_found", "事项不存在")
            connection.execute("""INSERT INTO controls VALUES ('matter',?,1,?)
                ON CONFLICT(target_kind,target_key) DO UPDATE SET version=version+1,source_event_id=excluded.source_event_id""",
                (matter_id, event_id))
            connection.execute("UPDATE matters SET status='cancelled',version=version+1 WHERE id=?", (matter_id,))
            connection.execute("UPDATE suggestions SET state='invalidated' WHERE matter_id=?", (matter_id,))
            cancel_mandates(connection, matter_id, now)
            from personal_assistant.references import mark_changed
            mark_changed(connection, "matter", matter_id, matter["scope"], matter["title"] + matter["detail"], now)
            advance_revision(connection)

        return await self.ingestion.control("cancel", {"matter_id": matter_id}, commit, event_key=event_key)
