"""按提交版本发布可读 Markdown；人工修改经版本校验导入，发布冲突保留原文件。"""

import asyncio
import hashlib
import os

from p_ai.app.storage import directory, open_file
from p_ai.common.validation import HarnessError, json_object
from personal_assistant.contracts import encode, identifier, new_id


def file_hash(raw: bytes) -> str:
    """文件摘要仅用于并发比较，不代替数据库记忆版本。"""
    return hashlib.sha256(raw).hexdigest()


def read_note(root, memory_id: str) -> tuple[bytes, dict, str]:
    """有界读取标准笔记格式，拒绝链接、重复元数据或被手动替换的记录身份。"""
    with directory(root / "notes", private=True) as parent, open_file(parent, memory_id + ".md", os.O_RDONLY) as fd:
        raw = os.read(fd, 32769)
    if len(raw) > 32768:
        raise HarnessError("note_too_large", "笔记文件超过允许大小")
    try:
        text = raw.decode("utf-8")
        if not text.startswith("---\n"):
            raise ValueError
        header, content = text[4:].split("\n---\n", 1)
        metadata = json_object(header, 4096)
        if (set(metadata) != {"id", "version", "kind", "subject", "scope", "confirmation", "status"}
                or metadata["id"] != memory_id or type(metadata["version"]) is not int
                or metadata["version"] < 1):
            raise ValueError
        return raw, metadata, content.strip("\n")
    except (ValueError, UnicodeError):
        raise HarnessError("invalid_note", "笔记元数据或 UTF-8 格式无效") from None


class Markdown:
    """笔记只是数据库的可编辑视图，模型不能指定发布路径或直接覆盖文件。"""

    def __init__(self, root, database, memory):
        """文件名始终由稳定记忆 ID 派生。"""
        self.root, self.db, self.memory = root, database, memory

    def publish(self, connection, entry: dict):
        """在短提交区间核对版本并原子替换文件；崩溃后同版本可幂等补发布。"""
        memory_id = identifier(entry["object_id"])
        current = connection.execute("""SELECT v.* FROM memories m JOIN memory_versions v
            ON v.memory_id=m.id AND v.version=m.version WHERE m.id=?""", (memory_id,)).fetchone()
        if current is None or current["version"] != entry["version"]:
            connection.execute("UPDATE outbox SET state='done' WHERE id=?", (entry["id"],))
            return
        metadata = {"id": memory_id, **{name: current[name] for name in
                    ("version", "kind", "subject", "scope", "confirmation", "status")}}
        content = current["content"] if current["status"] != "withdrawn" else "此记忆及其来源已遗忘。"
        raw = ("---\n" + encode(metadata) + "\n---\n\n" + content + "\n").encode()
        desired = file_hash(raw)
        published = connection.execute("SELECT content_hash FROM note_publications WHERE memory_id=?",
                                       (memory_id,)).fetchone()
        expected = json_object(entry["payload_json"]).get("expected_hash")
        temporary = "." + new_id("note")
        with directory(self.root / "notes", private=True) as parent:
            existing = None
            try:
                with open_file(parent, memory_id + ".md", os.O_RDONLY) as fd:
                    existing = os.read(fd, 32769)
            except FileNotFoundError:
                pass  # 首次发布或用户移除视图；数据库当前版本仍可重新生成。
            actual = file_hash(existing) if existing is not None else None
            if (current["status"] != "withdrawn" and actual is not None and actual != desired and actual != expected
                    and (published is None or actual != published["content_hash"])):
                raise HarnessError("note_conflict", "笔记包含未导入的人工修改，已保留原文件")
            if actual != desired:
                try:
                    with open_file(parent, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL) as fd:
                        view = memoryview(raw)
                        while view:
                            written = os.write(fd, view)
                            if written <= 0:
                                raise OSError("short write")
                            view = view[written:]
                        os.fsync(fd)
                    os.replace(temporary, memory_id + ".md", src_dir_fd=parent, dst_dir_fd=parent)
                    os.fsync(parent)
                finally:
                    try:
                        os.unlink(temporary, dir_fd=parent)
                    except FileNotFoundError:
                        pass  # 原子替换已经消费临时名称。
        connection.execute("""INSERT INTO note_publications VALUES (?,?,?)
            ON CONFLICT(memory_id) DO UPDATE SET version=excluded.version,content_hash=excluded.content_hash""",
            (memory_id, current["version"], desired))
        connection.execute("UPDATE outbox SET state='done',attempts=attempts+1,error_code=NULL WHERE id=?", (entry["id"],))

    async def import_edit(self, memory_id: str, *, event_key=None):
        """只导入正文；元数据不能借人工文件修改主体、范围或确认等级。"""
        identifier(memory_id)
        raw, metadata, content = await asyncio.to_thread(read_note, self.root, memory_id)

        def read(connection):
            """元数据比较后仍由 edit 的 CAS 防止检查期间发生并发修订。"""
            item = connection.execute("SELECT * FROM memory_versions WHERE memory_id=? AND version=?",
                                      (memory_id, metadata["version"])).fetchone()
            if item is None or any(metadata[name] != item[name] for name in
                                   ("kind", "subject", "scope", "confirmation", "status")):
                raise HarnessError("invalid_note", "笔记只允许编辑正文，请保留原元数据")
        await self.db.call(read)
        return await self.memory.edit(memory_id, metadata["version"], content, expected_note_hash=file_hash(raw), event_key=event_key)
