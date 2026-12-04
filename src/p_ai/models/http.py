"""统一三种模型 HTTP 协议；共享传输与校验，各适配器只处理自身的请求和响应格式。"""

from abc import ABC, abstractmethod
import json
import math
from typing import Any, ClassVar, Self

import httpx

from p_ai.models.config import ModelConfig, ModelProtocol
from p_ai.models.base import ModelResponse, ModelTransientError, ModelRejectedResponse
from p_ai.runtime.types import Message
from p_ai.models.usage import parse_usage
from p_ai.common.validation import HarnessError, ProtocolError, bounded_text, json_object


class _HttpModel(ABC):
    """共享有界 HTTP 传输；具体协议负责字段映射，不执行工具或自动重试。"""

    protocol: ClassVar[ModelProtocol]
    minimum_tokens: ClassVar[int] = 1

    def __init__(
        self, config: ModelConfig, *, max_tokens: int = 4096, timeout: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """初始化传输；transport 用于宿主自定义连接或确定性协议测试。"""
        if type(max_tokens) is not int or not self.minimum_tokens <= max_tokens <= 16_384:
            raise ValueError(f"max_tokens 必须是 {self.minimum_tokens} 到 16384 的整数")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 300:
            raise ValueError("HTTP timeout 必须是 0 到 300 之间的有限正数")
        self._config = config
        self._max_tokens = max_tokens
        self._endpoint = config.endpoint(self.protocol)
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=min(10.0, timeout)),
            follow_redirects=False, transport=transport,
            headers={"Content-Type": "application/json", **self._authentication_headers()},
        )

    @property
    def max_output_tokens(self) -> int:
        """向宿主公开实际发送的输出上限，用于校验上下文的预留空间。"""
        return self._max_tokens

    async def __aenter__(self) -> Self:
        """将客户端生命周期绑定到宿主异步作用域。"""
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        """退出时释放连接，不吞掉取消或调用异常。"""
        await self.aclose()

    async def aclose(self) -> None:
        """允许未使用 async with 的宿主显式关闭客户端。"""
        await self._client.aclose()

    def _authentication_headers(self) -> dict[str, str]:
        """Chat 和 Responses 使用 Bearer；其他协议显式覆盖认证方式。"""
        return {"Authorization": "Bearer " + self._config.api_key}

    @abstractmethod
    def _request_fields(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        """由具体协议映射已校验的通用消息及输出设置。"""

    @abstractmethod
    def _response_text(self, envelope: dict[str, Any]) -> str:
        """由具体协议校验完成状态并提取最终文本。"""

    async def complete(self, messages: tuple[Message, ...]) -> ModelResponse:
        """一次调用只发一个请求，返回最终文本及用量，思考字段和原始错误体不写日志。"""
        if self._client.is_closed:
            raise HarnessError("model_closed", "模型客户端已经关闭")
        if type(messages) not in (tuple, list) or not 1 <= len(messages) <= 128:
            raise HarnessError("invalid_model_request", "模型消息列表无效")
        wire_messages = []
        dialogue_started = False
        for message in messages:
            if (not isinstance(message, Message) or type(message.role) is not str
                    or message.role not in {"system", "user", "assistant"}):
                raise HarnessError("invalid_model_request", "模型消息类型无效")
            bounded_text(message.content, "模型消息", 1_048_576)
            if message.role == "system" and dialogue_started:
                raise HarnessError("invalid_model_request", "通用模型消息中的 system 必须位于对话开头")
            if message.role != "system":
                dialogue_started = True
            wire_messages.append({"role": message.role, "content": message.content})
        dialogue = [message for message in wire_messages if message["role"] != "system"]
        if not dialogue or dialogue[0]["role"] != "user" or dialogue[-1]["role"] != "user":
            raise HarnessError("invalid_model_request", "通用模型对话必须从 user 开始并以 user 结束")
        body = json.dumps({"model": self._config.model, "stream": False,
                           **self._request_fields(wire_messages)}, ensure_ascii=False, allow_nan=False)
        bounded_text(body, "模型 HTTP 请求", 1_048_576)
        try:
            async with self._client.stream("POST", self._endpoint, content=body.encode("utf-8")) as response:
                if response.status_code != 200:
                    # 错误体可能回显认证或业务数据，只暴露状态码。
                    error = ModelTransientError if response.status_code == 429 or 500 <= response.status_code < 600 else HarnessError
                    raise error("model_http_error", f"模型服务返回 HTTP {response.status_code}")
                if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
                    raise HarnessError("model_response_invalid", "模型服务没有返回 JSON 响应")
                data = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65_536):
                    if len(data) + len(chunk) > 1_048_576:
                        raise HarnessError("model_response_too_large", "模型 HTTP 响应超过大小上限")
                    data.extend(chunk)
        except httpx.TimeoutException:
            raise ModelTransientError("model_transport_timeout", "模型 HTTP 请求超时") from None
        except (httpx.NetworkError, httpx.RemoteProtocolError):
            raise ModelTransientError("model_transport_error", "模型 HTTP 连接或传输失败") from None
        except httpx.HTTPError:
            raise HarnessError("model_transport_error", "模型 HTTP 连接或传输失败") from None
        try:
            envelope = json_object(data.decode("utf-8"), 1_048_576)
        except UnicodeError:
            raise HarnessError("model_response_invalid", "模型响应不是 UTF-8 JSON") from None
        content = bounded_text(self._response_text(envelope), "模型最终文本", 65_536)
        # 三协议均在本地验证完整 JSON；不剥离代码围栏、不从思考内容拼造答案。
        result = ModelResponse(content, parse_usage(envelope, self.protocol))
        try:
            json_object(content)
        except ProtocolError as exc:
            raise ModelRejectedResponse(exc.code, str(exc), result) from None
        return result


