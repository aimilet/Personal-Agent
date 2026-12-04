"""在单个工作区内协调读写调用，允许宿主登记的只读调用共享并行窗口。"""

import asyncio
from contextlib import asynccontextmanager


class ExecutionGate:
    """写者独占，读者共享；运行中的命令另由进程任务表延续独占效果。"""

    def __init__(self):
        """锁协调绑定的会话或代理树，不能对外部编辑器承诺文件系统事务。"""
        self.condition = asyncio.Condition()
        self.readers = 0
        self.writer = False

    @asynccontextmanager
    async def acquire(self, shared):
        """等待时可取消，释放时通知后续调用；编排 wrapper 不持有此锁。"""
        async with self.condition:
            await self.condition.wait_for(lambda: not self.writer and (shared or self.readers == 0))
            if shared:
                self.readers += 1
            else:
                self.writer = True
        try:
            yield
        finally:
            async with self.condition:
                if shared:
                    self.readers -= 1
                else:
                    self.writer = False
                self.condition.notify_all()
