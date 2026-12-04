"""图投影的来源副本与操作回执；模型事实仍由应用提交，重启遇到在途写入先隔离再重建。"""

import hashlib
import json
from uuid import uuid4

from p_ai.common.validation import HarnessError
from personal_assistant.contracts import encode
from assistant_graph.rebuilds import RebuildStore


class ProjectionStore:
    """复用图进程账本连接保存短事务，不跨网络保持 SQLite 写锁。"""

    def __init__(self, connection, namespace: str, profile: dict):
        """绑定模型、向量和图地址摘要，禁止把另一套索引配置偷偷套在旧目录上。"""
        self.con, self.namespace = connection, namespace
        connection.executescript("""CREATE TABLE IF NOT EXISTS projection (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),profile_hash TEXT NOT NULL,
            group_id TEXT NOT NULL,revision INTEGER NOT NULL,state TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS sources (
            memory_id TEXT NOT NULL,version INTEGER NOT NULL,source_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,payload_hash TEXT NOT NULL,episode_id TEXT,
            recorded_at TEXT NOT NULL,superseded_at TEXT,PRIMARY KEY(memory_id,version));
            CREATE INDEX IF NOT EXISTS sources_episode ON sources(episode_id);
            CREATE INDEX IF NOT EXISTS sources_source ON sources(source_id);
            CREATE TABLE IF NOT EXISTS operations (
            id TEXT PRIMARY KEY,kind TEXT NOT NULL,payload_hash TEXT NOT NULL,state TEXT NOT NULL,result_json TEXT);
            CREATE TABLE IF NOT EXISTS retired_groups (group_id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS excluded_sources (source_id TEXT PRIMARY KEY);""")
        digest = hashlib.sha256(encode(profile).encode()).hexdigest()
        current = connection.execute("SELECT * FROM projection").fetchone()
        if current is None:
            connection.execute("INSERT INTO projection VALUES (1,?,?,0,'ready')", (digest, self.new_group()))
        elif current["profile_hash"] != digest:
            raise HarnessError("graph_profile_changed", "图模型或向量配置已变化，请使用新目录重建索引")
        self.rebuilds = RebuildStore(self)
        if connection.execute("SELECT 1 FROM operations WHERE state='started'").fetchone():
            connection.execute("UPDATE projection SET state='quarantined'")
            connection.execute("UPDATE operations SET state='unknown' WHERE state='started'")

    def new_group(self):
        """每一重建代使用独立命名空间，未完成代不进入查询。"""
        return self.namespace + "_" + uuid4().hex

    def state(self) -> dict:
        """返回已发布修订与健康状态，调用方不能修改持久记录。"""
        return dict(self.con.execute("SELECT group_id,revision,state FROM projection").fetchone())

    def scope_group(self, scope: str, generation=None) -> str:
        """同名不同项目使用独立图范围；范围只参与哈希，不拼接原始文本进查询标识。"""
        return (generation or self.rebuilds.generation(scope)) + "_" + self.rebuilds.key(scope)[:24]

    def query_groups(self, query: dict, now: str) -> list[str]:
        """候选检索前选择可读范围；同范围内每个返回来源仍须按准确版本复核。"""
        when = query["as_of"] or now
        scopes = [row[0] for row in self.con.execute("""SELECT DISTINCT json_extract(payload_json,'$.scope')
            FROM sources WHERE recorded_at<=? AND (superseded_at IS NULL OR superseded_at>?)
            AND (json_extract(payload_json,'$.valid_until') IS NULL OR json_extract(payload_json,'$.valid_until')>?)
            AND json_extract(payload_json,'$.subject')='user'
            AND (?='[]' OR json_extract(payload_json,'$.scope') IN (SELECT value FROM json_each(?))) LIMIT 65""",
            (when, when, when, encode(query["scopes"]), encode(query["scopes"]))) ]
        if len(scopes) > 64:
            raise HarnessError("graph_scope_limit", "可查询的图范围超过 64 个，请明确查询范围")
        return [self.scope_group(scope) for scope in scopes]

    def begin(self, operation_id, kind, payload) -> dict | None:
        """同一操作身份只接受同一载荷，完成回执可重复读取；未知操作必须先重建。"""
        digest = hashlib.sha256(encode(payload).encode()).hexdigest()
        previous = self.con.execute("SELECT * FROM operations WHERE id=?", (operation_id,)).fetchone()
        if previous:
            if previous["kind"] != kind or previous["payload_hash"] != digest:
                raise HarnessError("graph_operation_conflict", "图操作身份对应了不同请求")
            if previous["state"] == "completed":
                return json.loads(previous["result_json"])
            if previous["state"] == "revoked":
                raise HarnessError("graph_operation_revoked", "图操作的来源已撤回，旧回执不能再次使用")
            if previous["state"] == "rejected":
                raise HarnessError("graph_operation_rejected", "此前的图请求已被拒绝，不能作为未知写入重试")
            if kind not in ("rebuild", "forget"):
                raise HarnessError("graph_rebuild_required", "图操作效果未知，须先按来源重建")
            if (kind == "forget" and self.state()["state"] != "ready"
                    and not self.con.execute("SELECT 1 FROM rebuild_scopes").fetchone()):
                # 没有范围检查点的旧未知遗忘不能证明清理范围；显式 rebuild 先完整对账，随后重送。
                raise HarnessError("graph_rebuild_required", "未知遗忘缺少范围检查点，须先显式重建")
        if self.state()["state"] != "ready" and kind not in ("rebuild", "forget"):
            raise HarnessError("graph_rebuild_required", "图投影正在隔离，不能读取或追加")
        self.con.execute("BEGIN IMMEDIATE")
        try:
            self.con.execute("INSERT INTO operations VALUES (?,?,?,'started',NULL) ON CONFLICT(id) DO UPDATE SET state='started'",
                             (operation_id, kind, digest))
            if kind == "forget":
                # 来源排除与持久意图同事务提交，进程在建新图前退出也不会让忘记的来源再次进入重建。
                scopes = self.rebuilds.source_scopes(payload)
                self.forget(payload)
                self.rebuilds.plan(scopes)
                self.con.execute("UPDATE projection SET state='quarantined'")
            self.con.execute("COMMIT")
        except BaseException:
            self.con.execute("ROLLBACK")
            raise
        return None

    def finish(self, operation_id, receipt: dict, *, recovered=()):
        """投影修订和回执同一事务发布，掉回执后不再调用模型。"""
        self.con.execute("BEGIN IMMEDIATE")
        try:
            self.con.execute("UPDATE projection SET state='ready',revision=?", (receipt["revision"],))
            self.con.execute("UPDATE operations SET state='completed',result_json=? WHERE id=?", (encode(receipt), operation_id))
            for key, value in recovered:
                self.con.execute("UPDATE operations SET state='completed',result_json=? WHERE id=? AND state IN ('unknown','completed')",
                                 (encode(value), key))
            if self.con.execute("SELECT kind FROM operations WHERE id=?", (operation_id,)).fetchone()[0] in ("rebuild", "forget"):
                self.rebuilds.clear()
            self.con.execute("COMMIT")
        except BaseException:
            self.con.execute("ROLLBACK")
            raise

    def quarantine(self, operation_id):
        """在途或部分写入不可证明时关闭投影视图，保留范围检查点及原来源供续建。"""
        self.con.execute("UPDATE projection SET state='quarantined'")
        self.con.execute("UPDATE operations SET state='unknown' WHERE id=?", (operation_id,))

    def record(self, value: dict) -> bool:
        """副本按明确版本保留；相同事实重复传入不增加 episode 或独立证据。"""
        if self.con.execute("SELECT 1 FROM excluded_sources WHERE source_id=?", (value["source_id"],)).fetchone():
            raise HarnessError("graph_source_excluded", "图来源已经遗忘，不能重新索引")
        digest = hashlib.sha256(encode(value).encode()).hexdigest()
        current = self.con.execute("SELECT * FROM sources WHERE memory_id=? ORDER BY version DESC LIMIT 1", (value["id"],)).fetchone()
        if current is not None and value["version"] <= current["version"]:
            exact = self.con.execute("SELECT payload_hash FROM sources WHERE memory_id=? AND version=?", (value["id"], value["version"])).fetchone()
            if exact and exact[0] == digest:
                return False
            raise HarnessError("graph_memory_conflict", "图记忆版本过时或同一版本正文不一致")
        self.con.execute("BEGIN IMMEDIATE")
        try:
            self.con.execute("UPDATE sources SET superseded_at=? WHERE memory_id=? AND superseded_at IS NULL",
                             (value["recorded_at"], value["id"]))
            self.con.execute("INSERT INTO sources VALUES (?,?,?,?,?,NULL,?,NULL)", (value["id"], value["version"],
                             value["source_id"], encode(value), digest, value["recorded_at"]))
            self.con.execute("COMMIT")
        except BaseException:
            self.con.execute("ROLLBACK")
            raise
        return True

    def recovered_indices(self, revision, usage):
        """新图代确认未知操作，并更新保留来源的旧回执映射；重放不再使用已清理的 episode。"""
        result = []
        for item in self.con.execute("""SELECT o.id AS operation_id,s.* FROM operations o JOIN sources s
                ON o.payload_hash=s.payload_hash WHERE o.kind='index' AND o.state IN ('unknown','completed')"""):
            result.append((item["operation_id"], {"revision": revision, "memory_id": item["memory_id"],
                "version": item["version"], "source_id": item["source_id"], "episode_id": item["episode_id"],
                "changed": True, "reconciled": True, "usage": usage}))
        return result

    def sources(self) -> list[dict]:
        """按原记录时间有界读取可重建来源，不把图摘要作为新用户陈述。"""
        count = self.con.execute("SELECT count(*) FROM sources").fetchone()[0]
        if count > 10000:
            raise HarnessError("graph_rebuild_limit", "图重建来源超过 10000 项，须分区处理")
        return [json.loads(row[0]) for row in self.con.execute("SELECT payload_json FROM sources ORDER BY recorded_at,memory_id,version")]

    def binding(self, memory_id, version, episode_id):
        """保存已实际写入图的来源映射。"""
        self.con.execute("UPDATE sources SET episode_id=? WHERE memory_id=? AND version=?", (episode_id, memory_id, version))

    def forget(self, source_ids):
        """先撤回副本及包含正文的旧回执；模型用量记录不随遗忘清零。"""
        self.con.executemany("INSERT OR IGNORE INTO excluded_sources VALUES (?)", [(item,) for item in source_ids])
        self.con.executemany("""UPDATE operations SET state='revoked',result_json=NULL WHERE kind='index'
            AND payload_hash IN (SELECT payload_hash FROM sources WHERE source_id=?)""", [(item,) for item in source_ids])
        self.con.executemany("DELETE FROM sources WHERE source_id=?", [(item,) for item in source_ids])
