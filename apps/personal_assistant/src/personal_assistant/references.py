"""工作参考资料的版本化装配、来源复核与更新 outbox；SQLite 提交事实，Harness 只消费有界快照。

memory.service 在更正事务中标记受影响工作；Jobs 首次认领刷新资料，独立更新 worker 向运行中的 Loop 送达新修订。
"""

import asyncio
from dataclasses import replace
import json
import logging

from p_ai.common.validation import HarnessError
from p_ai.runtime.reference_types import ReferenceContext, ReferenceItem
from personal_assistant.contracts import encode, parse_time, timestamp
from personal_assistant.memory.retrieval import build_reference, relevant
from personal_assistant.store.database import rows

LOGGER = logging.getLogger(__name__)
UNFINISHED = "('queued','running','waiting_input','waiting_approval','waiting_effect','paused')"


def packet_from_snapshot(connection, job: dict, snapshot: dict, revision: int, now: str) -> tuple[ReferenceContext, list[dict]]:
    """把已提交材料变为通用条目；图模式保留来源路径和修订，未配置时图修订为 None。"""
    items, objects = [], []
    def add(key, layer, source, version, text, trust="derived", valid_until=None, historical=False, path=()):
        """同一身份的材料只装入一次，补读句柄回到本快照原文而不是即时查询数据库。"""
        if not text or any(item.id == key for item in items):
            return
        recorded = connection.execute("SELECT received_at FROM events WHERE id=?", (source,)).fetchone()
        if recorded is None:
            raise HarnessError("reference_source_missing", "资料来源缺少记录时间")
        items.append(ReferenceItem(key, layer, source, version, text, trust=trust, read_handle=key,
                                  valid_until=valid_until, recorded_at=recorded[0], historical=historical, path=tuple(path)))
    add("event:" + job["trigger_event_id"], "short_term", job["trigger_event_id"], 1, snapshot["message"], "user")
    if snapshot.get("external"):
        source = snapshot["external"]
        from personal_assistant.contracts import digest
        add("external:" + digest([source["account_id"], source["stream"], source["object_id"]]), "external", source["source_id"], source["version"], source["text"], "external")
    matter = snapshot.get("matter")
    if matter:
        source = connection.execute("SELECT source_event_id,version FROM matters WHERE id=?", (matter["id"],)).fetchone()
        if not matter.get("source_event_id") and (source is None or source["version"] != matter["version"]):
            raise HarnessError("reference_source_missing", "旧事项快照缺少可确认的历史来源，不能借用当前版本冒充")
        add("matter:" + matter["id"], "short_term", matter.get("source_event_id") or source[0], matter["version"],
            encode({key: matter[key] for key in ("title", "scope", "detail", "intent", "status")}), "user")
        objects.append({"kind": "matter", "id": matter["id"], "version": matter["version"]})
    for memory in snapshot["memories"]:
        original = connection.execute("SELECT source_event_id,valid_until FROM memory_versions WHERE memory_id=? AND version=?",
                                      (memory["id"], memory["version"])).fetchone()
        if original is None:
            raise HarnessError("reference_source_missing", "参考记忆缺少原始版本")
        add("memory:" + memory["id"], "long_term", original["source_event_id"], memory["version"], memory["content"],
            "user" if memory["confirmation"] == "confirmed" else "derived", original["valid_until"], path=memory.get("graph_path", ()))
        objects.append({"kind": "memory", "id": memory["id"], "version": memory["version"]})
    for event in snapshot["conversation"]:
        for key, trust in (("user", "user"), ("assistant", "derived"), ("work_result", "derived")):
            add("event:" + event["id"] + ":" + key, "short_term", event["id"], 1, event.get(key), trust, historical=True)
    for result in snapshot["previous_results"]:
        source = connection.execute("SELECT id FROM events WHERE source='assistant' AND source_event_id=?",
                                    ("job_result:" + result["job_id"],)).fetchone()
        if source:
            add("result:" + result["job_id"], "short_term", source[0], 1,
                encode({"result": result["result"], "artifacts": result["artifacts"]}), historical=True)
    omitted = snapshot["omitted"]
    packet = ReferenceContext(revision, now, tuple(items), graph_revision=snapshot.get("graph_revision"), omitted={"long_term": omitted["memories"],
        "short_term": omitted["conversation"] + omitted["previous_results"]})
    old = connection.execute("SELECT context_json FROM job_references WHERE job_id=? AND revision=?",
                             (job["id"], job["reference_revision"])).fetchone()
    if old:
        previous = ReferenceContext.from_dict(json.loads(old["context_json"]))
        current_ids = {item.id for item in packet.items}
        removed = tuple(item.id for item in previous.items if item.id not in current_ids)
        old_items = {item.id: item for item in previous.items}
        updated = tuple(replace(item, replaces=(f"{item.id}:v{old_items[item.id].version}",))
                        if item.id in old_items and item.version != old_items[item.id].version else item for item in packet.items)
        packet = replace(packet, items=updated, withdrawn=removed)
    return packet, objects


