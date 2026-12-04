"""封装 Linux PTY 的异步读写；进程管理器持有主端，目标进程只收到独立从端。"""

import asyncio
import errno
import os
import pty


class Pty:
    """不读取 Harness 的终端；主端的 EIO 作为从端全部关闭后的正常 EOF。"""

    def __init__(self) -> None:
        """创建非阻塞主端，注册的 reader/writer 都随对象关闭移除。"""
        self.master, self.slave = pty.openpty()
        os.set_blocking(self.master, False)
        self.waiters = set()

    async def _ready(self, *, write: bool = False) -> None:
        """等待文件描述符就绪，取消不会留下事件循环回调。"""
        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        descriptor = self.master
        if descriptor < 0:
            raise OSError(errno.EBADF, "PTY 已关闭")
        self.waiters.add(ready)
        def wake():
            """同一轮事件可能重复通知，future 只完成一次。"""
            if not ready.done():
                ready.set_result(None)
        add = loop.add_writer if write else loop.add_reader
        remove = loop.remove_writer if write else loop.remove_reader
        add(descriptor, wake)
        try:
            await ready
        finally:
            remove(descriptor)
            self.waiters.discard(ready)

    async def read(self, size: int = 8192) -> bytes:
        """读取合并后的终端输出，不伪造 stdout/stderr 的区分。"""
        while True:
            try:
                return os.read(self.master, size)
            except BlockingIOError:
                await self._ready()
            except OSError as exc:
                if exc.errno == errno.EIO:
                    return b""
                raise

    async def write(self, data: bytes) -> None:
        """处理短写和背压；PIPE 输入与控制信号由上层分别处理。"""
        offset = 0
        while offset < len(data):
            try:
                offset += os.write(self.master, data[offset:])
            except BlockingIOError:
                await self._ready(write=True)

    def close_slave(self) -> None:
        """父进程关闭从端，否则子进程退出后读端永远收不到 EOF。"""
        if self.slave >= 0:
            os.close(self.slave)
            self.slave = -1

    def close(self) -> None:
        """读写协程收敛后回收两端。"""
        self.close_slave()
        if self.master >= 0:
            loop = asyncio.get_running_loop()
            for waiter in self.waiters:
                if not waiter.done():
                    waiter.set_exception(OSError(errno.EBADF, "PTY 已关闭"))
            loop.remove_reader(self.master)
            loop.remove_writer(self.master)
            os.close(self.master)
            self.master = -1
