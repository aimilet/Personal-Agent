"""提供基本事件记录接口；默认只记录运行元数据，不导出提示词、参数和结果正文。"""

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class Event:
    """单次运行中有序的事件；data 由 Loop 构造为非敏感元数据。"""

    run_id: str
    sequence: int
    kind: str
    data: dict[str, Any]


class EventSink(Protocol):
    """事件消费者应同步完成记录，失败由调用方获知。"""

    def emit(self, event: Event) -> None:
        """接收一条运行事件。"""
        ...


class MemoryEventSink:
    """在内存保留单个 Loop 的事件，用于测试与应用侧订阅。"""

    def __init__(self) -> None:
        """创建仅属于当前消费者的事件列表。"""
        self.events: list[Event] = []

    def emit(self, event: Event) -> None:
        """追加事件而不输出模型或工具正文。"""
        self.events.append(event)