def _text_parts(blocks: Any, text_type: str, *, ignored: frozenset[str] = frozenset()) -> list[str]:
    """按顺序提取文本块；只忽略声明的思考块，其他未知或工具内容必须失败。"""
    if type(blocks) is not list or not 1 <= len(blocks) <= 128:
        raise HarnessError("model_response_invalid", "模型响应内容块无效")
    parts = []
    for block in blocks:
        if type(block) is not dict or type(block.get("type")) is not str:
            raise HarnessError("model_response_invalid", "模型响应内容块类型无效")
        if block["type"] in ignored:
            continue
        if block["type"] == "refusal":
            raise HarnessError("model_response_incomplete", "模型拒绝了本次生成")
        if block["type"] != text_type:
            raise HarnessError("model_response_invalid", "模型返回了当前契约不支持的内容块")
        parts.append(bounded_text(block.get("text"), "模型文本块", 65_536, empty=True))
    return parts


class ChatCompletionsModel(_HttpModel):
    """映射 messages、response_format 和 choices，保持 Chat Completions 调用语义。"""

    protocol = ModelProtocol.CHAT

    def _request_fields(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        """使用 Chat JSON Object 模式，工具决策仍由本地 Loop 执行。"""
        fields = {"messages": messages, "response_format": {"type": "json_object"},
                  "max_tokens": self._max_tokens}
        if self._config.reasoning_effort is not None:
            fields["reasoning_effort"] = self._config.reasoning_effort
        return fields

    def _response_text(self, envelope: dict[str, Any]) -> str:
        """只接受正常结束的单个助手文本候选。"""
        choices = envelope.get("choices")
        if type(choices) is not list or len(choices) != 1 or type(choices[0]) is not dict:
            raise HarnessError("model_response_invalid", "模型响应没有唯一候选结果")
        choice = choices[0]
        if choice.get("finish_reason") != "stop":
            raise HarnessError("model_response_incomplete", "模型响应未正常结束，可能达到输出上限或被服务拒绝")
        message = choice.get("message")
        if type(message) is not dict or message.get("role") != "assistant" or message.get("tool_calls"):
            raise HarnessError("model_response_invalid", "模型没有返回约定的助手文本")
        if message.get("refusal"):
            raise HarnessError("model_response_incomplete", "模型拒绝了本次生成")
        return message.get("content")


class ResponsesModel(_HttpModel):
    """映射 Responses 的 input、text.format 和分类型 output，不依赖 SDK output_text 属性。"""

    protocol = ModelProtocol.RESPONSES
    minimum_tokens = 16

    def _request_fields(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        """发送独立的完整上下文快照，不创建依赖 previous_response_id 的服务端会话链。"""
        fields = {"input": messages, "text": {"format": {"type": "json_object"}},
                  "max_output_tokens": self._max_tokens, "store": False}
        if self._config.reasoning_effort is not None:
            fields["reasoning"] = {"effort": self._config.reasoning_effort}
        return fields

    def _response_text(self, envelope: dict[str, Any]) -> str:
        """检查整体和消息完成状态，遍历全部输出以防静默丢弃原生工具调用。"""
        if (envelope.get("status") != "completed" or envelope.get("error") is not None
                or envelope.get("incomplete_details") is not None):
            raise HarnessError("model_response_incomplete", "Responses 生成未正常完成")
        output = envelope.get("output")
        if type(output) is not list or not 1 <= len(output) <= 128:
            raise HarnessError("model_response_invalid", "Responses 没有有效的输出条目")
        parts = []
        for item in output:
            if type(item) is not dict:
                raise HarnessError("model_response_invalid", "Responses 输出条目无效")
            if item.get("status") not in (None, "completed"):
                raise HarnessError("model_response_incomplete", "Responses 输出条目尚未完成")
            if item.get("type") == "reasoning":
                continue
            if item.get("type") != "message" or item.get("role") != "assistant":
                raise HarnessError("model_response_invalid", "Responses 返回了不支持的输出条目")
            parts.extend(_text_parts(item.get("content"), "output_text"))
        return "".join(parts)


class AnthropicMessagesModel(_HttpModel):
    """映射 Messages 的顶层 system、独立认证头及文本内容块。"""

    protocol = ModelProtocol.ANTHROPIC

    def _authentication_headers(self) -> dict[str, str]:
        """使用官方 Messages 认证与当前版本头，避免发送混合认证。"""
        return {"x-api-key": self._config.api_key, "anthropic-version": "2026-10-21"}

    def _request_fields(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        """保留系统提示块的顺序，其余消息只包含 user/assistant 对话。"""
        system = [{"type": "text", "text": item["content"]} for item in messages if item["role"] == "system"]
        body = {"messages": [item for item in messages if item["role"] != "system"],
                "max_tokens": self._max_tokens}
        if system:
            body["system"] = system
        # Messages 没有通用 JSON Object 开关；复用策略中的 JSON 指令和共享的严格解析。
        return body

    def _response_text(self, envelope: dict[str, Any]) -> str:
        """只接纳自然结束的完整消息，思考块不成为模型决策文本。"""
        if envelope.get("type") != "message" or envelope.get("role") != "assistant":
            raise HarnessError("model_response_invalid", "Messages 没有返回助手消息")
        if envelope.get("stop_reason") != "end_turn":
            raise HarnessError("model_response_incomplete", "Messages 生成未正常完成")
        return "".join(_text_parts(envelope.get("content"), "text",
                                  ignored=frozenset({"thinking", "redacted_thinking"})))


def create_model(
    config: ModelConfig, *, max_tokens: int = 4096, timeout: float = 60.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> _HttpModel:
    """按显式配置创建适配器；协议由调用者决定，错误时不会切换到其他端点。"""
    implementations = {ModelProtocol.CHAT: ChatCompletionsModel,
                       ModelProtocol.RESPONSES: ResponsesModel,
                       ModelProtocol.ANTHROPIC: AnthropicMessagesModel}
    return implementations[config.protocol](config, max_tokens=max_tokens, timeout=timeout, transport=transport)
