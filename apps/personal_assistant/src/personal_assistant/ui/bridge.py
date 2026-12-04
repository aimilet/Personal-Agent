"""Tk 主线程与异步 IPC 的桥接；工作线程只投递结果，所有控件更新由主线程消费队列。"""

import asyncio
import hashlib
import json
import logging
import queue
import threading
from uuid import uuid4

from p_ai.common.validation import HarnessError, json_snapshot
from personal_assistant.host_lifecycle import ensure_service
from personal_assistant.ipc import Client, request_id

LOGGER = logging.getLogger(__name__)


class Bridge:
    """一个窗口只拥有通信线程；关闭窗口取消监听，不向后台宿主发送退出命令。"""

    def __init__(self, root, *, no_model=False, instance=None):
        """有界队列和请求上限避免窗口积压；重连只重做只读握手与订阅。"""
        self.root, self.no_model = root, no_model
        self.events = queue.Queue(maxsize=128)
        self.loop = asyncio.new_event_loop()
        self.client = Client(root)
        self.client.instance = instance
        self.closed = False
        self.pending, self.callbacks = {}, {}
        self.thread = threading.Thread(target=self.loop.run_forever, name="assistant-desktop-ipc", daemon=True)
        self.thread.start()
        self.listener = asyncio.run_coroutine_threadsafe(self.listen(), self.loop)

    def put(self, item):
        """回执不能丢弃；主线程短时繁忙时在事件循环外等待队列空位。"""
        if not self.closed:
            self.events.put_nowait(item)

    async def post(self, item):
        """只等待有限队列容量，不在 Tk 线程或模型线程调用控件。"""
        while not self.closed:
            try:
                self.put(item)
                return
            except queue.Full:
                await asyncio.sleep(0.05)

    async def listen(self):
        """只读订阅在断线后重连；用户关闭宿主后不会被旧窗口自动重新启动。"""
        delay, last_error = 0.5, None
        while not self.closed:
            try:
                info = await self.client.connect()
                await self.post(("connected", info))
                instance, after = info["instance"], info["revision"]
                delay, last_error = 0.5, None
                while not self.closed:
                    value = await self.client.watch(instance, after)
                    if (instance, after) != (value["instance"], value["revision"]):
                        await self.post(("changed", value))
                    instance, after = value["instance"], value["revision"]
                    if value["stopping"]:
                        break
            except HarnessError as exc:
                if last_error != exc.code:
                    await self.post(("disconnected", str(exc)))
                    last_error = exc.code
            await asyncio.sleep(delay)
            delay = min(5, delay * 2)

    def request(self, method, params, callback, *, mutation=False, restart=False):
        """相同失败操作保留请求身份供用户手动重试，不因回执丢失重新生成业务动作。"""
        if self.closed or len(self.callbacks) >= 64:
            raise HarnessError("desktop_busy", "窗口正在处理其他操作，请稍后再试")
        params = json_snapshot(params, 32768)
        key = hashlib.sha256(json.dumps([method, params], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        identity = self.pending.setdefault(key, request_id()) if mutation else request_id()
        token = uuid4().hex
        self.callbacks[token] = (callback, key if mutation else None)

        async def execute():
            """结果与异常都携带原回调身份，迟到回执不能写到另一项界面操作上。"""
            try:
                if restart:
                    _, result = await ensure_service(self.root, no_model=self.no_model)
                    self.client.instance = result["instance"]
                else:
                    result = await self.client.call(method, params, identity=identity)
                await self.post(("result", token, result, None))
            except HarnessError as exc:
                await self.post(("result", token, None, exc))
            except Exception as exc:
                LOGGER.error("desktop.request_failed type=%s", type(exc).__name__)
                await self.post(("result", token, None, HarnessError("desktop_request_failed", "请求未能完成，请刷新当前状态")))

        asyncio.run_coroutine_threadsafe(execute(), self.loop)

    def result(self, item):
        """仅由 Tk 主线程调用；成功后释放重试身份，失败时保留它。"""
        _, token, value, error = item
        callback, key = self.callbacks.pop(token)
        if error is None and key is not None:
            self.pending.pop(key, None)
        callback(value, error)

    def close(self):
        """回收本窗口通信线程和 socket；已发送到宿主的操作按持久记录继续。"""
        self.closed = True

        async def stop():
            """取消本线程中的监听和等待，等待每个客户端关闭自己的连接。"""
            tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        try:
            asyncio.run_coroutine_threadsafe(stop(), self.loop).result(timeout=5)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=5)
            if not self.thread.is_alive():
                self.loop.close()
            self.callbacks.clear()
