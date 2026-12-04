"""图范围的续建账本；与 ProjectionStore 共用连接，保存候选代、逐来源检查点和待清理身份。"""

import hashlib
import json

from p_ai.common.validation import HarnessError
from personal_assistant.contracts import encode


class RebuildStore:
    """范围完成后原子切换映射；在途写入不明时只废弃该范围的候选代。"""

    def __init__(self, store):
        """内部表沿用原来源和调用账本，不迁移应用库、不修改原预算或已发布来源。"""
        self.store, self.con = store, store.con
        self.con.executescript("""CREATE TABLE IF NOT EXISTS scope_generations (
            scope_key TEXT PRIMARY KEY,group_id TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS rebuild_scopes (
            scope TEXT PRIMARY KEY,group_id TEXT NOT NULL,fingerprint TEXT NOT NULL,state TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS rebuild_sources (
            scope TEXT NOT NULL,memory_id TEXT NOT NULL,version INTEGER NOT NULL,
            payload_hash TEXT NOT NULL,state TEXT NOT NULL,episode_id TEXT,
            PRIMARY KEY(scope,memory_id,version));
            CREATE TABLE IF NOT EXISTS retired_scope_groups (group_id TEXT PRIMARY KEY);""")
        # 写图与检查点不能跨数据库原子提交；缺少检查点的在途来源可能已经改变实体摘要。
        self.con.execute("""UPDATE rebuild_scopes SET state='unknown' WHERE scope IN
            (SELECT scope FROM rebuild_sources WHERE state='writing')""")

    @staticmethod
    def key(scope):
        """持久映射只保存范围摘要，全部遗忘后不额外保留原范围文本。"""
        return hashlib.sha256(scope.encode()).hexdigest()

    def generation(self, scope):
        """未单独切换的范围继续使用原代，保留旧来源、实体身份和操作回执。"""
        row = self.con.execute("SELECT group_id FROM scope_generations WHERE scope_key=?", (self.key(scope),)).fetchone()
        return row[0] if row else self.store.state()["group_id"]

    def source_scopes(self, source_ids):
        """删除副本前冻结受影响范围，避免遗忘完成后无法再确定应清理的图组。"""
        return [row[0] for row in self.con.execute("""SELECT DISTINCT json_extract(payload_json,'$.scope')
            FROM sources WHERE source_id IN (SELECT value FROM json_each(?))""", (encode(source_ids),))]

    def _versions(self, scope):
        """每个范围最多续建一万条版本，顺序与原获知时间一致，不读取图摘要作为来源。"""
        rows = self.con.execute("""SELECT memory_id,version,payload_hash FROM sources
            WHERE json_extract(payload_json,'$.scope')=? ORDER BY recorded_at,memory_id,version LIMIT 10001""", (scope,)).fetchall()
        if len(rows) > 10000:
            raise HarnessError("graph_rebuild_limit", "单个图范围的来源超过 10000 项")
        return [(row[0], row[1], row[2]) for row in rows]

    def plan(self, scopes):
        """在调用方事务内建立或更新范围计划；相同来源保留检查点，新增遗忘使旧候选失效。"""
        for scope in sorted(set(scopes)):
            versions = self._versions(scope)
            fingerprint = hashlib.sha256(encode(versions).encode()).hexdigest()
            current = self.con.execute("SELECT * FROM rebuild_scopes WHERE scope=?", (scope,)).fetchone()
            if current and current["fingerprint"] == fingerprint and current["state"] != "unknown":
                continue
            if current:
                self.con.execute("INSERT OR IGNORE INTO retired_scope_groups VALUES (?)",
                    (self.store.scope_group(scope, current["group_id"]),))
            group = self.store.new_group()
            self.con.execute("INSERT OR IGNORE INTO retired_scope_groups VALUES (?)", (self.store.scope_group(scope, group),))
            self.con.execute("""INSERT INTO rebuild_scopes VALUES (?,?,?,'building') ON CONFLICT(scope)
                DO UPDATE SET group_id=excluded.group_id,fingerprint=excluded.fingerprint,state='building'""",
                (scope, group, fingerprint))
            self.con.execute("DELETE FROM rebuild_sources WHERE scope=?", (scope,))
            self.con.executemany("INSERT INTO rebuild_sources VALUES (?,?,?,?,'pending',NULL)",
                                 [(scope, memory_id, version, digest) for memory_id, version, digest in versions])

    def prepare(self, *, explicit):
        """恢复已有范围计划及未知索引；无范围依据的显式重建处理全部保留来源和原代。"""
        self.con.execute("BEGIN IMMEDIATE")
        try:
            scopes = [row[0] for row in self.con.execute("SELECT scope FROM rebuild_scopes")]
            scopes.extend(row[0] for row in self.con.execute("""SELECT DISTINCT json_extract(s.payload_json,'$.scope')
                FROM operations o JOIN sources s ON o.payload_hash=s.payload_hash
                WHERE o.kind='index' AND o.state='unknown'"""))
            if explicit and not scopes:
                scopes = [row[0] for row in self.con.execute("SELECT DISTINCT json_extract(payload_json,'$.scope') FROM sources")]
                # 旧的未知维护操作可能已经删去来源副本；显式全重建也清理无法再按来源定位的原代。
                self.con.execute("INSERT OR IGNORE INTO retired_groups VALUES (?)", (self.store.state()["group_id"],))
            self.plan(scopes)
            self.con.execute("COMMIT")
        except BaseException:
            self.con.execute("ROLLBACK")
            raise

    def tasks(self):
        """完成的范围保持原候选代，不因另一范围失败而重复抽取。"""
        return [dict(row) for row in self.con.execute("SELECT * FROM rebuild_scopes WHERE state!='completed' ORDER BY scope")]

    def next_source(self, scope):
        """从原来源读取下一个未完成版本，已完成的来源直接复用候选图中的效果。"""
        row = self.con.execute("""SELECT s.payload_json FROM rebuild_sources r JOIN sources s
            ON s.memory_id=r.memory_id AND s.version=r.version AND s.payload_hash=r.payload_hash
            WHERE r.scope=? AND r.state='pending' ORDER BY s.recorded_at,s.memory_id,s.version LIMIT 1""", (scope,)).fetchone()
        return json.loads(row[0]) if row else None

    def writing(self, scope, value):
        """真实图调用前登记不明窗口；硬退出时不能把部分图写入当成可续用的完整来源。"""
        changed = self.con.execute("""UPDATE rebuild_sources SET state='writing'
            WHERE scope=? AND memory_id=? AND version=? AND state='pending'""",
            (scope, value["id"], value["version"])).rowcount
        if changed != 1:
            raise HarnessError("graph_rebuild_checkpoint", "图续建来源不处于待执行状态")

    def completed_source(self, scope, value, episode):
        """图成功返回后持久保存 episode；暂不替换已发布来源映射。"""
        changed = self.con.execute("""UPDATE rebuild_sources SET state='done',episode_id=?
            WHERE scope=? AND memory_id=? AND version=? AND state='writing'""",
            (episode, scope, value["id"], value["version"])).rowcount
        if changed != 1:
            raise HarnessError("graph_rebuild_checkpoint", "图续建来源缺少在途登记")

    def publish(self, task):
        """范围映射、全部版本绑定和完成检查点同事务提交；旧组进入准确身份的清理队列。"""
        scope, group = task["scope"], task["group_id"]
        self.con.execute("BEGIN IMMEDIATE")
        try:
            current = self.con.execute("SELECT * FROM rebuild_scopes WHERE scope=?", (scope,)).fetchone()
            if current is None or current["group_id"] != group or current["state"] != "building":
                raise HarnessError("graph_rebuild_checkpoint", "图续建范围已失效")
            rows = self.con.execute("SELECT * FROM rebuild_sources WHERE scope=?", (scope,)).fetchall()
            if any(row["state"] != "done" or not row["episode_id"] for row in rows):
                raise HarnessError("graph_rebuild_checkpoint", "图续建范围尚有未完成来源")
            old = self.store.scope_group(scope)
            for row in rows:
                changed = self.con.execute("""UPDATE sources SET episode_id=? WHERE memory_id=? AND version=?
                    AND payload_hash=?""", (row["episode_id"], row["memory_id"], row["version"], row["payload_hash"])).rowcount
                if changed != 1:
                    raise HarnessError("graph_rebuild_checkpoint", "图续建来源版本已变化")
            if rows:
                self.con.execute("""INSERT INTO scope_generations VALUES (?,?) ON CONFLICT(scope_key)
                    DO UPDATE SET group_id=excluded.group_id""", (self.key(scope), group))
            else:
                self.con.execute("DELETE FROM scope_generations WHERE scope_key=?", (self.key(scope),))
            self.con.execute("INSERT OR IGNORE INTO retired_scope_groups VALUES (?)", (old,))
            self.con.execute("DELETE FROM retired_scope_groups WHERE group_id=?", (self.store.scope_group(scope, group),))
            self.con.execute("UPDATE rebuild_scopes SET state='completed' WHERE scope=?", (scope,))
            self.con.execute("COMMIT")
        except BaseException:
            self.con.execute("ROLLBACK")
            raise

    def active_groups(self):
        """清理前同时保护已发布范围和正在续建的候选组，禁止按前缀误删仍需保留的数据。"""
        scopes = [row[0] for row in self.con.execute("SELECT DISTINCT json_extract(payload_json,'$.scope') FROM sources")]
        groups = {self.store.scope_group(scope) for scope in scopes}
        groups.update(self.store.scope_group(row["scope"], row["group_id"]) for row in self.con.execute(
            "SELECT scope,group_id FROM rebuild_scopes WHERE state!='completed'"))
        return groups

    def clear(self):
        """整体回执提交时清除续建的来源身份与范围文本；调用事实和排除记录继续保留。"""
        self.con.execute("DELETE FROM rebuild_sources")
        self.con.execute("DELETE FROM rebuild_scopes")
