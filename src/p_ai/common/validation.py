"""统一有界 JSON 与 schema 校验，供模型协议、工具边界和状态快照使用。"""

from itertools import islice
import json
import math
import re
from typing import Any

from jsonschema import Draft202012Validator


class HarnessError(Exception):
    """携带可公开的错误代码；消息不得拼接外部响应、参数或凭据。"""

    def __init__(self, code: str, message: str) -> None:
        """保存供运行状态和调用者使用的稳定失败原因。"""
        super().__init__(message)
        self.code = code


class ProtocolError(HarnessError):
    """模型或工具边界上的数据不符合声明协议。"""


class SchemaMismatch(ProtocolError):
    """数据不符合 schema；violations 只含违规位置、规则和 schema 侧约束，可以反馈给模型纠正。"""

    def __init__(self, message: str, violations: list[dict[str, Any]]) -> None:
        """错误代码固定为 schema_mismatch，原有按代码或 ProtocolError 处理的调用方不受影响。"""
        super().__init__("schema_mismatch", message)
        self.violations = violations


def bounded_text(value: Any, label: str, limit: int, *, empty: bool = False) -> str:
    """校验文本类型和 UTF-8 字节数，保留原始内容且不泄露非法值。"""
    if type(value) is not str or (not empty and not value.strip()):
        raise ProtocolError("invalid_text", f"{label}必须是有效文本")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError as exc:
        raise ProtocolError("invalid_text", f"{label}不是有效 UTF-8 文本") from exc
    if size > limit:
        raise ProtocolError("text_too_large", f"{label}超过长度限制")
    return value


def json_snapshot(value: Any, limit: int = 65_536) -> Any:
    """拒绝非 JSON 对象、深层结构及非有限数，返回没有外部别名的快照。"""
    nodes = 0

    def visit(item: Any, depth: int) -> None:
        """先检查结构，避免序列化任意对象或无限嵌套。"""
        nonlocal nodes
        nodes += 1
        if depth > 20 or nodes > 20_000:
            raise ProtocolError("json_too_complex", "JSON 结构超过限制")
        if item is None or type(item) in (bool, int):
            return
        if type(item) is float and math.isfinite(item):
            return
        if type(item) is str:
            bounded_text(item, "JSON 字符串", limit, empty=True)
            return
        if type(item) is list:
            for child in item:
                visit(child, depth + 1)
            return
        if type(item) is dict and all(type(key) is str for key in item):
            for key, child in item.items():
                visit(key, depth + 1)
                visit(child, depth + 1)
            return
        raise ProtocolError("invalid_json_value", "数据必须由有限的 JSON 值组成")

    visit(value, 0)
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (ValueError, OverflowError) as exc:
        raise ProtocolError("invalid_json_value", "数据无法表示为 JSON") from exc
    bounded_text(encoded, "JSON 数据", limit)
    return json.loads(encoded)


def _strict_load(text: str, limit: int) -> Any:
    """严格解析 JSON 文本，拒绝重复键、NaN、代码围栏和损坏的响应；不判断顶层形状。"""
    bounded_text(text, "JSON 响应", limit)

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        """保留 JSON 键唯一性，避免不同解析器采用不同值。"""
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ProtocolError("duplicate_json_key", "JSON 对象含重复字段")
            result[key] = value
        return result

    def constant(_: str) -> None:
        """禁止 Python JSON 解码器默认接受的非有限常量。"""
        raise ProtocolError("invalid_json_value", "JSON 不允许非有限常量")

    try:
        return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, RecursionError) as exc:
        raise ProtocolError("invalid_json", "响应不是完整有效的 JSON") from exc


def json_value(text: str, limit: int = 65_536) -> Any:
    """严格读取任意 JSON 值；顶层形状是否合乎要求由调用方按自己的 schema 判断。"""
    return json_snapshot(_strict_load(text, limit), limit)


def json_object(text: str, limit: int = 65_536) -> dict[str, Any]:
    """严格读取 JSON 对象，拒绝重复键、NaN、代码围栏、损坏的响应和顶层非对象。"""
    value = _strict_load(text, limit)
    if type(value) is not dict:
        raise ProtocolError("invalid_json", "响应必须是 JSON 对象")
    return json_snapshot(value, limit)


def violation(error) -> dict[str, Any]:
    """把一条校验错误转成有界说明：位置、规则与 schema 侧约束；被校验数据只出现字段名，不出现值。"""
    item: dict[str, Any] = {"path": error.json_path[:200], "rule": error.validator or "schema"}
    expected = error.validator_value
    if error.validator == "additionalProperties" and type(error.instance) is dict:
        known, patterns = error.schema.get("properties", {}), error.schema.get("patternProperties", {})
        item["unexpected"] = [key[:64] for key in error.instance
                              if key not in known and not any(re.search(pattern, key) for pattern in patterns)][:8]
    elif error.validator == "required" and type(error.instance) is dict:
        item["missing"] = [name[:64] for name in expected if name not in error.instance][:8]
    elif (type(expected) in (str, int, float, bool) or type(expected) is list
          and all(type(entry) in (str, int, float, bool, type(None)) for entry in expected)):
        # 只回显标量或标量列表形式的约束（type、enum、minimum、pattern 等）；嵌套子 schema 不展开。
        if len(json.dumps(expected, ensure_ascii=False)) <= 512:
            item["expected"] = expected
    return item


def validate_schema(value: Any, schema: dict[str, Any], label: str) -> None:
    """以同一份公开 schema 校验数据；错误消息保持固定，违规说明不携带被校验的原始值。"""
    found: list[dict[str, Any]] = []
    for error in islice(Draft202012Validator(schema).iter_errors(value), 8):
        item = violation(error)
        if item not in found:
            found.append(item)
    if found:
        raise SchemaMismatch(f"{label}不符合声明的 schema", found)


def object_schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    """构造拒绝未知字段的对象 schema，供策略和工具共同使用。"""
    return {"type": "object", "properties": properties,
            "required": required, "additionalProperties": False}