def save_reference(connection, job: dict, snapshot: dict, sources: list[str], now: str, reason: str) -> ReferenceContext:
    """资料正文、版本指针和来源清单同事务提交，历史修订只用于审计，不能作为当前事实补读。"""
    revision = job["reference_revision"] + 1
    packet, objects = packet_from_snapshot(connection, job, snapshot, revision, now)
    source_ids = set(sources) | {item.source_id for item in packet.items}
    source_hashes = {}
    for source_id in source_ids:
        source = connection.execute("SELECT state,body_hash FROM events WHERE id=?", (source_id,)).fetchone()
        if source is None or source["state"] == "excluded":
            raise HarnessError("reference_source_excluded", "参考资料引用了不存在或已撤回的来源")
        source_hashes[source_id] = source["body_hash"]
    connection.execute("""INSERT INTO job_references
        (job_id,revision,snapshot_json,context_json,sources_json,created_at,reason) VALUES (?,?,?,?,?,?,?)""",
        (job["id"], revision, encode(snapshot), encode(packet.to_dict()), encode(source_hashes), now, reason))
    connection.executemany("INSERT INTO job_reference_objects VALUES (?,?,?,?,?)",
        [(job["id"], revision, item["kind"], item["id"], item["version"]) for item in objects])
    connection.executemany("INSERT OR IGNORE INTO job_sources VALUES (?,?)", [(job["id"], key) for key in source_ids])
    connection.execute("UPDATE jobs SET reference_revision=?,reference_dirty=0,reference_json=? WHERE id=?",
                       (revision, encode(snapshot), job["id"]))
    if snapshot.get("external"):
        source = snapshot["external"]
        connection.execute("INSERT INTO job_external_sources VALUES (?,?,?,?,?,?)", (job["id"], revision,
            source["account_id"], source["stream"], source["object_id"], source["version"]))
    connection.execute("DELETE FROM reference_updates WHERE job_id=?", (job["id"],))
    if connection.execute("SELECT configured FROM graph_projection_state").fetchone()[0]:
        from personal_assistant.memory.views import queue_view
        queue_view(connection, "reference", job["id"], revision)
        queue_view(connection, "session", job["id"], revision)
    return packet


def refresh_reference(connection, job: dict, now: str, reason: str, graph=None) -> ReferenceContext:
    """从 SQLite 当前有效事实重建一次快照，不复用旧摘要，也不产生新的模型调用。"""
    mandate = dict(connection.execute("SELECT * FROM mandates WHERE id=?", (job["mandate_id"],)).fetchone())
    event = dict(connection.execute("SELECT * FROM events WHERE id=?", (job["trigger_event_id"],)).fetchone())
    if event["source"] == "mail":
        event["conversation_id"] = job["conversation_id"]
    original = json.loads(job["reference_json"])
    snapshot, sources = build_reference(connection, mandate, event, original["request"], now, graph=graph)
    if reason == "graph" and not job["reference_dirty"]:
        keys = ("memories", "matter", "conversation", "previous_results", "message", "request")
        if all(snapshot.get(key) == original.get(key) for key in keys):
            connection.execute("DELETE FROM reference_updates WHERE job_id=?", (job["id"],))
            raw = connection.execute("SELECT context_json FROM job_references WHERE job_id=? AND revision=?",
                                     (job["id"], job["reference_revision"])).fetchone()[0]
            return ReferenceContext.from_dict(json.loads(raw))
    return save_reference(connection, job, snapshot, sources, now, reason)


