"""持久化安全的应用事件，按容量轮转并协调多进程写入；完整对话仍由 sessions 保存。"""

from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re

from p_ai.app.config import LogSettings
from p_ai.app.storage import directory, file_lock, open_file
from p_ai.common.validation import HarnessError, json_snapshot
from p_ai.runtime.events import Event

_active: ContextVar['AppLog | None'] = ContextVar("p_ai_application_log", default=None)
LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}


class DependencyHandler(logging.Handler):
    """第三方警告只记录组件、异常类型和 HTTP 状态，不写原始日志消息或堆栈。"""

    def __init__(self, owner: 'AppLog') -> None:
        """只收 WARNING 以上的依赖事件，避免协议消息循环进入运行日志。"""
        super().__init__(logging.WARNING)
        self.owner = owner

    def emit(self, record: logging.LogRecord) -> None:
        """ContextVar 隔离并发宿主调用，避免把别的会话诊断写入当前文件。"""
        if _active.get() is not self.owner:
            return
        error = record.exc_info[1] if record.exc_info else None
        status = getattr(getattr(error, "response", None), "status_code", None)
        self.owner.record("dependency.event", {"component": record.name[:128],
            "exception": type(error).__name__ if error else None,
            "http_status": status if type(status) is int and 100 <= status <= 599 else None},
            level="ERROR" if record.levelno >= logging.ERROR else "WARNING")


class AppLog:
    """同时作为 Loop 的 EventSink 和 CLI 诊断出口；写入失败由调用方获知。"""

    def __init__(self, folder: Path, settings: LogSettings | None = None) -> None:
        """日志根目录已由应用初始化创建，认证仅保存在内存的脱敏集合中。"""
        self.folder = folder
        self.settings = settings or LogSettings()
        self.secrets: tuple[str, ...] = ()
        self.session_id: str | None = None
        self.session_path: Path | None = None
        self.failed = False
        self.handler = DependencyHandler(self)

    def configure(self, settings: LogSettings, secrets: tuple[str, ...]) -> None:
        """读取完整配置后更新日志额度；认证值不能成为任何日志字段。"""
        self.settings = settings
        variants = {variant for secret in secrets if secret
                    for variant in (secret, json.dumps(secret, ensure_ascii=False)[1:-1], json.dumps(secret, ensure_ascii=True)[1:-1])}
        self.secrets = tuple(sorted(variants, key=len, reverse=True))

    def _clean(self, value):
        """先处理结构中的文本，再序列化，保留一条完整可解析的 JSON 记录。"""
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, "*" * len(secret))
            return value
        if isinstance(value, list):
            return [self._clean(item) for item in value]
        if isinstance(value, dict):
            return {self._clean(key): self._clean(item) for key, item in value.items()}
        return value

    def record(self, kind: str, data: dict | None = None, *, level: str = "INFO") -> None:
        """只接收有界元信息；不记录任务文本、配置正文、认证头或完整工具输出。"""
        if self.failed:
            raise HarnessError("app_log_io", "运行日志写入通道已失效")
        if level not in LEVELS or re.fullmatch(r"[a-z][a-z0-9_.]{0,95}", kind) is None:
            raise HarnessError("invalid_log_event", "日志级别或事件名称无效")
        if LEVELS[level] < LEVELS[self.settings.level]:
            return
        value = {"time": datetime.now(timezone.utc).isoformat(), "level": level, "event": kind,
                 "session_id": self.session_id, "pid": os.getpid(), "data": json_snapshot(data or {}, 4096)}
        payload = (json.dumps(self._clean(value), ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        try:
            with directory(self.folder, private=True) as parent, file_lock(parent, ".lock"):
                with open_file(parent, "p-ai.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT) as fd:
                    rotate = os.fstat(fd).st_size + len(payload) > self.settings.max_bytes
                if rotate:
                    self._rotate(parent)
                with open_file(parent, "p-ai.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT) as fd:
                    view = memoryview(payload)
                    while view:
                        written = os.write(fd, view)
                        if written <= 0:
                            raise OSError("short write")
                        view = view[written:]
                    os.fsync(fd)
        except OSError as exc:
            self.failed = True
            raise HarnessError("app_log_io", "运行日志写入失败，已停止本次运行") from exc
        except HarnessError:
            self.failed = True
            raise

    def _rotate(self, parent: int) -> None:
        """锁内检查所有轮转目标，链接或非私有文件不能被当作普通备份处理。"""
        names = ["p-ai.log", *(f"p-ai.log.{index}" for index in range(1, self.settings.backups + 1))]
        present = []
        for name in names:
            try:
                with open_file(parent, name, os.O_RDONLY):
                    present.append(name)
            except FileNotFoundError:
                continue
        if names[-1] in present:
            os.unlink(names[-1], dir_fd=parent)
        for index in range(len(names) - 2, -1, -1):
            if names[index] in present:
                os.rename(names[index], names[index + 1], src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)

    def emit(self, event: Event) -> None:
        """用同一个运行 ID 关联会话与日志；事件数据由已有 Loop 产生。"""
        if self.session_id != event.run_id:
            self.session_id = event.run_id
            if self.session_path is not None:
                self.record("session.bound", {"file": str(self.session_path)})
        level = "WARNING" if (event.kind.endswith("rejected") or event.kind == "model.retrying"
            or event.kind == "run.stopped" and event.data.get("status") != "completed") else "INFO"
        self.record(event.kind, {"sequence": event.sequence, **event.data}, level=level)

    def __enter__(self):
        """只在当前应用运行作用域内捕获依赖诊断。"""
        self.token = _active.set(self)
        logging.getLogger().addHandler(self.handler)
        return self

    def __exit__(self, *args):
        """移除宿主钩子，不影响其他日志处理器或全局日志级别。"""
        logging.getLogger().removeHandler(self.handler)
        self.handler.close()
        _active.reset(self.token)
