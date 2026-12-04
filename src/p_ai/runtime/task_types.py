"""定义工具任务的预算与可持久化事实；进程、协程和终端描述符只留在运行时。"""

from dataclasses import dataclass, field
from typing import Any

from p_ai.runtime.types import Observation


@dataclass(frozen=True)
class ToolRuntimeLimits:
    """宿主控制任务数量与执行期限，模型不能用轮询扩大这些额度。"""
    max_processes: int = 4
    max_parallel: int = 4
    max_calls: int = 256
    max_jobs: int = 128
    command_timeout_ms: int = 120_000
    script_enabled: bool = False
    node_path: str = "/usr/bin/node"

    def __post_init__(self) -> None:
        """所有配置使用封闭类型和有限上限，解释器必须是宿主指定的系统绝对路径。"""
        bounds = {"max_processes": (1, 16), "max_parallel": (1, 16), "max_calls": (1, 4096),
                  "max_jobs": (1, 256), "command_timeout_ms": (100, 86_400_000)}
        for name, (low, high) in bounds.items():
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{name} 的取值超出允许范围")
        if (type(self.script_enabled) is not bool or type(self.node_path) is not str
                or not self.node_path.startswith("/usr/") or len(self.node_path) > 512
                or any(ord(char) < 32 for char in self.node_path)):
            raise ValueError("脚本设置无效；node_path 必须是 /usr 下的解释器绝对路径")


@dataclass
class TaskRecords:
    """单个会话的子调用、后台终态和问题；保存的数据本身不能授予执行权限。"""
    jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    calls: dict[str, dict[str, Any]] = field(default_factory=dict)
    questions: dict[str, dict[str, Any]] = field(default_factory=dict)
    patches: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    observations: list[Observation] = field(default_factory=list)
    call_count: int = 0
