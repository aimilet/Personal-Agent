"""为用户配置和日志提供私有文件 I/O；路径逐级打开，发布配置时保持原子性。"""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
from uuid import uuid4

from p_ai.common.validation import HarnessError, json_object, json_snapshot

CONFIG_BYTES = 262_144


@contextmanager
def directory(path: Path, *, create: bool = False, private: bool = False):
    """通过目录描述符固定每一级路径，拒绝链接；只约束最终的托管目录为私有。"""
    path = path.absolute()
    descriptors = []
    try:
        try:
            fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            descriptors.append(fd)
            for part in path.parts[1:]:
                if part in (".", ".."):
                    raise HarnessError("invalid_app_path", "应用目录必须是规范的绝对路径")
                if create:
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass  # 随后的 O_NOFOLLOW 打开仍检查实际目录。
                fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                descriptors.append(fd)
            info = os.fstat(fd)
            if private and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700):
                raise HarnessError("app_permissions", "用户数据目录必须由当前用户拥有，且权限为 0700")
        except OSError as exc:
            raise HarnessError("app_directory_io", "应用目录不存在、不可访问或包含链接") from exc
        yield fd
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def check_file(fd: int, *, private: bool = True) -> os.stat_result:
    """文件不能是设备、管道、硬链接或其他用户文件；托管内容额外要求 0600。"""
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or private and stat.S_IMODE(info.st_mode) != 0o600):
        raise HarnessError("app_file_permissions", "应用文件必须是当前用户的独立普通文件；私有配置和日志权限须为 0600")
    return info


@contextmanager
def open_file(parent: int, name: str, flags: int, *, private: bool = True):
    """所有调用者只提供受控文件名，打开后再核对真实 inode 的权限。"""
    if not name or "/" in name or name in (".", ".."):
        raise HarnessError("invalid_app_path", "应用文件名无效")
    fd = -1
    try:
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600, dir_fd=parent)
        check_file(fd, private=private)
        yield fd
    finally:
        if fd >= 0:
            os.close(fd)


def read_json(path: Path, *, private: bool = True, limit: int = CONFIG_BYTES) -> dict:
    """有界读取标准 JSON，前后元数据不一致时拒绝把混合版本当作有效配置。"""
    try:
        with directory(path.parent) as parent, open_file(parent, path.name, os.O_RDONLY, private=private) as fd:
            before = os.fstat(fd)
            with os.fdopen(os.dup(fd), "rb") as stream:
                raw = stream.read(limit + 1)
            after = os.fstat(fd)
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise HarnessError("config_changed", "读取期间配置发生变化，请重新运行")
        return json_object(raw.decode("utf-8"), limit)
    except (OSError, UnicodeError) as exc:
        raise HarnessError("config_unreadable", "无法读取 UTF-8 配置文件") from exc


def revision(value: dict) -> str:
    """仅用于初始化前后的一致性比较，摘要和原始配置都不进入普通日志。"""
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def publish_json(path: Path, value: dict, *, expected: str | None = None) -> bool:
    """以链接排他创建；只在显式导入且前置版本匹配时原子替换初始配置。"""
    payload = (json.dumps(json_snapshot(value, CONFIG_BYTES), ensure_ascii=False, indent=2) + "\n").encode()
    temporary = ".p-ai-write-" + uuid4().hex
    try:
        with directory(path.parent) as parent:
            try:
                with open_file(parent, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL) as fd:
                    view = memoryview(payload)
                    while view:
                        written = os.write(fd, view)
                        if written <= 0:
                            raise OSError("short write")
                        view = view[written:]
                    os.fsync(fd)
                if expected is None:
                    try:
                        os.link(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                    except FileExistsError:
                        return False
                else:
                    if revision(read_json(path)) != expected:
                        raise HarnessError("config_changed", "配置在导入前已改变，本次没有覆盖")
                    os.replace(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
                return True
            finally:
                try:
                    os.unlink(temporary, dir_fd=parent)
                except FileNotFoundError:
                    pass  # replace 成功时临时名称已被消费。
    except OSError as exc:
        raise HarnessError("config_write_failed", "配置未正常发布，请检查用户目录权限和磁盘空间") from exc


@contextmanager
def file_lock(parent: int, name: str):
    """短事务共享进程锁，协调首次初始化、配置导入或日志轮转。"""
    with open_file(parent, name, os.O_RDWR | os.O_CREAT) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
