"""受管只读 Markdown 视图：实体、来源、工作参考和会话回顾；发布不写回用户记忆或权限。"""

import hashlib
import html
import json
import logging
import os
from uuid import uuid4

from p_ai.app.storage import directory, open_file
from p_ai.common.validation import HarnessError, bounded_text
from personal_assistant.memory.graph_contracts import identifier

LOGGER = logging.getLogger(__name__)
FOLDERS = {"entity": "entities", "source": "episodes", "reference": "references", "session": "sessions"}


def queue_view(connection, kind, object_id, version):
    """只保存受管身份，正文在发布时根据当前来源重建，不额外保存一份敏感副本。"""
    connection.execute("""INSERT INTO memory_view_updates(kind,object_id,version) VALUES (?,?,?)
        ON CONFLICT(kind,object_id,version) DO UPDATE SET state='pending',error_code=NULL""", (kind, object_id, version))


def literal(value):
    """保留可读文本，但不让模型提供的 HTML 或 Markdown 链接变成视图控制。"""
    text = html.escape(str(value), quote=False)
    for char in ("\\", "`", "[", "]", "*", "_"):
        text = text.replace(char, "\\" + char)
    return text


def publish_text(root, folder, key, text, expected):
    """沿用笔记的私有文件与原子替换规则；人工修改冲突保留文件并交由状态记录报告。"""
    identifier(key)
    if folder not in FOLDERS.values():
        raise HarnessError("memory_view_path", "记忆视图目录不在固定范围内")
    raw = text.encode("utf-8")
    if len(raw) > 131072:
        raise HarnessError("memory_view_limit", "记忆视图超过 128 KiB 上限")
    desired = hashlib.sha256(raw).hexdigest()
    temporary = ".view-" + uuid4().hex
    with directory(root / "notes" / folder, create=True, private=True) as parent:
        existing = None
        try:
            with open_file(parent, key + ".md", os.O_RDONLY) as fd:
                existing = os.read(fd, 131073)
        except FileNotFoundError:
            LOGGER.debug("memory.view_initial_publish")
        actual = hashlib.sha256(existing).hexdigest() if existing is not None else None
        if actual not in (None, desired, expected):
            raise HarnessError("memory_view_conflict", "只读记忆视图包含人工改动，已保留原文件")
        if actual == desired:
            return desired
        try:
            with open_file(parent, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL) as fd:
                rest = memoryview(raw)
                while rest:
                    written = os.write(fd, rest)
                    if written <= 0:
                        raise OSError("short write")
                    rest = rest[written:]
                os.fsync(fd)
            os.replace(temporary, key + ".md", src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            if os.path.lexists(root / "notes" / folder / temporary):
                os.unlink(temporary, dir_fd=parent)
    return desired


class MemoryViews:
    """来源与当前版本在短事务中复核；图查询始终在事务之外。"""

    def __init__(self, root, database, graph):
        """发布位置固定在应用的 notes 子目录。"""
        self.root, self.db, self.graph = root, database, graph

    async def step(self):
        """一次处理一个有界视图任务，失败可见且不形成无限重试。"""
        # 与图代发布共用锁，避免后台循环与显式 drain 同时发布旧图的实体映射。
        async with self.graph.lock:
            return await self._step()

    async def _step(self):
        """图锁只限制投影 I/O，不阻塞用户的更正与遗忘事务。"""
        entry = await self.db.call(lambda c: c.execute("""SELECT * FROM memory_view_updates WHERE state='pending'
            AND (? OR kind!='memory') ORDER BY rowid LIMIT 1""", (int(self.graph.enabled),)).fetchone())
        if entry is None:
            return False
        entry = dict(entry)
        data = None
        try:
            if entry["kind"] == "memory":
                allowed = await self.db.call(lambda c: c.execute("""SELECT 1 FROM memory_versions v
                    JOIN events e ON e.id=v.source_event_id WHERE v.memory_id=? AND v.version=?
                    AND v.status!='withdrawn' AND e.state!='excluded'""", (entry["object_id"], entry["version"])).fetchone())
                if allowed is None:
                    await self.db.call(lambda c: c.execute("UPDATE memory_view_updates SET state='done' WHERE kind=? AND object_id=? AND version=?",
                        (entry["kind"], entry["object_id"], entry["version"])), write=True)
                    return True
                data = await self.graph.gateway.request("view_" + entry["object_id"] + "_" + str(entry["version"]), "source_view",
                    {"memory_id": entry["object_id"], "version": entry["version"]})
            await self.db.call(lambda c: self._publish(c, entry, data), write=True)
        except (HarnessError, OSError, ValueError) as exc:
            code = getattr(exc, "code", "memory_view_io")
            await self.db.call(lambda c: c.execute("""UPDATE memory_view_updates SET state='failed',error_code=?
                WHERE kind=? AND object_id=? AND version=?""", (code, entry["kind"], entry["object_id"], entry["version"])), write=True)
            LOGGER.warning("memory.view_failed code=%s", code)
        return True

    def _publish(self, connection, entry, data):
        """当前来源决定最终内容，文件摘要与完成记录提交在同一短事务中。"""
        kind, key, version = entry["kind"], identifier(entry["object_id"]), entry["version"]
        if kind == "memory":
            source = connection.execute("""SELECT v.source_event_id,e.state FROM memory_versions v
                JOIN events e ON e.id=v.source_event_id WHERE v.memory_id=? AND v.version=?""", (key, version)).fetchone()
            if source is not None and source["state"] != "excluded":
                if (type(data) is not dict or data.get("memory_id") != key or data.get("version") != version
                        or type(data.get("revision")) is not int or type(data.get("entities")) is not list or len(data["entities"]) > 256):
                    raise HarnessError("graph_protocol", "图来源视图格式无效")
                projection = connection.execute("SELECT revision,state FROM graph_projection_state").fetchone()
                if projection["state"] != "ready" or data["revision"] != projection["revision"]:
                    raise HarnessError("graph_view_stale", "图来源视图已过时，等待当前投影重新发布")
                episode = identifier(data.get("episode_id"), "图来源映射")
                connection.execute("UPDATE graph_bindings SET episode_id=?,graph_revision=? WHERE memory_id=? AND version=?",
                                   (episode, data["revision"], key, version))
                for entity in data["entities"]:
                    if type(entity) is not dict or set(entity) != {"id", "name"}:
                        raise HarnessError("graph_protocol", "图实体视图格式无效")
                    entity_id = identifier(entity.get("id"))
                    name = bounded_text(entity.get("name"), "图实体名称", 4096)
                    connection.execute("INSERT OR REPLACE INTO graph_entity_sources VALUES (?,?,?,?,?)", (entity_id, name, key, version, source[0]))
                    queue_view(connection, "entity", entity_id, data["revision"])
                queue_view(connection, "source", source[0], data["revision"])
        else:
            text = self._render(connection, kind, key)
            previous = connection.execute("SELECT content_hash FROM memory_view_publications WHERE kind=? AND object_id=?", (kind, key)).fetchone()
            checksum = publish_text(self.root, FOLDERS[kind], key, text, previous[0] if previous else None)
            connection.execute("INSERT OR REPLACE INTO memory_view_publications VALUES (?,?,?,?)", (kind, key, version, checksum))
        connection.execute("UPDATE memory_view_updates SET state='done',error_code=NULL WHERE kind=? AND object_id=? AND version=?", (kind, key, version))

    def _render(self, connection, kind, key):
        """页面仅投影可追溯资料，生成文字不作为新的用户陈述参与学习。"""
        prefix = "只读生成视图；修改记忆卡片后请通过 import-note 提交。\n\n"
        if kind == "entity":
            values = connection.execute("""SELECT g.name,v.*,m.version AS current_version FROM graph_entity_sources g
                JOIN memory_versions v ON v.memory_id=g.memory_id AND v.version=g.version JOIN memories m ON m.id=v.memory_id
                JOIN events e ON e.id=g.source_id WHERE g.entity_id=? AND e.state!='excluded'
                AND v.status!='withdrawn' ORDER BY v.created_at DESC LIMIT 64""", (key,)).fetchall()
            if not values:
                return "# 实体视图已撤回\n\n此实体当前没有允许展示的来源。\n"
            text = "# " + literal(values[0]["name"]) + "\n\n" + prefix + "实体关联由图抽取提供，身份合并不代表用户确认。\n\n"
            for item in values:
                state = "当前" if item["version"] == item["current_version"] and item["status"] == "active" else "历史"
                text += f"- {state}，{literal(item['confirmation'])}：{literal(item['content'])}\n"
                text += f"  获知：{literal(item['created_at'])} · 到期：{literal(item['valid_until'] or '未指定')}\n"
                text += f"  [记忆卡片](../{item['memory_id']}.md) · [来源](../episodes/{item['source_event_id']}.md) · 版本 {item['version']}\n"
            return text
        if kind == "source":
            event = connection.execute("SELECT state,received_at FROM events WHERE id=?", (key,)).fetchone()
            if event is None or event["state"] == "excluded":
                return "# 来源已遗忘\n\n原文及其派生内容不再展示。\n"
            text = "# 记忆来源\n\n" + prefix + "记录时间：" + literal(event["received_at"]) + "\n\n"
            for item in connection.execute("SELECT * FROM memory_versions WHERE source_event_id=? AND status!='withdrawn' LIMIT 64", (key,)):
                text += f"## {literal(item['scope'])} · 版本 {item['version']}\n\n{literal(item['quote'])}\n\n"
                text += f"状态：{literal(item['status'])} / {literal(item['confirmation'])} · [当前卡片](../{item['memory_id']}.md)\n\n"
            return text
        job = connection.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
        if job is None or job["state"] == "withdrawn":
            return "# 工作视图已撤回\n\n依赖来源已撤回，不再展示旧参考或结果。\n"
        if kind == "session":
            return ("# 工作回顾\n\n" + prefix + "任务：" + literal(job["title"]) + "\n\n状态：" + literal(job["state"])
                    + "\n\n" + literal(job["result"] or "尚无最终结果。") + f"\n\n[本次参考](../references/{key}.md)\n")
        row = connection.execute("SELECT context_json FROM job_references WHERE job_id=? AND revision=?", (key, job["reference_revision"])).fetchone()
        if row is None:
            return "# 本次参考\n\n当前工作尚未装配参考资料。\n"
        packet = json.loads(row[0])
        text = f"# 本次参考\n\n{prefix}参考修订：{packet['revision']} · 图修订：{packet['graph_revision']}\n\n"
        for item in packet["items"][:32]:
            text += f"## {literal(item['id'])} · 版本 {item['version']}\n\n{literal(item['text'])}\n\n"
        if len(packet["items"]) > 32:
            text += "更多条目保存在该工作的完整参考快照中。\n"
        return text
