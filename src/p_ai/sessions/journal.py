"""单文件 JSONL 会话日志：独占锁、逐条 fsync、内容去重和尾部半条记录恢复。"""

import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Any

from p_ai.common.validation import HarnessError


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """拒绝重复键，避免校验看到的值与恢复阶段使用的值不一致。"""
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate key")
        value[key] = item
    return value


class SessionError(HarnessError):
    """会话完整性或持久化失败必须阻止后续执行，不能静默退回内存运行。"""


class SessionJournal:
    """一个会话只有一个 JSONL 文件；正文作为去重块保存，检查点仅引用块。"""
    MAX_LINE = 32 * 1024 * 1024
    MAX_FILE = 512 * 1024 * 1024

    def __init__(self, path: Path, *, create: bool, secrets: tuple[str, ...] = (), readonly: bool = False) -> None:
        """创建或锁定私有会话文件，不接受链接、其他用户文件或公开可读文件。"""
        self.path = path.absolute()
        if type(readonly) is not bool or readonly and create:
            raise ValueError("只读会话不能用于创建文件")
        self.readonly = readonly
        self.secrets = tuple(sorted((item for item in secrets if item), key=len, reverse=True))
        self.blocks: dict[str, Any] = {}
        self.sequence = 0
        self.event_sequence = 0
        self.previous_hash = "0" * 64
        self.latest: dict[str, Any] | None = None
        self.header: dict[str, Any] | None = None
        self.latest_extensions: str | None = None
        self._pending_extensions: dict[str, str] | None = None
        self.repaired_tail = False
        self.failed = False
        self.fd = -1
        flags = (os.O_RDONLY if readonly else os.O_RDWR) | os.O_CLOEXEC | os.O_NOFOLLOW
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            flags |= os.O_CREAT | os.O_EXCL
        try:
            self.fd = os.open(self.path, flags, 0o600)
            info = os.fstat(self.fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
                raise SessionError("session_permissions", "会话文件必须是当前用户独占的普通文件，权限为 0600")
            self.identity = (info.st_dev, info.st_ino)
            fcntl.flock(self.fd, (fcntl.LOCK_SH if readonly else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            self._read()
            if create:
                parent = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
                try:
                    os.fsync(parent)
                finally:
                    os.close(parent)
        except BlockingIOError as exc:
            self.close()
            raise SessionError("session_busy", "另一个进程正在使用该会话") from exc
        except OSError as exc:
            self.close()
            raise SessionError("session_io", "无法打开私有会话文件") from exc
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        """关闭描述符即释放进程锁，不删除会话数据。"""
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self):
        """支持同步资源作用域。"""
        return self

    def __exit__(self, *args):
        """不吞掉运行或持久化异常。"""
        self.close()

    def clean(self, value: Any) -> Any:
        """凭据替换保持字符长度；完整会话是私有任务数据，普通事件不含正文。"""
        if isinstance(value, str):
            for secret in self.secrets:
                for variant in (secret, json.dumps(secret, ensure_ascii=False)[1:-1]):
                    value = value.replace(variant, "*" * len(variant))
            return value
        if isinstance(value, list):
            return [self.clean(item) for item in value]
        if isinstance(value, dict):
            return {self.clean(key): self.clean(item) for key, item in value.items()}
        return value

    def redacted(self, value: Any) -> bool:
        """含凭据的待执行参数不能在恢复时自动用星号代替执行。"""
        return self.clean(value) != value

    @staticmethod
    def _encode(value: Any) -> bytes:
        """只使用标准有限 JSON，不反序列化 Python 对象或执行任何记录内容。"""
        try:
            return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
            raise SessionError("session_invalid", "会话数据不是可保存的有限 JSON") from exc

    def _read(self) -> None:
        """只有最后一条缺少换行的记录可视为未提交；中间损坏或哈希不符直接拒绝。"""
        size = os.fstat(self.fd).st_size
        if size > self.MAX_FILE:
            raise SessionError("session_too_large", "会话文件超过读取上限")
        end = 0
        with os.fdopen(os.dup(self.fd), "rb") as stream:
            while line := stream.readline(self.MAX_LINE + 1):
                if len(line) > self.MAX_LINE:
                    raise SessionError("session_too_large", "会话单条记录超过上限")
                if not line.endswith(b"\n"):
                    if not self.readonly:
                        self.repaired_tail = True
                        os.ftruncate(self.fd, end)
                        os.fsync(self.fd)
                    break
                try:
                    record = json.loads(line, object_pairs_hook=unique_object)
                    digest = record.pop("hash")
                    valid = (set(record) == {"seq", "previous", "kind", "data"}
                             and type(record["seq"]) is int and record["seq"] == self.sequence + 1
                             and record["previous"] == self.previous_hash
                             and digest == hashlib.sha256(self._encode(record)).hexdigest())
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
                    raise SessionError("session_corrupt", "会话包含损坏的已提交记录") from exc
                if not valid:
                    raise SessionError("session_corrupt", "会话记录顺序或完整性校验失败")
                self._accept(record["kind"], record["data"])
                self.sequence, self.previous_hash = record["seq"], digest
                end = stream.tell()
        os.lseek(self.fd, 0, os.SEEK_END)
        self.end_offset = end

    def _accept(self, kind: str, data: Any) -> None:
        """严格识别记录类型；内容块引用在恢复前验证，未知版本不猜测迁移。"""
        pending_extensions = self._pending_extensions
        self._pending_extensions = None
        if type(data) is not dict:
            raise SessionError("session_corrupt", "会话记录载荷必须是对象")
        if kind == "header":
            if data.get("version") == 3 and not self.readonly:
                raise SessionError("session_upgrade_required", "版本 3 须先用 p-ai migrate-session 源文件 目标文件 显式转换")
            if (self.header is not None or self.sequence != 0 or type(data.get("version")) is not int
                    or data.get("version") not in ((3, 4) if self.readonly else (4,)) or set(data) != {"version", "contract", "metadata"}
                    or type(data["contract"]) is not dict or type(data["metadata"]) is not dict):
                raise SessionError("session_version", "会话版本不受支持或头部重复")
            self.header = data
        elif self.header is None:
            raise SessionError("session_corrupt", "会话内容必须位于有效头部之后")
        elif kind == "block":
            if set(data) != {"id", "value"} or data["id"] != hashlib.sha256(self._encode(data["value"])).hexdigest():
                raise SessionError("session_corrupt", "内容块校验失败")
            self.blocks[data["id"]] = data["value"]
        elif kind == "checkpoint":
            if (not {"reason", "state"}.issubset(data) or not set(data).issubset({"reason", "state", "conversation", "manual_compaction"})
                    or type(data["state"]) is not str
                    or type(data["reason"]) is not str or data["state"] not in self.blocks):
                raise SessionError("session_corrupt", "检查点格式无效")
            for name in ("conversation", "manual_compaction"):
                if name in data and (type(data[name]) is not str or data[name] not in self.blocks):
                    raise SessionError("session_corrupt", "检查点附加状态引用无效")
            self.latest = data
            self.latest_extensions = (pending_extensions["data"] if pending_extensions
                                      and pending_extensions["snapshot"] == data["state"] else None)
        elif kind == "extensions":
            if (set(data) != {"snapshot", "data"} or any(type(value) is not str or value not in self.blocks for value in data.values())):
                raise SessionError("session_corrupt", "扩展状态引用无效")
            self._pending_extensions = data
        elif kind == "event":
            if (set(data) != {"run_id", "sequence", "kind", "data"}
                    or type(data["sequence"]) is not int or data["sequence"] <= self.event_sequence
                    or type(data["run_id"]) is not str or type(data["kind"]) is not str or type(data["data"]) is not dict):
                raise SessionError("session_corrupt", "会话事件格式或顺序无效")
            self.event_sequence = data["sequence"]
        else:
            raise SessionError("session_version", "会话含未知记录类型")

    def append(self, kind: str, data: dict[str, Any]) -> None:
        """写入并同步成功后才更新内存索引；失败后禁止继续写入或执行。"""
        if self.readonly:
            raise SessionError("session_read_only", "只读视图不能追加或修改会话")
        if self.failed or self.fd < 0:
            raise SessionError("session_io", "会话写入通道已失效")
        data = self.clean(data)
        record = {"seq": self.sequence + 1, "previous": self.previous_hash, "kind": kind, "data": data}
        digest = hashlib.sha256(self._encode(record)).hexdigest()
        payload = self._encode({**record, "hash": digest}) + b"\n"
        if len(payload) > self.MAX_LINE or self.end_offset + len(payload) > self.MAX_FILE:
            raise SessionError("session_too_large", "会话容量已达上限，后续操作未启动")
        try:
            info, named = os.fstat(self.fd), self.path.stat(follow_symlinks=False)
            if (named.st_dev, named.st_ino) != self.identity or info.st_size != self.end_offset:
                raise SessionError("session_modified", "会话文件被外部替换或修改")
            view = memoryview(payload)
            while view:
                written = os.write(self.fd, view)
                if written <= 0:
                    raise OSError("short write")
                view = view[written:]
            os.fsync(self.fd)
        except (OSError, SessionError) as exc:
            self.failed = True
            raise SessionError("session_io", "会话落盘失败，已停止后续执行") from exc
        self._accept(kind, data)
        self.sequence, self.previous_hash = record["seq"], digest
        self.end_offset += len(payload)

    def put(self, value: Any) -> str:
        """不可变内容按摘要去重，避免每个检查点重复写入整段对话和工具正文。"""
        value = self.clean(value)
        encoded = self._encode(value)
        identifier = hashlib.sha256(encoded).hexdigest()
        if identifier not in self.blocks:
            self.append("block", {"id": identifier, "value": value})
        return identifier

    def get(self, identifier: str) -> Any:
        """返回独立 JSON 副本，引用必须已出现在当前会话文件中。"""
        if type(identifier) is not str or identifier not in self.blocks:
            raise SessionError("session_corrupt", "会话引用了不存在的内容块")
        return json.loads(self._encode(self.blocks[identifier]))

    def bytes_value(self, value: bytes) -> str:
        """二进制输出先脱敏再编码，不能借 base64 绕过凭据保护。"""
        for secret in self.secrets:
            encoded = secret.encode("utf-8")
            value = value.replace(encoded, b"*" * len(encoded))
        return base64.b64encode(value).decode("ascii")
