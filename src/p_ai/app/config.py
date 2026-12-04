"""解析唯一的应用配置，并把各区块转换为已有模型、权限、上下文与扩展组件的参数。"""

from dataclasses import asdict, dataclass, field
import os
from pathlib import Path
from typing import Any

from p_ai.app.storage import read_json
from p_ai.common.validation import HarnessError, bounded_text, json_snapshot
from p_ai.context.manager import ContextLimits
from p_ai.context.resources import TaskResources
from p_ai.extensions.config import ExtensionConfig, fingerprint, parse_extensions, path_list
from p_ai.models.config import ModelConfig, parse_model_config
from p_ai.runtime.types import RunLimits
from p_ai.runtime.task_types import ToolRuntimeLimits
from p_ai.security.policy import PermissionMode
from p_ai.agents.types import AgentLimits
from p_ai.runtime.conversation import ConversationSettings


@dataclass(frozen=True)
class LogSettings:
    """运行日志只保留安全事件，轮转额度与完整会话的保存额度分开。"""
    level: str = "INFO"
    max_bytes: int = 8_388_608
    backups: int = 3

    def __post_init__(self):
        """拒绝无限日志和过小到无法保存单条事件的配置。"""
        if (self.level not in ("DEBUG", "INFO", "WARNING", "ERROR")
                or type(self.max_bytes) is not int or not 16_384 <= self.max_bytes <= 67_108_864
                or type(self.backups) is not int or not 1 <= self.backups <= 10):
            raise ValueError("日志级别或轮转额度无效")


def default_config() -> dict[str, Any]:
    """生成完整默认设置；model=null 明确表示尚未配置，离线演示仍可使用。"""
    return {"version": 1, "model": None, "mcpServers": {},
            "skills": {"enabled": True, "directories": [], "preload": [], "disabled": []},
            "permissions": {"mode": "default", "protected_paths": []},
            "runtime": asdict(RunLimits(tool_timeout=120.0)), "context": asdict(ContextLimits()),
            "resources": {"max_output_bytes": 16_777_216, "per_stream_bytes": 1_048_576, "max_file_records": 256},
            "logging": asdict(LogSettings()), "tool_runtime": asdict(ToolRuntimeLimits()), "agents": asdict(AgentLimits()),
            "conversation": asdict(ConversationSettings())}


def section(value: dict, name: str, default: dict) -> dict:
    """配置按区块补齐默认值，未知字段不被静默忽略。"""
    data = value.get(name, {})
    if type(data) is not dict or not set(data).issubset(default):
        raise HarnessError("invalid_config", f"{name} 配置类型或字段无效")
    return {**default, **data}


@dataclass(frozen=True)
class AppConfig:
    """文件只解析一次；运行使用确定的参数快照，敏感模型和原始声明不参与 repr。"""
    path: Path
    raw: dict = field(repr=False)
    model: ModelConfig | None = field(repr=False)
    mode: PermissionMode
    protected_paths: tuple[Path, ...]
    runtime: RunLimits
    context: ContextLimits
    resource_limits: dict
    logging: LogSettings
    skills: dict
    extensions: ExtensionConfig = field(repr=False)
    tool_runtime: ToolRuntimeLimits
    agents: AgentLimits
    conversation: ConversationSettings

    @property
    def secrets(self) -> tuple[str, ...]:
        """会话和运行日志使用相同的已知凭据集合。"""
        return (*((self.model.api_key,) if self.model else ()), *self.extensions.secrets)

    def require_model(self) -> ModelConfig:
        """缺少模型时在首个网络请求前停止，不生成假的凭据或地址。"""
        if self.model is None:
            raise HarnessError("model_not_configured", "模型尚未配置：请填写用户 config.json 的 model 区块，或用 p-ai init --import-config 导入已有配置")
        return self.model

    @property
    def model_binding(self) -> str:
        """恢复绑定实际模型和当前协议的端点，允许认证轮换但不能换供应端点。"""
        model = self.require_model()
        return fingerprint({"name": model.model, "protocol": model.protocol.value, "endpoint": model.endpoint(model.protocol)})


def parse_config(value: dict, path: Path, *, workspace: Path, protocol: str | None = None) -> AppConfig:
    """解析统一格式；组件各自的已有校验器继续负责业务预算与协议边界。"""
    value = json_snapshot(value, 262_144)
    defaults = default_config()
    if (type(value) is not dict or type(value.get("version")) is not int or value["version"] != 1
            or not set(value).issubset(defaults)):
        raise HarnessError("invalid_config", "需要 version=1 的统一配置；旧模型文件请先通过 p-ai init --import-config 导入")
    try:
        runtime = RunLimits(**section(value, "runtime", defaults["runtime"]))
        context = ContextLimits(**section(value, "context", defaults["context"]))
        resources = section(value, "resources", defaults["resources"])
        TaskResources(**resources)
        logging = LogSettings(**section(value, "logging", defaults["logging"]))
        tool_runtime = ToolRuntimeLimits(**section(value, "tool_runtime", defaults["tool_runtime"]))
        agents = AgentLimits(**section(value, "agents", defaults["agents"]))
        conversation = ConversationSettings(**section(value, "conversation", defaults["conversation"]))
        permission = section(value, "permissions", defaults["permissions"])
        mode = PermissionMode(permission["mode"])
    except (ValueError, TypeError) as exc:
        raise HarnessError("invalid_config", "运行、上下文、资源、权限或日志配置超出允许范围") from exc
    protected = tuple(Path(item) for item in path_list(permission["protected_paths"], "私有保护路径", path.parent))
    skills = section(value, "skills", defaults["skills"])
    if (type(skills["enabled"]) is not bool or type(skills["directories"]) is not list or len(skills["directories"]) > 14
            or type(skills["preload"]) is not list or len(skills["preload"]) > 4
            or type(skills["disabled"]) is not list or len(skills["disabled"]) > 256):
        raise HarnessError("invalid_config", "Skill 开关或列表无效：附加目录最多 14 个，预加载最多 4 项，停用最多 256 项")
    paths = path_list(skills["directories"], "Skill 目录", path.parent)
    for name in [*skills["preload"], *skills["disabled"]]:
        bounded_text(name, "Skill 名称", 256)
        if len(name) > 64:
            raise HarnessError("invalid_config", "Skill 名称超过 64 字符")
    if set(skills["preload"]) & set(skills["disabled"]):
        raise HarnessError("invalid_config", "同一个 Skill 不能同时预加载和停用")
    skills = {**skills, "directories": list(paths), "preload": list(dict.fromkeys(skills["preload"])),
              "disabled": list(dict.fromkeys(skills["disabled"]))}
    model_data = value.get("model")
    model = parse_model_config(model_data, protocol=protocol) if model_data is not None else None
    extensions = parse_extensions({"mcpServers": value.get("mcpServers", {})}, workspace, path=path)
    return AppConfig(path, value, model, mode, protected, runtime, context, resources, logging, skills, extensions, tool_runtime, agents, conversation)


def load_config(path: Path, *, workspace: Path, protocol: str | None = None) -> AppConfig:
    """只从一个私有文件读取设置，不按当前目录搜寻第二份隐式配置。"""
    path = Path(os.path.abspath(path.expanduser()))
    return parse_config(read_json(path), path, workspace=workspace, protocol=protocol)
