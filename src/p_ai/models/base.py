"""定义带真实用量的统一模型响应；离线脚本与三种 HTTP 适配器供同一个 Loop 使用。"""

from dataclasses import dataclass, field
from typing import Protocol

from p_ai.runtime.types import Message
from p_ai.models.usage import TokenUsage
from p_ai.common.validation import HarnessError, bounded_text


class ModelTransientError(HarnessError):
    """仅连接、超时、429 和服务端临时错误允许由 Loop 有限重试。"""


@dataclass(frozen=True)
class ModelResponse:
    """仅携带最终 JSON 文本与归一化计数，不向 Loop 暴露认证或原始 HTTP 信封。"""

    text: str
    usage: TokenUsage = field(default_factory=TokenUsage)

    def __post_init__(self) -> None:
        """让自定义模型也遵守相同的文本和用量边界。"""
        bounded_text(self.text, "模型响应", 65_536)
        if not isinstance(self.usage, TokenUsage):
            raise TypeError("模型响应的 usage 必须为 TokenUsage")


class ModelRejectedResponse(HarnessError):
    """携带已收到但不合 JSON 契约的有界文本，供私有会话留证，异常说明不包含正文。"""

    def __init__(self, code: str, message: str, response: ModelResponse):
        """异常仍阻止执行；原始文本和真实用量不因适配层提前拒绝而丢失。"""
        super().__init__(code, message)
        self.response = response


class ModelClient(Protocol):
    """一次 complete 对应一次可计数调用；实现必须传播取消且不能暗中无限重试。"""

    async def complete(self, messages: tuple[Message, ...]) -> ModelResponse:
        """返回完整 JSON 文本与用量，网络或协议错误应向调用者抛出。"""
        ...