def mark_changed(connection, kind: str, object_id: str, scope: str, content: str, now: str, previous=None) -> None:
    """事实事务中立即标脏并写 outbox；只影响已引用对象或同一检索条件会命中的工作。"""
    connection.create_function("reference_relevant", 3, relevant, deterministic=True)
    old_scope, old_content = previous or (scope, content)
    # 与 build_reference 使用同一相关性函数；输入全部参数绑定，不能成为 SQL 或权限指令。
    connection.execute(f"""UPDATE jobs SET reference_dirty=1 WHERE reference_revision>0
        AND state IN ('queued','running','waiting_input','waiting_approval','waiting_effect','paused','completed') AND (
        EXISTS (SELECT 1 FROM job_reference_objects o WHERE o.job_id=jobs.id AND o.revision=jobs.reference_revision
            AND o.kind=? AND o.object_id=?) OR
        reference_relevant(title || ' ' || json_extract(reference_json,'$.request'),?,?)>0 OR
        reference_relevant(title || ' ' || json_extract(reference_json,'$.request'),?,?)>0)""",
        (kind, object_id, scope, content, old_scope, old_content))
    connection.execute(f"""INSERT INTO reference_updates(job_id,requested_at,cause_kind,cause_id)
        SELECT id,?,?,? FROM jobs WHERE reference_dirty=1 AND state IN {UNFINISHED}
        ON CONFLICT(job_id) DO UPDATE SET requested_at=excluded.requested_at,
            cause_kind=excluded.cause_kind,cause_id=excluded.cause_id""", (now, kind, object_id))


def validate_reference(connection, job: dict, revision: int, now: str) -> None:
    """工具准入和完成发布共用当前版本门；图投影号不能掩盖已更正或撤回的 SQLite 来源。"""
    if job["reference_dirty"] or revision != job["reference_revision"] or not revision:
        raise HarnessError("reference_changed", "工作资料已变化，须先消费新的参考修订")
    from personal_assistant.connectors.sources import validate_external_reference
    validate_external_reference(connection, job, revision)
    saved = connection.execute("SELECT sources_json FROM job_references WHERE job_id=? AND revision=?", (job["id"], revision)).fetchone()
    if saved is None:
        raise HarnessError("reference_source_missing", "参考修订没有持久来源清单")
    for source_id, body_hash in json.loads(saved[0]).items():
        source = connection.execute("SELECT state,body_hash FROM events WHERE id=?", (source_id,)).fetchone()
        if source is None or source["state"] == "excluded" or source["body_hash"] != body_hash:
            raise HarnessError("reference_changed", "参考来源已被更正或撤回")
    for item in rows(connection, "SELECT * FROM job_reference_objects WHERE job_id=? AND revision=?", (job["id"], revision)):
        if item["kind"] == "memory":
            current = connection.execute("""SELECT m.version,v.status,v.valid_until FROM memories m
                JOIN memory_versions v ON v.memory_id=m.id AND v.version=m.version WHERE m.id=?""", (item["object_id"],)).fetchone()
        else:
            current = connection.execute("SELECT version,status,NULL AS valid_until FROM matters WHERE id=?", (item["object_id"],)).fetchone()
        if (current is None or current["version"] != item["object_version"] or current["status"] not in ("active", "deferred", "completed")
                or current["valid_until"] is not None and current["valid_until"] <= now):
            raise HarnessError("reference_changed", "参考对象的当前版本或有效期已变化")


