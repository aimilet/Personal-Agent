"""在 Harness 的 MCP 任务内限制 SDK 日志为元信息，防止协议异常带出响应正文或认证。"""

from contextlib import contextmanager
from contextvars import ContextVar
import logging

_active: ContextVar[bool] = ContextVar("p_ai_mcp_safe_logs", default=False)


class MetadataFilter(logging.Filter):
    """只影响扩展拥有的协程及其 SDK 子任务，不改变其他宿主 MCP 客户端的日志。"""

    def filter(self, record: logging.LogRecord) -> bool:
        """保留模块、级别、异常类型和状态码，不记录不可控的异常原文与堆栈局部值。"""
        if _active.get():
            error = record.exc_info[1] if record.exc_info else None
            status = getattr(getattr(error, "response", None), "status_code", None)
            record.msg = "MCP SDK event [%s] exception=%s http_status=%s"
            record.args = (record.name, type(error).__name__ if error else None, status if type(status) is int else None)
            record.exc_info = record.exc_text = record.stack_info = None
        return True


_filter = MetadataFilter()


def install_log_filters() -> None:
    """覆盖 SDK 与它的 HTTP 客户端，包括延迟导入后新注册的 logger。"""
    for name, logger in tuple(logging.Logger.manager.loggerDict.items()):
        related = name == "client" or any(name == root or name.startswith(root + ".") for root in ("mcp", "httpx2", "httpcore2"))
        if related and isinstance(logger, logging.Logger) and _filter not in logger.filters:
            logger.addFilter(_filter)


@contextmanager
def safe_sdk_logs():
    """SDK 已导入后安装一次过滤器，任务上下文决定是否启用。"""
    install_log_filters()
    token = _active.set(True)
    try:
        yield
    finally:
        _active.reset(token)
