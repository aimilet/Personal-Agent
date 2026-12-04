"""应用策略和私有目录配置；只引用 p-ai 的模型配置路径，不复制凭据。"""

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from p_ai.app.paths import UserPaths
from p_ai.app.storage import directory, publish_json, read_json
from p_ai.common.validation import HarnessError, bounded_text
from p_ai.models.config import REASONING_EFFORTS, ModelProtocol

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Settings:
    """策略上限按应用持久记录计数；重启不会刷新事件尝试或当日调用额度。"""

    version: int = 1
    timezone: str = "Asia/Shanghai"
    daily_model_calls: int = 40
    event_attempts: int = 3
    model_timeout: float = 60.0
    max_output_tokens: int = 2048
    context_bytes: int = 32768
    daily_suggestions: int = 3
    cooldown_seconds: int = 3600
    suggestion_lifetime_hours: int = 48
    quiet_start_hour: int = 22
    quiet_end_hour: int = 8
    preference_prior: float = 8.0
    daily_job_calls: int = 80
    job_model_calls: int = 24
    job_seconds: int = 900
    job_tool_seconds: int = 120
    # 消息分析是结构化提取，默认用低思考强度；空字符串表示沿用 p-ai 模型配置中的设置。后台工作始终沿用模型配置。
    analysis_reasoning_effort: str = "low"
    p_ai_config: str = ""
    graph_python: str = ""
    graph_config: str = ""
    # 授权绑定服务定义摘要；保存名称本身不能允许后来扩大的地址、进程或挂载范围。
    mcp_permissions: dict[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self):
        """类型、范围和时区在启动前校验，未知字段由配置入口统一拒绝。"""
        limits = {
            "version": (1, 1), "daily_model_calls": (1, 1000),
            "event_attempts": (1, 5), "max_output_tokens": (1024, 8192),
            "context_bytes": (8192, 131072), "daily_suggestions": (0, 50),
            "cooldown_seconds": (0, 604800), "suggestion_lifetime_hours": (1, 720),
            "quiet_start_hour": (0, 23), "quiet_end_hour": (0, 23),
            # 后台工作额度与旁路分析分开计量；单项上限会转换成 p-ai 的 RunLimits。
            "daily_job_calls": (2, 5000), "job_model_calls": (2, 1000),
            "job_seconds": (60, 86400), "job_tool_seconds": (5, 3600),
        }
        for name, (low, high) in limits.items():
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise HarnessError("invalid_assistant_config", f"{name} 超出允许范围")
        if self.job_model_calls > self.daily_job_calls:
            raise HarnessError("invalid_assistant_config", "单项工作的模型调用上限不能超过每日后台额度")
        for name, low, high in (("model_timeout", 1, 300), ("preference_prior", 1, 100)):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
                raise HarnessError("invalid_assistant_config", f"{name} 超出允许范围")
        if type(self.analysis_reasoning_effort) is not str or self.analysis_reasoning_effort not in ("", *REASONING_EFFORTS):
            raise HarnessError("invalid_assistant_config", "analysis_reasoning_effort 取值无效")
        bounded_text(self.timezone, "时区", 100)
        try:
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise HarnessError("invalid_assistant_config", "时区必须是有效的 IANA 时区") from None
        if self.p_ai_config:
            checked_path(self.p_ai_config)
        elif type(self.p_ai_config) is not str:
            raise HarnessError("invalid_assistant_config", "p_ai_config 必须为路径字符串")
        if type(self.graph_python) is not str or type(self.graph_config) is not str or bool(self.graph_python) != bool(self.graph_config):
            raise HarnessError("invalid_assistant_config", "graph_python 与 graph_config 必须同时配置或同时留空")
        if self.graph_python:
            checked_path(self.graph_python)
            checked_path(self.graph_config)
        if (type(self.mcp_permissions) is not dict or len(self.mcp_permissions) > 16
                or any(type(name) is not str or re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name) is None
                       or type(binding) is not str or re.fullmatch(r"[0-9a-f]{64}", binding) is None
                       for name, binding in self.mcp_permissions.items())):
            raise HarnessError("invalid_assistant_config", "MCP 后台授权必须绑定至多 16 个有效服务定义摘要")

    @property
    def policy_version(self) -> str:
        """策略摘要排除模型路径；决定与预算保留可追溯的实际策略身份。"""
        values = asdict(self)
        values.pop("p_ai_config")
        values.pop("graph_python")
        values.pop("graph_config")
        values.pop("mcp_permissions")  # 扩展授权不改变消息分析和建议策略。
        return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def checked_path(value: str) -> Path:
    """只接受规范绝对 Linux 路径；最终文件权限和链接由私有 I/O 再检查。"""
    bounded_text(value, "应用路径", 4096)
    path = Path(value).expanduser()
    if (not path.is_absolute() or path == Path("/") or ".." in path.parts
            or len(path.parts) > 64 or "\\" in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise HarnessError("invalid_assistant_path", "请使用非根目录的规范绝对路径")
    return path


def default_root() -> Path:
    """应用数据与 p-ai 会话分离；环境覆盖只选择本应用的用户目录。"""
    return checked_path(os.environ.get(
        "PERSONAL_ASSISTANT_HOME", str(Path.home() / ".local/share/personal_assistant")))


def initialize(root: Path, *, p_ai_config: Path | None = None) -> Settings:
    """排他发布初始配置；已存在的用户设置原样保留。工作会话与产物目录在首次执行时创建。"""
    root = checked_path(str(root))
    for path in (root, root / "state", root / "notes"):
        with directory(path, create=True, private=True):
            pass
    value = Settings(p_ai_config=str(p_ai_config or UserPaths.discover().config))
    publish_json(root / "assistant.json", asdict(value))
    return load_settings(root)


def load_settings(root: Path) -> Settings:
    """拒绝未知字段及损坏配置，不自动覆盖已有状态。"""
    value = read_json(checked_path(str(root)) / "assistant.json")
    if not set(value).issubset(Settings.__dataclass_fields__):
        raise HarnessError("invalid_assistant_config", "助理配置包含未知字段")
    if "version" not in value:
        raise HarnessError("invalid_assistant_config", "助理配置缺少版本")
    return Settings(**value)


def analysis_model(model, settings: Settings):
    """分析侧使用的模型配置：只覆盖思考强度，名称、端点与凭据沿用 p-ai 配置。

    p-ai 只为 chat 与 responses 映射了该参数；anthropic 协议下应用默认值不适用，沿用模型配置并留下日志。
    """
    if not settings.analysis_reasoning_effort:
        return model
    if model.protocol == ModelProtocol.ANTHROPIC:
        LOGGER.info("analysis.reasoning_effort_not_applied protocol=%s", model.protocol.value)
        return model
    return replace(model, reasoning_effort=settings.analysis_reasoning_effort)


def utc_now() -> datetime:
    """生产时钟统一返回带时区时刻；测试通过应用构造器注入确定时钟。"""
    return datetime.now(timezone.utc)
