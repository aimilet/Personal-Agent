"""应用到独立图进程的有界管道；固定 Python 入口、请求身份和协议，不把第三方依赖加载进宿主。"""

import asyncio
from contextlib import ExitStack
import os
from pathlib import Path

from p_ai.app.storage import directory, open_file
from p_ai.common.validation import HarnessError, json_object
from personal_assistant.config import checked_path
from personal_assistant.contracts import encode
from personal_assistant.memory.graph_contracts import identifier

MAX_WIRE_BYTES = 1048576


class GraphGateway:
    """一个宿主持有一个图子进程；失败不自动重发可能已经写入的操作。"""

    def __init__(self, python: Path, config: Path, log_directory: Path):
        """执行程序和配置均由可信宿主给定，模型参数不能改变它们。"""
        self.python = checked_path(str(python))
        self.config = checked_path(str(config))
        self.log_directory = checked_path(str(log_directory))
        self.process = None
        self.lock = asyncio.Lock()
        self.stack = ExitStack()

    async def open(self):
        """以参数数组启动已安装的图模块，stderr 只写入私有日志。"""
        if self.process is not None:
            return self
        parent = self.stack.enter_context(directory(self.log_directory, create=True, private=True))
        stderr = self.stack.enter_context(open_file(parent, "graph-worker.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND))
        try:
            self.process = await asyncio.create_subprocess_exec(str(self.python), "-m", "assistant_graph",
                "--config", str(self.config), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=stderr, limit=MAX_WIRE_BYTES + 1)
        except BaseException:
            self.stack.close()
            raise
        return self

    async def request(self, request_id: str, method: str, params: dict) -> dict:
        """完整响应才提交回执；中断时关闭本进程，下一次由图账本报告未知效果。"""
        identifier(request_id, "图请求标识")
        if type(method) is not str or method not in {"status", "index", "search", "source_view", "forget", "rebuild"} or type(params) is not dict:
            raise HarnessError("graph_protocol", "图网关命令或参数无效")
        body = encode({"version": 1, "id": request_id, "method": method, "params": params}).encode("utf-8")
        if len(body) > MAX_WIRE_BYTES:
            raise HarnessError("graph_protocol_limit", "图请求超过协议长度")
        async with self.lock:
            await self.open()
            try:
                self.process.stdin.write(body + b"\n")
                await self.process.stdin.drain()
                line = await asyncio.wait_for(self.process.stdout.readline(), timeout=960)
                if not line or len(line) > MAX_WIRE_BYTES or not line.endswith(b"\n"):
                    raise HarnessError("graph_worker_stopped", "图工作进程没有返回完整响应")
                value = json_object(line.decode("utf-8"), limit=MAX_WIRE_BYTES)
                if (type(value.get("version")) is not int or value.get("version") != 1
                        or value.get("id") != request_id or type(value.get("ok")) is not bool
                        or set(value) != {"version", "id", "ok", "result" if value.get("ok") else "error"}):
                    raise HarnessError("graph_protocol", "图响应身份或格式不匹配")
                if not value["ok"]:
                    error = value["error"]
                    if type(error) is not dict or set(error) != {"code", "restart"} or type(error["restart"]) is not bool:
                        raise HarnessError("graph_protocol", "图错误响应格式无效")
                    identifier(error["code"], "图错误码")
                    if error["restart"]:
                        await self.close()
            except (OSError, ValueError, UnicodeError, TimeoutError, asyncio.CancelledError, HarnessError):
                await self.close()
                raise
        if not value["ok"]:
            error = value["error"]
            raise HarnessError(error["code"], "图进程拒绝本次操作，详见私有状态和日志")
        if type(value["result"]) is not dict:
            raise HarnessError("graph_protocol", "图结果必须为对象")
        return value["result"]

    async def close(self):
        """先结束输入并等待退出，超时仅终止本宿主创建的子进程，不清理数据目录。"""
        process, self.process = self.process, None
        try:
            if process is not None and process.returncode is None:
                process.stdin.close()
                try:
                    await asyncio.wait_for(process.wait(), 5)
                except TimeoutError:
                    process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), 5)
                    except TimeoutError:
                        process.kill()
                        await process.wait()
        finally:
            self.stack.close()
