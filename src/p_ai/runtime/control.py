"""定义宿主主动停止信号，供循环与分阶段执行模块共享。"""

from p_ai.runtime.types import RunStatus


class StopRun(Exception):
    """预算或取消是明确运行状态，不能被模型当作普通工具错误忽略。"""

    def __init__(self, status: RunStatus, code: str, reason: str) -> None:
        """携带受控停止的状态与安全说明。"""
        super().__init__(reason)
        self.status, self.code = status, code
