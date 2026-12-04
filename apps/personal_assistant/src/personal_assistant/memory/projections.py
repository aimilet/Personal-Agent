"""业务记忆到图进程的可靠更新与召回复核；SQLite 事务只登记意图，模型和图 I/O 在事务外执行。"""

import asyncio
from datetime import timedelta
import hashlib
import json
import logging
from pathlib import Path

from p_ai.common.validation import HarnessError
from personal_assistant.contracts import encode, timestamp
from personal_assistant.memory.gateway import GraphGateway
from personal_assistant.memory.graph_contracts import identifier, memory_input, query_input
from personal_assistant.memory.views import queue_view

LOGGER = logging.getLogger(__name__)


def queue_index(connection, memory_id: str, version: int, now: str):
    """与记忆版本同事务登记，不复制正文；后台发送前再读取来源及排除状态。"""
    source = connection.execute("SELECT source_event_id FROM memory_versions WHERE memory_id=? AND version=?",
                                (memory_id, version)).fetchone()[0]
    connection.execute("""INSERT OR IGNORE INTO graph_updates
        (id,kind,memory_id,version,source_id,payload_json,created_at) VALUES (?,'index',?,?,?,'{}',?)""",
        (f"gindex_{memory_id}_{version}", memory_id, version, source, now))


def queue_forget(connection, source_ids, event_id: str, now: str):
    """来源排除与图撤回待办同时提交；已排队的旧索引不允许再次发出。"""
    sources = sorted(source_ids)
    for offset in range(0, len(sources), 128):
        part = sources[offset:offset + 128]
        key = "gforget_" + hashlib.sha256(encode([event_id, part]).encode()).hexdigest()[:48]
        connection.execute("""INSERT OR IGNORE INTO graph_updates
            (id,kind,payload_json,created_at) VALUES (?,'forget',?,?)""", (key, encode({"source_ids": part}), now))
    connection.executemany("""UPDATE graph_updates SET state='cancelled',error_code='source_excluded'
        WHERE kind='index' AND source_id=? AND state IN ('pending','running','retry_due')""", [(item,) for item in sources])
    connection.executemany("DELETE FROM graph_bindings WHERE source_id=?", [(item,) for item in sources])
    revision = connection.execute("SELECT revision FROM graph_projection_state").fetchone()[0] + 1
    for item in connection.execute("SELECT kind,object_id FROM memory_view_publications"):
        queue_view(connection, item["kind"], item["object_id"], revision)
    # 实体名称也可能由已撤回来源推导；先清空关联视图，待剩余来源的新图代重新生成。
    connection.execute("DELETE FROM graph_entity_sources")
    connection.execute("UPDATE graph_projection_state SET state='purge_pending'")


def source_memory(connection, memory_id, version):
    """只读取未排除的确切来源版本，历史版仍可索引供显式历史查询。"""
    value = connection.execute("""SELECT v.memory_id AS id,v.version,v.source_event_id AS source_id,
        e.body_hash AS source_hash,v.kind,v.subject,v.scope,v.content,v.confirmation,
        v.created_at AS recorded_at,v.valid_until FROM memory_versions v JOIN events e ON e.id=v.source_event_id
        WHERE v.memory_id=? AND v.version=? AND v.status IN ('active','superseded') AND e.state!='excluded'""",
        (memory_id, version)).fetchone()
    return memory_input(dict(value)) if value else None


