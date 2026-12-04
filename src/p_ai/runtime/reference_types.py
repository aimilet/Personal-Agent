"""通用参考资料的版本、来源及有界内容契约；runtime/references 控制更新，context 负责装配。

这些类型只描述宿主提供的数据，不包含数据库、图框架、权限或可执行对象。
"""

from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
import json
import re
from typing import Literal

from p_ai.common.validation import HarnessError, bounded_text, json_snapshot

LAYERS = ("short_term", "long_term", "external")
MAX_REFERENCE_BYTES = 262_144
MAX_INPUT_VERSION = 1_000_000_000


def reference_id(value: str) -> str:
    """引用只是不透明身份，不是可执行路径；拒绝控制字符和无限长度。"""
    if type(value) is not str or re.fullmatch(r"[A-Za-z0-9_.:/-]{1,256}", value) is None:
        raise HarnessError("invalid_reference", "参考资料身份须为有界的不透明标识")
    return value


def reference_time(value: str) -> str:
    """资料时间必须含时区，统一为 UTC；版本顺序由 revision 决定。"""
    bounded_text(value, "参考资料时间", 64)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None or "T" not in value:
            raise ValueError("缺少时区或日期时间分隔")
        return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except ValueError:
        raise HarnessError("invalid_reference_time", "参考资料时间须为含时区的 ISO 8601 日期时间") from None


@dataclass(frozen=True)
class ReferenceItem:
    """一条材料携带对象版本、原始来源与信任类别；正文和补读句柄都不能授予权限。"""

    id: str
    layer: Literal["short_term", "long_term", "external"]
    source_id: str
    version: int
    text: str
    trust: Literal["user", "derived", "external"] = "derived"
    read_handle: str | None = None
    valid_until: str | None = None
    replaces: tuple[str, ...] = ()
    path: tuple[str, ...] = ()
    recorded_at: str | None = None
    historical: bool = False

    def __post_init__(self):
        """验证字段后冻结序列；不接受任意类型或未指明来源的材料。"""
        reference_id(self.id)
        reference_id(self.source_id)
        if (type(self.layer) is not str or self.layer not in LAYERS
                or type(self.trust) is not str or self.trust not in ("user", "derived", "external")
                or type(self.version) is not int or not 1 <= self.version <= MAX_INPUT_VERSION):
            raise HarnessError("invalid_reference", "资料层次、信任类别或对象版本无效")
        bounded_text(self.text, "参考正文", 32_768, empty=True)
        if self.read_handle is not None:
            reference_id(self.read_handle)
        if not self.text and self.read_handle is None:
            raise HarnessError("invalid_reference", "参考条目必须提供正文或受控补读句柄")
        if self.valid_until is not None:
            object.__setattr__(self, "valid_until", reference_time(self.valid_until))
        if self.recorded_at is not None:
            object.__setattr__(self, "recorded_at", reference_time(self.recorded_at))
        if type(self.historical) is not bool:
            raise HarnessError("invalid_reference", "历史材料标记必须是布尔值")
        for name, limit in (("replaces", 32), ("path", 8)):
            value = getattr(self, name)
            if type(value) not in (tuple, list) or len(value) > limit:
                raise HarnessError("invalid_reference", "资料关联或撤回列表超过上限")
            for item in value:
                reference_id(item)
            object.__setattr__(self, name, tuple(value))


@dataclass(frozen=True)
class ReferenceContext:
    """一个工作或用户轮次采用的资料快照；图修订为 None 明确表示未使用图投影。"""

    revision: int
    captured_at: str
    items: tuple[ReferenceItem, ...] = ()
    graph_revision: int | None = None
    omitted: dict[str, int] = field(default_factory=dict)
    withdrawn: tuple[str, ...] = ()

    def __post_init__(self):
        """限制条目、撤回及总字节，缺失和省略不能被解释为事实不存在。"""
        if type(self.revision) is not int or not 1 <= self.revision <= MAX_INPUT_VERSION:
            raise HarnessError("invalid_reference_revision", "参考资料修订必须是有界正整数")
        if self.graph_revision is not None and (type(self.graph_revision) is not int or not 0 <= self.graph_revision <= MAX_INPUT_VERSION):
            raise HarnessError("invalid_reference_revision", "图投影修订必须是有界非负整数或 None")
        object.__setattr__(self, "captured_at", reference_time(self.captured_at))
        if type(self.items) not in (tuple, list) or len(self.items) > 64 or any(type(item) is not ReferenceItem for item in self.items):
            raise HarnessError("invalid_reference", "参考包最多包含 64 个标准条目")
        if len({item.id for item in self.items}) != len(self.items):
            raise HarnessError("invalid_reference", "参考条目身份不能重复")
        object.__setattr__(self, "items", tuple(self.items))
        if (type(self.omitted) is not dict or not set(self.omitted).issubset(LAYERS)
                or any(type(value) is not int or not 0 <= value <= MAX_INPUT_VERSION for value in self.omitted.values())):
            raise HarnessError("invalid_reference", "省略统计须按资料层次记录有界非负数量")
        object.__setattr__(self, "omitted", dict(self.omitted))
        if type(self.withdrawn) not in (tuple, list) or len(self.withdrawn) > 64:
            raise HarnessError("invalid_reference", "撤回列表超过上限")
        for item in self.withdrawn:
            reference_id(item)
        if set(self.withdrawn) & {item.id for item in self.items}:
            raise HarnessError("invalid_reference", "已撤回的条目不能同时出现在当前资料中")
        object.__setattr__(self, "withdrawn", tuple(dict.fromkeys(self.withdrawn)))
        json_snapshot(self.to_dict(), MAX_REFERENCE_BYTES)

    def to_dict(self) -> dict:
        """转换为标准 JSON 容器，避免不可变 tuple 被当成外部 JSON 数组直接校验。"""
        return json.loads(json.dumps(asdict(self), ensure_ascii=False, allow_nan=False))

    @classmethod
    def from_dict(cls, value: dict):
        """显式解析持久 JSON，未知字段拒绝；不动态导入数据指定的类型。"""
        value = json_snapshot(value, MAX_REFERENCE_BYTES)
        if type(value) is not dict or not set(value).issubset({item.name for item in fields(cls)}):
            raise HarnessError("invalid_reference", "参考包字段无效")
        try:
            value["items"] = tuple(ReferenceItem(**item) for item in value.get("items", []))
            return cls(**value)
        except (TypeError, KeyError) as exc:
            raise HarnessError("invalid_reference", "参考包缺少字段或条目类型无效") from exc


def copy_reference(value: ReferenceContext | None) -> ReferenceContext | None:
    """宿主传入对象不能在提交后从外部修改正在执行的快照。"""
    if value is None:
        return None
    if type(value) is not ReferenceContext:
        raise TypeError("reference_context 需要 ReferenceContext")
    return ReferenceContext.from_dict(value.to_dict())
