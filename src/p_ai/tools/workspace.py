"""实现有界文件访问与版本校验；和命令后端共享真实工作区及权限策略。"""

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import errno
import json
import os
from pathlib import Path, PurePosixPath
import stat
from typing import Iterator
from uuid import uuid4

from p_ai.security.policy import AccessDenied, PermissionPolicy
from p_ai.tools.executor import ToolError


MAX_FILE_BYTES = 1_048_576
MAX_TREE_ENTRIES = 10_000
MAX_SEARCH_BYTES = 67_108_864
EXCLUDED_DIRECTORIES = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".cache", "dist", "build"})


def text_page(text: str, offset: int = 0, limit: int = 4000) -> dict[str, object]:
    """按字符分页，并限制 JSON 转义后的大小，长行和控制字符也能继续读取。"""
    # JSON Schema 将 1.0 这类数值视为整数，索引前统一为 Python int。
    offset, limit = int(offset), int(limit)
    if offset > len(text):
        raise ToolError("invalid_offset", "分页偏移超过文本长度，请重新读取")
    page = text[offset:offset + limit]
    while len(json.dumps(page, ensure_ascii=False).encode("utf-8")) > 7000:
        page = page[:max(1, len(page) // 2)]
    end = offset + len(page)
    return {"text": page, "offset": offset, "next_offset": end if end < len(text) else None,
            "total_characters": len(text)}


@dataclass(frozen=True)
class FileData:
    """内容和原始文件元数据构成读取版本，写入时再次核对。"""

    data: bytes
    mode: int

    @property
    def revision(self) -> str:
        """摘要基于原始字节，保留换行形式和 UTF-8 内容的差异。"""
        return hashlib.sha256(self.data).hexdigest()

    def text(self) -> str:
        """文件工具只处理无 NUL 的 UTF-8 文本，二进制文件不能误编辑。"""
        try:
            value = self.data.decode("utf-8")
        except UnicodeError as exc:
            raise ToolError("not_text_file", "文件不是 UTF-8 文本") from exc
        if "\x00" in value:
            raise ToolError("not_text_file", "文件包含二进制内容")
        return value


class Workspace:
    """Linux 文件服务；打开规范路径时用 dir_fd/O_NOFOLLOW 防止链接替换，拒绝特殊文件。"""

    def __init__(self, permissions: PermissionPolicy) -> None:
        """绑定同一份权限策略和根目录身份，避免路径被替换后访问其他目录。"""
        self.permissions = permissions
        self.root = permissions.root
        info = self.root.stat()
        self._identity = (info.st_dev, info.st_ino)

    def path(self, value: str, *, write: bool = False) -> PurePosixPath:
        """把统一路径拒绝转换为可恢复工具失败。"""
        try:
            return self.permissions.path(value, write=write)
        except AccessDenied as exc:
            raise ToolError(exc.code, str(exc)) from exc

    @contextmanager
    def _directory(self, path: PurePosixPath, *, create: bool = False) -> Iterator[int]:
        """固定每一级目录的描述符；链接替换不能改变已打开目录的访问目标。"""
        descriptors: list[int] = []
        try:
            anchor = Path("/") if path.is_absolute() else self.root
            fd = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            descriptors.append(fd)
            root_info = os.fstat(fd)
            if not path.is_absolute() and (root_info.st_dev, root_info.st_ino) != self._identity:
                raise ToolError("workspace_changed", "工作区根目录已被替换，请重新启动运行")
            for part in (path.parts[1:] if path.is_absolute() else path.parts):
                if create:
                    try:
                        os.mkdir(part, 0o755, dir_fd=fd)
                    except FileExistsError:
                        # 随后的 O_NOFOLLOW 打开仍会拒绝链接和非目录对象。
                        pass
                fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                descriptors.append(fd)
            yield fd
        except FileNotFoundError as exc:
            raise ToolError("directory_missing", "目录不存在，请重新查看工作区") from exc
        except OSError as exc:
            raise ToolError("unsafe_path", "目录不存在、不可访问或包含符号链接") from exc
        finally:
            for fd in reversed(descriptors):
                os.close(fd)

    def directory_exists(self, value: str) -> None:
        """命令 cwd 与目录工具共享实际路径检查，不只校验路径字符串。"""
        with self._directory(self.path(value)):
            return

    def _read_at(self, parent: int, name: str, limit: int) -> FileData:
        """先打开且不跟随链接，再检查普通文件、硬链接、大小和读取期间的变化。"""
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ToolError("not_regular_file", "只能访问工作区文件系统内的普通文件")
            try:
                self.permissions.check_inode(before)
            except AccessDenied as exc:
                raise ToolError(exc.code, str(exc)) from exc
            if before.st_size > limit:
                raise ToolError("file_too_large", "文件超过当前操作的大小上限")
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
        if len(data) > limit:
            raise ToolError("file_too_large", "文件超过当前操作的大小上限")
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size, after.st_mtime_ns, after.st_ctime_ns
        ):
            raise ToolError("file_changed", "读取期间文件已变化，请重新读取")
        return FileData(data, stat.S_IMODE(before.st_mode))

    def read(self, value: str, *, limit: int = MAX_FILE_BYTES) -> FileData:
        """从已授权路径读取有界文件；目录链和最终文件都不跟随链接。"""
        path = self.path(value)
        if not path.parts:
            raise ToolError("not_regular_file", "文件操作不能以工作区根目录为目标")
        with self._directory(path.parent) as parent:
            try:
                return self._read_at(parent, path.name, limit)
            except FileNotFoundError as exc:
                raise ToolError("file_missing", "指定文件不存在") from exc
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ToolError("symlink_denied", "文件工具不接受符号链接") from exc
                raise ToolError("read_failed", "文件不可访问或包含符号链接") from exc

    def entries(self, value: str) -> list[dict[str, object]]:
        """列出单层可见条目和链接类型，隐藏宿主私有路径和特殊文件。"""
        path = self.path(value)
        entries: list[dict[str, object]] = []
        with self._directory(path) as fd:
            with os.scandir(fd) as iterator:
                for index, entry in enumerate(iterator):
                    if index >= MAX_TREE_ENTRIES:
                        raise ToolError("directory_too_large", "目录条目超过上限，请缩小工作区")
                    relative = (path / entry.name).as_posix()
                    if not self.permissions.visible(relative):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError as exc:
                        raise ToolError("directory_changed", "目录在读取期间变化，请重新读取") from exc
                    if stat.S_ISDIR(info.st_mode):
                        entries.append({"path": relative, "type": "directory"})
                    elif stat.S_ISREG(info.st_mode) and not self.permissions.private_inode(info):
                        entries.append({"path": relative, "type": "file", "bytes": info.st_size})
                    elif stat.S_ISLNK(info.st_mode):
                        entries.append({"path": relative, "type": "symlink"})
        return sorted(entries, key=lambda entry: str(entry["path"]))

    def write(self, value: str, content: str, expected_revision: str) -> dict[str, object]:
        """核对读取版本后原子替换；新增文件以 missing 为前置条件，绝不覆盖已有路径。"""
        path = self.path(value, write=True)
        if not path.parts:
            raise ToolError("not_regular_file", "不能替换工作区根目录")
        data = content.encode("utf-8")
        if len(data) > MAX_FILE_BYTES or "\x00" in content:
            raise ToolError("invalid_file_content", "写入内容必须是大小受限且无 NUL 的 UTF-8 文本")
        with self._directory(path.parent, create=expected_revision == "missing") as parent:
            try:
                try:
                    previous = self._read_at(parent, path.name, MAX_FILE_BYTES)
                    previous.text()
                except FileNotFoundError:
                    previous = None
                actual = "missing" if previous is None else previous.revision
                if actual != expected_revision:
                    raise ToolError("revision_conflict", "文件版本与读取结果不一致，请重新读取后编辑")
                temporary = ".p-ai-write-" + uuid4().hex
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=parent)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(data)
                        stream.flush()
                        os.fchmod(stream.fileno(), (previous.mode & 0o777) if previous else 0o644)
                        os.fsync(stream.fileno())
                    if previous is None:
                        # link 的目标创建是排他的；竞争者新建同名文件时不会被覆盖。
                        os.link(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                    else:
                        current = self._read_at(parent, path.name, MAX_FILE_BYTES)
                        if current.revision != expected_revision:
                            raise ToolError("revision_conflict", "写入前文件已变化，请重新读取后编辑")
                        os.replace(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent)
                    os.fsync(parent)
                finally:
                    try:
                        os.unlink(temporary, dir_fd=parent)
                    except FileNotFoundError:
                        # replace 成功后临时名称已经不存在。
                        pass
            except FileExistsError as exc:
                raise ToolError("revision_conflict", "目标文件已被其他写入创建，请重新读取") from exc
            except OSError as exc:
                raise ToolError("write_failed", "写入未正常完成，请重新读取确认实际文件状态") from exc
        return {"path": path.as_posix(), "revision": hashlib.sha256(data).hexdigest(), "bytes": len(data)}

    def delete(self, value: str, expected_revision: str) -> dict[str, object]:
        """核对已批准文件的当前版本后删除，任何中途 I/O 失败都要求重新检查现场。"""
        path = self.path(value, write=True)
        if not path.parts:
            raise ToolError("not_regular_file", "不能删除工作区根目录")
        with self._directory(path.parent) as parent:
            try:
                previous = self._read_at(parent, path.name, MAX_FILE_BYTES)
                previous.text()
                if previous.revision != expected_revision:
                    raise ToolError("revision_conflict", "删除前文件已变化，请重新读取")
                os.unlink(path.name, dir_fd=parent)
                os.fsync(parent)
            except OSError as exc:
                raise ToolError("delete_failed", "删除未正常完成，请检查实际文件状态") from exc
        return {"path": path.as_posix(), "revision": "missing", "bytes": 0}

    async def files(self, value: str = ".", *, include_ignored: bool = False):
        """按搜索偏好遍历文件；显式选中的根目录不因依赖目录名称被过滤。"""
        root = self.path(value)
        pending = [root.as_posix()]
        visited = 0
        while pending:
            # 空目录或只含受保护条目的目录也必须给取消信号调度机会。
            await asyncio.sleep(0)
            directory = pending.pop()
            for entry in self.entries(directory):
                visited += 1
                if visited > MAX_TREE_ENTRIES:
                    raise ToolError("tree_too_large", "遍历条目超过上限，请缩小搜索目录或工作区")
                if entry["type"] == "directory":
                    try:
                        self.path(str(entry["path"]))
                    except ToolError:
                        continue
                    if include_ignored or PurePosixPath(str(entry["path"])).name not in EXCLUDED_DIRECTORIES:
                        pending.append(str(entry["path"]))
                elif entry["type"] == "file":
                    try:
                        self.path(str(entry["path"]))
                    except ToolError:
                        continue
                    yield entry
                await asyncio.sleep(0)
