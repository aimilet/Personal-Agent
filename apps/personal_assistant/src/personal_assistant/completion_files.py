"""交付文件的有界读取、格式检查与摘要；completion 使用真实字节验收，integration 复用产物清单。

复用 p-ai 的目录描述符和普通文件检查，路径中任一级链接都不能把读取引向工作目录之外。
"""

import csv
import hashlib
import io
import json
import os
from pathlib import Path
import stat

from p_ai.app.storage import directory, open_file
from p_ai.common.validation import HarnessError, json_snapshot
from p_ai.sessions.journal import unique_object
from personal_assistant.contracts import delivery_path


def delivery_limits(resources: dict) -> dict:
    """交付额度不超过原任务资源；首次执行后写入 profile，恢复时不扩大。"""
    return {"max_files": min(64, resources.get("max_file_records", 256)),
            "file_bytes": min(262_144, resources.get("max_output_bytes", 16_777_216)),
            "total_bytes": min(1_048_576, resources.get("max_output_bytes", 16_777_216)),
            "declaration_bytes": 8192}


def read_artifact(workspace: Path, relative: str, limit: int) -> tuple[dict, bytes]:
    """打开后核对 inode、类型与大小；读取中替换名称或修改内容均拒绝，不读取管道和设备。"""
    delivery_path(relative)
    path = workspace / relative
    with directory(path.parent) as parent, open_file(parent, path.name, os.O_RDONLY, private=False) as fd:
        before = os.fstat(fd)
        if before.st_size > limit:
            raise HarnessError("delivery_too_large", "交付文件超过冻结的读取额度")
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(limit + 1)
        after, named = os.fstat(fd), os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        def identity(info):
            """同时比较命名对象和读取对象，避免摘要对应已被替换的旧 inode。"""
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        if len(data) > limit or len(data) != before.st_size or identity(before) != identity(after) or identity(after) != identity(named):
            raise HarnessError("delivery_changed", "文件在读取期间发生变化，请重新生成并验收")
    try:
        excerpt = data.decode("utf-8")[:4000]
    except UnicodeDecodeError:
        excerpt = None
    return {"path": relative, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "excerpt": excerpt}, data


def artifact_list(workspace: Path, limits: dict, contents: dict | None = None) -> list[dict]:
    """枚举有界普通文件并读取清单；链接不作为产物，目录数量和总读取字节也有上限。"""
    result, used, visited = [], 0, 0

    def visit(fd: int, prefix: str):
        """相对已打开目录递归，不跟随目录链接；模型生成的大量文件不能造成无界扫描。"""
        nonlocal used, visited
        with os.scandir(fd) as entries:
            names = []
            for entry in entries:
                visited += 1
                if visited > 1024:
                    raise HarnessError("delivery_too_many_files", "工作目录条目数超过交付扫描额度")
                names.append(entry.name)
        for name in sorted(names):
            relative = f"{prefix}/{name}" if prefix else name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                delivery_path(relative)
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                try:
                    visit(child, relative)
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode):
                if len(result) >= limits["max_files"]:
                    raise HarnessError("delivery_too_many_files", "交付文件数超过冻结额度")
                item, data = read_artifact(workspace, relative, min(limits["file_bytes"], limits["total_bytes"] - used))
                used += item["bytes"]
                result.append(item)
                if contents is not None:
                    contents[relative] = data

    with directory(workspace) as root:
        visit(root, "")
    return result


def validate_content(data: bytes, format_name: str, contains: list[str]) -> None:
    """程序仅证明非空、UTF-8、JSON/CSV 结构和明确字面条件；Markdown 的语义仍由模型复核。"""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise HarnessError("delivery_encoding", "交付文本必须是 UTF-8 编码") from None
    if not text.strip():
        raise HarnessError("delivery_empty", "交付内容不能为空或只有空白")
    if text.startswith("\ufeff") or "\x00" in text:
        raise HarnessError("delivery_encoding", "交付文本不能含 BOM 或 NUL 字符")
    if any(value not in text for value in contains):
        raise HarnessError("delivery_condition", "交付内容缺少用户明确指定的必含文字")
    try:
        if format_name == "json":
            value = json.loads(text, object_pairs_hook=unique_object)
            json_snapshot(value, 262_144)
        elif format_name == "csv":
            values = csv.reader(io.StringIO(text, newline=""), strict=True)
            first = next(values)
            if not first or any(len(row) != len(first) for row in values):
                raise ValueError("不一致的列数")
    except (ValueError, StopIteration, csv.Error, RecursionError, HarnessError):
        raise HarnessError("delivery_format", "交付内容不符合契约指定的结构格式") from None
