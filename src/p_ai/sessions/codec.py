"""有类型的会话内容编码；只重建宿主白名单数据类，不导入记录指定的代码。"""

import base64
from dataclasses import fields, is_dataclass
from enum import Enum
import math
import types
from typing import Any, Literal, Union, get_args, get_origin, get_type_hints

from p_ai.sessions.journal import SessionError, SessionJournal


class StateCodec:
    """大文本与数据类分别去重，重复前缀和历史不会在每个检查点全文重写。"""

    def __init__(self, journal: SessionJournal, classes: tuple[type, ...]) -> None:
        """可恢复类型由源码固定；存储文件只能选择已注册的数据结构。"""
        self.journal = journal
        self.classes = {cls.__name__: cls for cls in classes}
        self.nodes = 0
        self._immutable_cache: dict[str, Any] = {}

    def encode(self, value: Any) -> Any:
        """所有复合值带显式标签，用户 JSON 中的 ref/type 不会被误当作代码或引用。"""
        if isinstance(value, Enum):
            return {"enum": type(value).__name__, "value": value.value}
        if is_dataclass(value):
            data = {"type": type(value).__name__, "fields": {f.name: self.encode(getattr(value, f.name)) for f in fields(value)}}
            return {"ref": self.journal.put(data)}
        if isinstance(value, bytes):
            return {"ref": self.journal.put({"bytes": self.journal.bytes_value(value)})}
        if isinstance(value, str) and len(value) > 1024:
            return {"ref": self.journal.put({"text": value})}
        if isinstance(value, dict):
            return {"map": {key: self.encode(item) for key, item in value.items()}}
        for cls, name in ((list, "list"), (tuple, "tuple"), (frozenset, "set")):
            if isinstance(value, cls):
                sequence = sorted(value) if cls is frozenset else value
                return {name: [self.encode(item) for item in sequence]}
        if value is None or type(value) in (str, bool, int, float):
            return value
        raise SessionError("session_invalid", "会话包含不支持的宿主对象")

    def decode(self, value: Any, depth: int = 0) -> Any:
        """限制递归和展开规模，拒绝未知标签、缺失字段及类型混淆。"""
        self.nodes += 1
        if depth > 64 or self.nodes > 2_000_000:
            raise SessionError("session_corrupt", "会话引用展开超过上限")
        if value is None or type(value) in (str, bool, int, float):
            if type(value) is float and not math.isfinite(value):
                raise SessionError("session_corrupt", "会话包含非有限数值")
            return value
        if type(value) is not dict:
            raise SessionError("session_corrupt", "会话内容标签无效")
        if set(value) == {"ref"}:
            identifier = value["ref"]
            if type(identifier) is not str:
                raise SessionError("session_corrupt", "会话引用必须是内容标识")
            if identifier in self._immutable_cache:
                return self._immutable_cache[identifier]
            decoded = self.decode(self.journal.get(identifier), depth + 1)
            if immutable(decoded):
                self._immutable_cache[identifier] = decoded
            return decoded
        if set(value) == {"text"} and type(value["text"]) is str:
            return value["text"]
        if set(value) == {"bytes"} and type(value["bytes"]) is str:
            try:
                return base64.b64decode(value["bytes"], validate=True)
            except ValueError as exc:
                raise SessionError("session_corrupt", "会话输出编码无效") from exc
        if set(value) == {"enum", "value"} and type(value["enum"]) is str:
            cls = self.classes.get(value["enum"])
            if cls is not None and issubclass(cls, Enum):
                try:
                    return cls(value["value"])
                except ValueError as exc:
                    raise SessionError("session_corrupt", "会话枚举取值无效") from exc
        if set(value) == {"map"} and type(value["map"]) is dict:
            return {key: self.decode(item, depth + 1) for key, item in value["map"].items()}
        for name, cls in (("list", list), ("tuple", tuple), ("set", frozenset)):
            if set(value) == {name} and type(value[name]) is list:
                try:
                    return cls(self.decode(item, depth + 1) for item in value[name])
                except TypeError as exc:
                    raise SessionError("session_corrupt", "会话集合包含无效元素") from exc
        if set(value) == {"type", "fields"} and type(value["type"]) is str and type(value["fields"]) is dict:
            cls = self.classes.get(value["type"])
            if cls is not None and is_dataclass(cls) and set(value["fields"]) == {f.name for f in fields(cls)}:
                data = {key: self.decode(item, depth + 1) for key, item in value["fields"].items()}
                if all(matches(data[key], hint) for key, hint in get_type_hints(cls).items()):
                    try:
                        return cls(**data)
                    except (ValueError, TypeError) as exc:
                        raise SessionError("session_corrupt", "会话对象不满足运行边界") from exc
        raise SessionError("session_corrupt", "会话包含未知类型、字段或错误的值类型")


def matches(value: Any, hint: Any) -> bool:
    """验证数据类注解；bool 不冒充 int，Literal 表达续跑阶段的封闭集合。"""
    if hint is Any:
        return True
    origin, args = get_origin(hint), get_args(hint)
    if origin in (Union, types.UnionType):
        return any(matches(value, item) for item in args)
    if origin is Literal:
        return any(type(value) is type(item) and value == item for item in args)
    if origin in (list, tuple, frozenset):
        return type(value) is origin and all(matches(item, args[0]) for item in value)
    if origin is dict:
        return type(value) is dict and all(matches(k, args[0]) and matches(v, args[1]) for k, v in value.items())
    if hint is float:
        try:
            return type(value) in (float, int) and math.isfinite(value)
        except OverflowError:
            return False
    return type(value) is hint


def immutable(value: Any) -> bool:
    """缓存只读文本、用量和消息，避免每次历史请求复制同一前缀造成内存放大。"""
    if value is None or isinstance(value, (str, bytes, bool, int, float, Enum)):
        return True
    if isinstance(value, (tuple, frozenset)):
        return all(immutable(item) for item in value)
    if is_dataclass(value) and value.__dataclass_params__.frozen:
        return all(immutable(getattr(value, field.name)) for field in fields(value))
    return False
