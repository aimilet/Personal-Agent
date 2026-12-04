"""解析统一配置中的模型区块并验证完整 HTTP 端点；由 app 模块负责文件读取。"""

from dataclasses import dataclass, field
from enum import StrEnum
import re
from urllib.parse import urlsplit

from p_ai.common.validation import HarnessError, bounded_text, json_snapshot


class ModelProtocol(StrEnum):
    """运行时显式选择的 HTTP 协议，不按模型名或错误响应自动猜测。"""

    CHAT = "chat"
    RESPONSES = "responses"
    ANTHROPIC = "anthropic"


REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")


def parse_protocol(value: object) -> ModelProtocol:
    """将配置或调用参数收敛为固定协议枚举，拒绝拼写错误和非字符串。"""
    if not isinstance(value, str):
        raise HarnessError("invalid_config", "protocol 必须是 chat、responses 或 anthropic")
    try:
        return ModelProtocol(value)
    except ValueError:
        raise HarnessError("invalid_config", "protocol 必须是 chat、responses 或 anthropic") from None


@dataclass(frozen=True)
class ModelConfig:
    """保留用户提供的协议地址；密钥及工作区 URL 不参与 repr。"""

    model: str
    api_key: str = field(repr=False)
    chat_url: str | None = field(default=None, repr=False)
    response_url: str | None = field(default=None, repr=False)
    anthropic_url: str | None = field(default=None, repr=False)
    protocol: ModelProtocol = ModelProtocol.CHAT
    # 思考强度是可选的请求参数；None 表示不发送该字段，由服务端使用模型默认值。
    reasoning_effort: str | None = None

    def __post_init__(self) -> None:
        """配置对象即校验边界，禁止请求地址中夹带认证信息或任意查询参数。"""
        if type(self.model) is not str or re.fullmatch(r"[A-Za-z0-9._:/-]{1,128}", self.model) is None:
            raise HarnessError("invalid_config", "模型名称格式无效")
        if type(self.api_key) is not str or re.fullmatch(r"[!-~]{1,8192}", self.api_key) is None:
            raise HarnessError("invalid_config", "API 密钥必须是无空白的有效字符串")
        if self.model == self.api_key:
            raise HarnessError("invalid_config", "模型名称与密钥不能相同")
        object.__setattr__(self, "protocol", parse_protocol(self.protocol))
        if self.reasoning_effort is not None and (type(self.reasoning_effort) is not str
                                                  or self.reasoning_effort not in REASONING_EFFORTS):
            raise HarnessError("invalid_config", "reasoning_effort 必须是 " + "、".join(REASONING_EFFORTS) + " 之一")
        if self.reasoning_effort is not None and self.protocol == ModelProtocol.ANTHROPIC:
            # 本版只映射了 chat 与 responses 的思考强度字段；配置了却不发送会让用户误以为已经生效。
            raise HarnessError("invalid_config", "当前只有 chat 与 responses 协议支持 reasoning_effort，请删除该字段或更换协议")
        for value, suffix in ((self.chat_url, "/chat/completions"),
                              (self.response_url, "/responses"), (self.anthropic_url, "/messages")):
            if value is None:
                continue
            bounded_text(value, "模型 HTTP 端点", 2048)
            try:
                endpoint = urlsplit(value)
                local_http = endpoint.scheme == "http" and endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
                valid = (bool(endpoint.hostname) and (endpoint.scheme == "https" or local_http)
                         and endpoint.username is None and endpoint.password is None
                         and not endpoint.query and not endpoint.fragment and endpoint.path.endswith(suffix)
                         and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 or char == "\\"
                                     for char in value))
                endpoint.port  # 提前验证非法端口，避免网络层错误带出配置内容。
            except ValueError:
                valid = False
            if not valid:
                raise HarnessError("invalid_config", "请提供安全的完整 HTTP 端点，而非 SDK Base URL")
        self.endpoint(self.protocol)

    def endpoint(self, protocol: ModelProtocol) -> str:
        """只取指定协议的完整地址；缺失时失败，不回退到其他协议。"""
        selected = parse_protocol(protocol)
        endpoint = {ModelProtocol.CHAT: self.chat_url, ModelProtocol.RESPONSES: self.response_url,
                    ModelProtocol.ANTHROPIC: self.anthropic_url}[selected]
        if endpoint is None:
            raise HarnessError("missing_model_endpoint", f"未配置 {selected.value} 协议的 HTTP 端点")
        return endpoint


def parse_model_config(value: dict, *, protocol: ModelProtocol | str | None = None) -> ModelConfig:
    """只解析模型区块；显式协议覆盖先于所选端点检查，不保留旧文件格式的隐式分支。"""
    values = json_snapshot(value, 32_768)
    required = {"name", "api_key"}
    allowed = required | {"protocol", "chat_url", "response_url", "anthropic_url", "reasoning_effort"}
    if type(values) is not dict or not required.issubset(values) or not set(values).issubset(allowed):
        raise HarnessError("invalid_config", "模型配置缺少必需字段或包含未知字段")
    if any(type(value) is not str for value in values.values()):
        raise HarnessError("invalid_config", "模型配置的字段值必须全部为字符串")
    configured = parse_protocol(values.get("protocol", ModelProtocol.CHAT))
    selected = configured if protocol is None else parse_protocol(protocol)
    return ModelConfig(values["name"], values["api_key"], values.get("chat_url"),
                       values.get("response_url"), values.get("anthropic_url"), selected,
                       values.get("reasoning_effort"))