class References:
    """独立于模型等待的资料更新执行槽；内存 Event 只唤醒，可靠待办都在 SQLite。"""

    def __init__(self, database, clock, runner=None, graph=None):
        """复用宿主数据库、执行器与图投影网关，网络查询在业务事务外进行。"""
        self.db, self.clock, self.runner = database, clock, runner
        self.graph = graph
        self.lock = asyncio.Lock()

    async def step(self, job_id: str | None = None) -> bool:
        """刷新一个受影响工作并送达运行中的 Loop；崩溃后原 outbox 或持久当前指针均可恢复。"""
        async with self.lock:
            now = timestamp(self.clock())
            graph = None
            selected = None
            if self.graph is not None and self.graph.enabled:
                selected = await self.db.call(lambda c: c.execute("""SELECT j.id,j.title,j.reference_json
                    FROM jobs j LEFT JOIN reference_updates u ON j.id=u.job_id WHERE (? IS NULL OR j.id=?)
                    AND (u.job_id IS NOT NULL OR EXISTS (
                        SELECT 1 FROM job_reference_objects o JOIN memory_versions v
                        ON o.kind='memory' AND v.memory_id=o.object_id AND v.version=o.object_version
                        WHERE o.job_id=j.id AND o.revision=j.reference_revision
                        AND j.state IN ('queued','running','waiting_input','waiting_approval','waiting_effect','paused') AND v.valid_until<=?))
                    ORDER BY coalesce(u.requested_at,?),j.rowid LIMIT 1""", (job_id, job_id, now, now)).fetchone())
                if selected is not None:
                    graph = await self.graph.lookup(selected["title"] + " " + json.loads(selected["reference_json"])["request"], for_context=True)
            def commit(connection):
                """到期来源同样标记失效，未到期且无新变更时不产生参考修订。"""
                expired = rows(connection, f"""SELECT DISTINCT j.id FROM jobs j JOIN job_reference_objects o
                    ON o.job_id=j.id AND o.revision=j.reference_revision JOIN memory_versions v
                    ON o.kind='memory' AND v.memory_id=o.object_id AND v.version=o.object_version
                    WHERE j.state IN {UNFINISHED} AND v.valid_until IS NOT NULL AND v.valid_until<=?""", (now,))
                for job in expired:
                    connection.execute("UPDATE jobs SET reference_dirty=1 WHERE id=?", (job["id"],))
                    connection.execute("INSERT OR IGNORE INTO reference_updates VALUES (?,?,'expiry','clock')", (job["id"], now))
                row = connection.execute("""SELECT j.*,u.cause_kind FROM reference_updates u JOIN jobs j ON j.id=u.job_id
                    WHERE (? IS NULL OR j.id=?) ORDER BY u.requested_at,j.rowid LIMIT 1""", (job_id, job_id)).fetchone()
                if row is None:
                    return None
                job = dict(row)
                if selected is not None and job["id"] != selected["id"]:
                    return {"skipped": True}
                if job["state"] not in ("queued", "running", "waiting_input", "waiting_approval", "waiting_effect", "paused") or job["delivery_state"] == "blocked":
                    connection.execute("DELETE FROM reference_updates WHERE job_id=?", (job["id"],))
                    return {"skipped": True}
                packet = refresh_reference(connection, job, now, "graph" if job["cause_kind"] == "graph" else "source_changed", graph)
                return {"job_id": job["id"], "packet": packet}
            result = await self.db.call(commit, write=True)
            if result is None:
                return False
            if not result.get("skipped") and self.runner is not None:
                self.runner.update_reference(result["job_id"], result["packet"])
                LOGGER.info("job.reference_updated job=%s revision=%d", result["job_id"], result["packet"].revision)
            return True

    async def next_delay(self) -> float:
        """最近到期事实决定唤醒；资料读取本身不触发模型或新增记忆。"""
        now = self.clock()
        due = await self.db.call(lambda c: c.execute(f"""SELECT min(v.valid_until) FROM jobs j
            JOIN job_reference_objects o ON o.job_id=j.id AND o.revision=j.reference_revision
            JOIN memory_versions v ON o.kind='memory' AND v.memory_id=o.object_id AND v.version=o.object_version
            WHERE j.state IN {UNFINISHED} AND v.valid_until>?""", (timestamp(now),)).fetchone()[0])
        return max(0.05, min(60.0, (parse_time(due) - now).total_seconds())) if due else 60.0