class GraphProjections:
    """图更新独立执行；读取只采纳可回到当前业务来源的命中，缺口由覆盖状态明确展示。"""

    def __init__(self, root, database, settings, clock):
        """未配置图进程时不启动新服务，已有关键词路径继续使用。"""
        self.db, self.clock = database, clock
        self.enabled = bool(settings.graph_python)
        self.gateway = GraphGateway(Path(settings.graph_python), Path(settings.graph_config), root / "state") if self.enabled else None
        self.wake, self.lock = asyncio.Event(), asyncio.Lock()
        self.active = None
        self.cache = {}
        self.sequence = 0

    async def recover(self):
        """回执丢失后重送同一操作身份，由图账本判定已完成或需要重建。"""
        await self.db.call(lambda c: c.execute("UPDATE graph_projection_state SET configured=?", (int(self.enabled),)), write=True)
        if self.enabled:
            await self.db.call(lambda c: c.execute("UPDATE graph_updates SET state='pending' WHERE state='running'"), write=True)

    async def changed(self):
        """遗忘立即打断仍在处理该来源的图进程；排除已经在业务事务中生效。"""
        if not self.enabled:
            return
        newest = await self.db.call(lambda c: c.execute("SELECT coalesce(max(sequence),0) FROM graph_updates").fetchone()[0])
        if newest != self.sequence:
            self.sequence = newest
            self.cache.clear()
        if self.active is not None:
            state = await self.db.call(lambda c: c.execute("SELECT state FROM graph_updates WHERE id=?", (self.active["id"],)).fetchone()[0])
            if state == "cancelled" and self.gateway.process is not None and self.gateway.process.returncode is None:
                try:
                    self.gateway.process.terminate()
                except ProcessLookupError:
                    LOGGER.info("graph.process_already_stopped")
        self.wake.set()

    async def step(self) -> bool:
        """认领、图操作、当前来源复核与回执落盘各有明确边界。"""
        if not self.enabled:
            return False
        async with self.lock:
            now = timestamp(self.clock())
            def claim(connection):
                """遗忘优先于索引；被撤回的来源不进入外部进程。"""
                row = connection.execute("""SELECT * FROM graph_updates WHERE state IN ('pending','retry_due')
                    AND (next_attempt_at IS NULL OR next_attempt_at<=?)
                    ORDER BY kind='forget' DESC,sequence LIMIT 1""", (now,)).fetchone()
                if row is None:
                    return None
                item = dict(row)
                if item["kind"] == "index":
                    value = source_memory(connection, item["memory_id"], item["version"])
                    if value is None:
                        connection.execute("UPDATE graph_updates SET state='cancelled',error_code='source_excluded' WHERE id=?", (item["id"],))
                        return {"skipped": True}
                    item["params"] = {"memory": value}
                else:
                    item["params"] = json.loads(item["payload_json"])
                connection.execute("UPDATE graph_updates SET state='running',attempts=attempts+1 WHERE id=?", (item["id"],))
                return item
            item = await self.db.call(claim, write=True)
            if item is None:
                return False
            if item.get("skipped"):
                return True
            self.active = item
            rebuilt = False
            try:
                try:
                    receipt = await self.gateway.request(item["id"], item["kind"], item["params"])
                except HarnessError as exc:
                    if exc.code != "graph_rebuild_required":
                        raise
                    await self.gateway.request("rebuild_" + item["id"], "rebuild", {})
                    rebuilt = True
                    receipt = await self.gateway.request(item["id"], item["kind"], item["params"])
                revision = receipt.get("revision")
                if type(revision) is not int or revision < 0:
                    raise HarnessError("graph_protocol", "图回执缺少有效修订")
                def publish(connection):
                    """处理期间来源已撤回时不发布映射，后续遗忘待办负责实际清理。"""
                    current = connection.execute("SELECT state FROM graph_updates WHERE id=?", (item["id"],)).fetchone()[0]
                    if current == "cancelled":
                        return
                    if item["kind"] == "index":
                        value = source_memory(connection, item["memory_id"], item["version"])
                        if value is None:
                            connection.execute("UPDATE graph_updates SET state='cancelled' WHERE id=?", (item["id"],))
                            return
                        if (receipt.get("memory_id") != value["id"] or receipt.get("version") != value["version"]
                                or receipt.get("source_id") != value["source_id"]):
                            raise HarnessError("graph_protocol", "图回执与发出的来源不一致")
                        episode = identifier(receipt.get("episode_id"), "图来源映射")
                        connection.execute("INSERT OR REPLACE INTO graph_bindings VALUES (?,?,?,?,?)",
                            (value["id"], value["version"], value["source_id"], episode, revision))
                        queue_view(connection, "memory", value["id"], value["version"])
                    elif receipt.get("purged") is not True:
                        raise HarnessError("graph_purge_pending", "图进程未确认旧内容清理完成")
                    connection.execute("UPDATE graph_updates SET state='done',error_code=NULL,next_attempt_at=NULL WHERE id=?", (item["id"],))
                    pending = connection.execute("SELECT 1 FROM graph_updates WHERE kind='forget' AND state NOT IN ('done','cancelled') LIMIT 1").fetchone()
                    connection.execute("UPDATE graph_projection_state SET revision=max(revision,?),state=?,error_code=NULL",
                                       (revision, "purge_pending" if pending else "ready"))
                    if item["kind"] == "forget" or rebuilt:
                        for view in connection.execute("SELECT kind,object_id FROM memory_view_publications"):
                            queue_view(connection, view["kind"], view["object_id"], revision)
                        connection.execute("DELETE FROM graph_entity_sources")
                        for binding in connection.execute("SELECT memory_id,version FROM graph_bindings"):
                            queue_view(connection, "memory", binding["memory_id"], binding["version"])
                    # 图中出现新关联后重新选择工作资料；真正内容未变时参考 worker 不增加输入版本。
                    connection.execute("""INSERT INTO reference_updates(job_id,requested_at,cause_kind,cause_id)
                        SELECT id,?,'graph','projection' FROM jobs WHERE state IN ('queued','running','waiting_input','waiting_approval','waiting_effect','paused')
                        ON CONFLICT(job_id) DO NOTHING""", (now,))
                await self.db.call(publish, write=True)
                self.cache.clear()
                LOGGER.info("graph.projected operation=%s revision=%d", item["id"], revision)
            except (HarnessError, OSError, ValueError) as exc:
                code = getattr(exc, "code", "graph_transport")
                def failed(connection):
                    """网络失败保留操作身份，达到尝试上限后等待显式重试；不刷新图进程额度。"""
                    row = connection.execute("SELECT state,attempts FROM graph_updates WHERE id=?", (item["id"],)).fetchone()
                    if row["state"] == "cancelled":
                        return
                    due = timestamp(self.clock() + timedelta(seconds=60))
                    state = "retry_due" if row["attempts"] < 3 else "failed"
                    connection.execute("UPDATE graph_updates SET state=?,error_code=?,next_attempt_at=? WHERE id=?", (state, code, due, item["id"]))
                    connection.execute("UPDATE graph_projection_state SET state='unavailable',error_code=?", (code,))
                await self.db.call(failed, write=True)
                LOGGER.warning("graph.update_failed operation=%s code=%s", item["id"], code)
            finally:
                self.active = None
            return True

    async def lookup(self, query: str, *, scopes=(), as_of=None, for_context=False) -> dict:
        """图繁忙或不可用时只声明覆盖缺口；调用方另装入有界的未投影增量。"""
        if for_context and type(query) is str:
            # 原任务仍完整装入上下文；只有用于选候选的查询前缀受图协议的 4096 字节限制。
            query = query.encode("utf-8")[:4096].decode("utf-8", errors="ignore")
        request = query_input({"query": query, "scopes": list(scopes), "as_of": as_of, "limit": 64})
        state = await self.db.call(lambda c: dict(c.execute("SELECT * FROM graph_projection_state").fetchone()))
        key = encode([request, state["revision"]])
        raw = self.cache.get(key)
        coverage = "complete"
        if raw is None and self.active is None:
            try:
                key_id = "search_" + hashlib.sha256(key.encode()).hexdigest()[:48]
                raw = await self.gateway.request(key_id, "search", request)
                if len(self.cache) >= 64:
                    self.cache.clear()
                self.cache[key] = raw
            except (HarnessError, OSError, ValueError) as exc:
                coverage = "unavailable"
                LOGGER.warning("graph.lookup_failed code=%s", getattr(exc, "code", "graph_transport"))
        if raw is None:
            return {"revision": state["revision"], "coverage": coverage if coverage != "complete" else "pending", "hits": []}
        if (type(raw.get("revision")) is not int or type(raw.get("hits")) is not list or len(raw["hits"]) > 64):
            raise HarnessError("graph_protocol", "图召回结果超过约定范围")
        def verify(connection):
            """最终正文始终来自业务库；图生成事实与路径不升级为已确认的用户陈述。"""
            hits = []
            for hit in raw["hits"]:
                if type(hit) is not dict or type(hit.get("version")) is not int:
                    raise HarnessError("graph_protocol", "图命中格式无效")
                key = identifier(hit.get("memory_id"))
                row = connection.execute("""SELECT v.memory_id AS id,v.*,e.body_hash,e.state AS source_state,m.version AS current_version
                    FROM memory_versions v JOIN memories m ON m.id=v.memory_id JOIN events e ON e.id=v.source_event_id
                    WHERE v.memory_id=? AND v.version=?""", (key, hit["version"])).fetchone()
                if (row is None or row["source_state"] == "excluded" or row["status"] == "withdrawn"
                        or row["source_event_id"] != hit.get("source_id") or row["body_hash"] != hit.get("source_hash")
                        or row["subject"] != "user" or scopes and row["scope"] not in scopes):
                    continue
                when = request["as_of"] or timestamp(self.clock())
                if (row["created_at"] > when or row["valid_until"] is not None and row["valid_until"] <= when
                        or as_of is None and row["version"] != row["current_version"]):
                    continue
                if as_of is not None:
                    latest = connection.execute("""SELECT max(version) FROM memory_versions WHERE memory_id=?
                        AND created_at<=? AND status IN ('active','superseded')""", (key, when)).fetchone()[0]
                    if latest != row["version"]:
                        continue
                path = hit.get("path")
                if type(path) is not list or not 1 <= len(path) <= 16:
                    raise HarnessError("graph_protocol", "图路径格式无效")
                for element in path:
                    identifier(element, "图路径标识")
                value = {key: row[key] for key in ("id", "version", "kind", "subject", "scope", "content", "confirmation", "source_event_id", "valid_until", "created_at")}
                value["graph_path"] = path
                value["graph_source_hash"] = hit["source_hash"]
                hits.append(value)
            pending = connection.execute("SELECT count(*) FROM graph_updates WHERE state NOT IN ('done','cancelled')").fetchone()[0]
            return {"revision": raw["revision"], "coverage": "pending" if pending else coverage, "hits": hits, "pending": pending}
        return await self.db.call(verify)

    async def status(self):
        """只返回配置状态、修订与更新数量，不返回记忆正文或连接凭据。"""
        def read(connection):
            """停用连接后仍保留历史活动及未完成清理的可见状态。"""
            value = dict(connection.execute("SELECT revision,state,error_code FROM graph_projection_state").fetchone())
            value.update(configured=self.enabled, pending=connection.execute("SELECT count(*) FROM graph_updates WHERE state NOT IN ('done','cancelled')").fetchone()[0])
            value["has_activity"] = value["revision"] > 0 or connection.execute("SELECT 1 FROM graph_updates WHERE attempts>0 LIMIT 1").fetchone() is not None
            value["views_pending"] = connection.execute("SELECT count(*) FROM memory_view_updates WHERE state!='done'").fetchone()[0]
            value["view_errors"] = [dict(row) for row in connection.execute("SELECT kind,object_id,error_code FROM memory_view_updates WHERE state='failed' LIMIT 16")]
            value["update_errors"] = [dict(row) for row in connection.execute("""SELECT id,state,attempts,error_code,next_attempt_at
                FROM graph_updates WHERE state IN ('failed','retry_due') ORDER BY sequence LIMIT 32""")]
            return value
        return await self.db.call(read)

    async def retry(self, operation_id: str):
        """用户按原操作身份重试失败项；历史尝试数、未知图效果和模型账本均保留。"""
        identifier(operation_id, "图更新标识")
        if not self.enabled:
            raise HarnessError("graph_not_configured", "请先配置独立图记忆进程")
        def update(connection):
            """已完成、已撤回或在途项不能借重试再次执行。"""
            changed = connection.execute("""UPDATE graph_updates SET state='pending',next_attempt_at=NULL,error_code=NULL
                WHERE id=? AND state IN ('failed','retry_due')""", (operation_id,)).rowcount
            if not changed:
                raise HarnessError("graph_retry_not_available", "该图更新不存在或不处于可重试状态")
        await self.db.call(update, write=True)
        self.wake.set()

    async def close(self):
        """宿主退出时停止所属图进程，保留所有持久进度。"""
        if self.gateway is not None:
            await self.gateway.close()
