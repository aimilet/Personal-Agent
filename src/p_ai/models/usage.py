"""归一化三种协议的 token 用量；模型适配器解析，Loop 汇总，缺失计数保持未知。"""

from dataclasses import asdict, dataclass
from typing import Any, Iterable

from p_ai.models.config import ModelProtocol
from p_ai.common.validation import HarnessError


@dataclass(frozen=True)
class TokenUsage:
    """input_tokens 统一包含缓存读取和写入，输出包含服务端计入的推理 token。"""

    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None

    def __post_init__(self) -> None:
        """拒绝负数、布尔值、失真范围和大于输入总量的缓存计数。"""
        for value in asdict(self).values():
            if value is not None and (type(value) is not int or not 0 <= value <= 1_000_000_000):
                raise HarnessError("model_usage_invalid", "模型用量必须是范围内的非负整数或未知值")
        if self.input_tokens is not None:
            cached = (self.cache_read_tokens or 0) + (self.cache_write_tokens or 0)
            if cached > self.input_tokens:
                raise HarnessError("model_usage_invalid", "模型缓存用量超过输入总量")


def parse_usage(envelope: dict[str, Any], protocol: ModelProtocol) -> TokenUsage:
    """仅解析公开用量字段，不记录原始响应；有冲突的计数不能静默合并。"""
    raw = envelope.get("usage")
    if raw is None:
        return TokenUsage()
    if type(raw) is not dict:
        raise HarnessError("model_usage_invalid", "模型 usage 字段必须是对象")

    def count(container: dict[str, Any], key: str) -> int | None:
        """计数缺失不等于零，任何实际提供的数值都必须经过类型校验。"""
        value = container.get(key)
        if value is not None and (type(value) is not int or not 0 <= value <= 1_000_000_000):
            raise HarnessError("model_usage_invalid", "模型用量字段无效")
        return value

    def details(key: str) -> dict[str, Any]:
        """兼容协议允许省略或返回 null 的统计分组，不接受其他类型。"""
        value = raw.get(key)
        if value is None:
            return {}
        if type(value) is not dict:
            raise HarnessError("model_usage_invalid", "模型用量明细必须是对象")
        return value

    if protocol == ModelProtocol.ANTHROPIC:
        uncached = count(raw, "input_tokens")
        read = count(raw, "cache_read_input_tokens")
        write = count(raw, "cache_creation_input_tokens")
        # Messages 的 input_tokens 不含缓存部分，缺任一分量就不能声称知道总输入。
        total = None if any(value is None for value in (uncached, read, write)) else uncached + read + write
        return TokenUsage(total, count(raw, "output_tokens"), read, write)
    if protocol == ModelProtocol.RESPONSES:
        detail = details("input_tokens_details")
        return TokenUsage(count(raw, "input_tokens"), count(raw, "output_tokens"),
                          count(detail, "cached_tokens"), count(detail, "cache_write_tokens"))
    detail = details("prompt_tokens_details")
    read = count(detail, "cached_tokens")
    deepseek_read = count(raw, "prompt_cache_hit_tokens")
    if read is not None and deepseek_read is not None and read != deepseek_read:
        raise HarnessError("model_usage_invalid", "模型返回的缓存读取计数互相矛盾")
    read = read if read is not None else deepseek_read
    total, miss = count(raw, "prompt_tokens"), count(raw, "prompt_cache_miss_tokens")
    if read is not None and miss is not None:
        if total is not None and total != read + miss:
            raise HarnessError("model_usage_invalid", "模型返回的输入总量与缓存分量不一致")
        total = read + miss
    return TokenUsage(total, count(raw, "completion_tokens"), read, count(detail, "cache_write_tokens"))


def summarize_usage(usages: Iterable[TokenUsage]) -> dict[str, Any]:
    """按实际报告的 token 加权汇总，并公开覆盖次数，避免把未知调用当成免费或零命中。"""
    values = list(usages)
    result: dict[str, Any] = {"calls": len(values)}
    for field in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
        known = [getattr(usage, field) for usage in values if getattr(usage, field) is not None]
        result[field] = sum(known) if known else None
        result[field + "_reported_calls"] = len(known)
    comparable = [usage for usage in values if usage.input_tokens is not None and usage.cache_read_tokens is not None]
    denominator = sum(usage.input_tokens for usage in comparable)
    result["cache_ratio_reported_calls"] = len(comparable)
    result["cache_read_ratio"] = (sum(usage.cache_read_tokens for usage in comparable) / denominator
                                  if denominator else None)
    return result
