"""单实例助理宿主；独占 Application 与数据库，为终端和窗口提供经过验证的本地命令及变化订阅。"""

import asyncio
from contextlib import ExitStack
import errno
import logging
import os
import signal
import socket
import sqlite3
import stat

from p_ai.common.validation import HarnessError
from personal_assistant.contracts import identifier, new_id
from personal_assistant.host_api import READ_ONLY, dispatch, validate_request
from personal_assistant.ipc import (VERSION, REQUEST_LIMIT, RESPONSE_LIMIT, SOCKET_NAME, check_peer,
                                   read_frame, write_frame, socket_directory, socket_address, socket_identity)

LOGGER = logging.getLogger(__name__)


class Host:
    """宿主拥有应用生命周期；关闭客户端不会停止它，shutdown 在应用退出完成后才返回确认。"""

    def __init__(self, app):
        """代次与通知游标只用于视图，不代替数据库中的业务版本、委托或事件身份。"""
        self.app, self.instance = app, new_id("host")
        self.revision = 0
        self.stop, self.changed, self.closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.stopping, self.close_failed = False, False
        self.server, self.identity = None, None
        self.clients = {}
        self.stack = ExitStack()

    def notify(self):
        """成功提交后唤醒全部等待者；只广播游标，个人正文仍按当前视图查询。"""
        self.revision += 1
        self.changed.set()

    async def __aenter__(self):
        """先取得数据库独占权再处理遗留 socket，不能抢走另一个活动宿主的端点。"""
        await self.app.__aenter__()
        try:
            self.descriptor = self.stack.enter_context(socket_directory(self.app.root))
            address = socket_address(self.descriptor)
            try:
                previous = socket_identity(self.descriptor)
            except FileNotFoundError:
                previous = None
            if previous is not None:
                try:
                    async with asyncio.timeout(1):
                        _, writer = await asyncio.open_unix_connection(address)
                except OSError as exc:
                    if exc.errno not in (errno.ECONNREFUSED, errno.ENOENT):
                        raise
                    if socket_identity(self.descriptor) == previous:
                        os.unlink(SOCKET_NAME, dir_fd=self.descriptor)
                else:
                    writer.close()
                    await writer.wait_closed()
                    raise HarnessError("host_already_running", "该端点仍有活动服务，未替换它")
            channel = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                channel.bind(address)
                os.chmod(SOCKET_NAME, 0o600, dir_fd=self.descriptor, follow_symlinks=False)
                self.identity = socket_identity(self.descriptor)
                channel.setblocking(False)
                self.server = await asyncio.start_unix_server(self.connected, sock=channel, limit=65536, backlog=32)
            except BaseException:
                channel.close()
                raise
            self.app.db.on_commit = self.notify
            LOGGER.info("host.started instance=%s", self.instance)
            return self
        except BaseException:
            try:
                self._remove_endpoint()
            finally:
                self.stack.close()
                await self.app.__aexit__(None, None, None)
            raise

    def connected(self, reader, writer):
        """连接数有硬上限；同 UID 校验发生在读取任何业务命令之前。"""
        if len(self.clients) >= 32:
            writer.close()
            return
        task = asyncio.create_task(self.handle(reader, writer), name="assistant-host-request")
        self.clients[task] = "reading"
        def detached(done):
            """协程首次运行前被取消也须关闭传输，避免 Server.wait_closed 永远等待孤立连接。"""
            writer.close()
            self.clients.pop(done, None)
        task.add_done_callback(detached)

    async def handle(self, reader, writer):
        """每条连接只处理一个请求，异常回执不包含入参、令牌或内部异常文本。"""
        identity, method = "invalid", "reading"
        try:
            check_peer(writer)
            async with asyncio.timeout(5):
                packet = await read_frame(reader, REQUEST_LIMIT)
            identity = identifier(packet.get("id"))
            method, params = validate_request(packet)
            self.clients[asyncio.current_task()] = method
            if self.stopping:
                raise HarnessError("host_stopping", "助理宿主正在退出，请稍后重新连接")
            if method not in READ_ONLY and packet["instance"] != self.instance:
                raise HarnessError("host_changed", "宿主已经重启，请刷新当前状态后再操作")
            if method == "hello":
                result = {"instance": self.instance, "revision": self.revision, "pid": os.getpid(),
                    "model_enabled": self.app.model is not None, "jobs_enabled": self.app.jobs.enabled,
                    "timezone": self.app.settings.timezone, "data_dir": str(self.app.root),
                    "model_timeout": self.app.settings.model_timeout, "event_attempts": self.app.settings.event_attempts}
            elif method == "watch":
                result = await self.watch(params["instance"], params["after"])
            elif method == "shutdown":
                self.stopping = True
                self.stop.set()
                await self.closed.wait()
                if self.close_failed:
                    raise HarnessError("host_shutdown_failed", "宿主退出时遇到错误，请核对保存的状态")
                result = {"stopped": True, "instance": self.instance}
            else:
                result = await dispatch(self.app, method, params, identity)
                if method in {"settings_save", "settings_mcp_save", "settings_mcp_remove", "settings_mcp_authorize"}:
                    self.notify()  # 配置提交不写业务库，仍需唤醒其他窗口重读设置版本。
            await self.reply(writer, identity, result=result)
        except HarnessError as exc:
            LOGGER.debug("host.request_rejected method=%s code=%s", method, exc.code)
            await self.reply(writer, identity, error={"code": exc.code, "message": str(exc)})
        except (asyncio.IncompleteReadError, OSError, TimeoutError):
            LOGGER.debug("host.client_detached method=%s", method)
        except asyncio.CancelledError:
            LOGGER.debug("host.request_cancelled method=%s", method)
            raise
        except Exception as exc:
            LOGGER.error("host.request_failed method=%s type=%s", method, type(exc).__name__)
            if isinstance(exc, sqlite3.DatabaseError):
                self.stopping = self.close_failed = True
                self.stop.set()
            await self.reply(writer, identity, error={"code": "host_internal", "message": "宿主处理失败，已保留现有状态"})
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                writer.transport.abort()

    async def reply(self, writer, identity, *, result=None, error=None):
        """慢客户端只占有限发送时间；丢失回执不会回滚或重放已经提交的业务。"""
        packet = {"version": VERSION, "id": identity, "instance": self.instance, "revision": self.revision,
                  "ok": error is None, **({"result": result} if error is None else {"error": error})}
        try:
            async with asyncio.timeout(5):
                await write_frame(writer, packet, RESPONSE_LIMIT)
        except (OSError, TimeoutError):
            LOGGER.debug("host.reply_not_received id=%s", identity)

    async def watch(self, instance, after):
        """无变化时至多等待 20 秒；换代或提交立即返回，客户端仍须重读业务视图。"""
        if instance == self.instance and after == self.revision and not self.stopping:
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), 20)
            except TimeoutError:
                # 心跳用于发现宿主已退出，不伪造新的业务变化。
                return {"instance": self.instance, "revision": self.revision, "stopping": self.stopping}
        return {"instance": self.instance, "revision": self.revision, "stopping": self.stopping}

    async def __aexit__(self, exc_type, exc, traceback):
        """先停止接受新业务，再保存应用检查点，最后确认退出并移除本实例的端点。"""
        self.stopping = True
        if self.server is not None:
            self.server.close()  # 先停止接受连接，取消中的窗口重连不能进入后续清理名单之外。
        self.changed.set()
        try:
            pending = [task for task, method in self.clients.items() if method != "shutdown"]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            self.app.db.on_commit = None
            try:
                await self.app.__aexit__(exc_type, exc, traceback)
            except BaseException:
                self.close_failed = True
                raise
        finally:
            self.closed.set()
            remaining = list(self.clients)
            if remaining:
                done, pending = await asyncio.wait(remaining, timeout=5)
                for task in pending:
                    task.cancel()
                await asyncio.gather(*remaining, return_exceptions=True)
            if self.server is not None:
                await self.server.wait_closed()
            try:
                self._remove_endpoint()
            finally:
                self.stack.close()

    def _remove_endpoint(self):
        """只删除本实例创建的 socket inode；其他文件或被替换的端点一律保留。"""
        if self.identity is None:
            return
        try:
            current = os.stat(SOCKET_NAME, dir_fd=self.descriptor, follow_symlinks=False)
            if ((current.st_dev, current.st_ino) == self.identity and stat.S_ISSOCK(current.st_mode)
                    and current.st_uid == os.getuid()):
                os.unlink(SOCKET_NAME, dir_fd=self.descriptor)
            else:
                LOGGER.warning("host.endpoint_replaced instance=%s", self.instance)
        except FileNotFoundError:
            LOGGER.debug("host.endpoint_already_removed instance=%s", self.instance)


async def serve(app):
    """常驻进程接收显式退出或系统终止信号，不安装系统服务或启动项。"""
    loop = asyncio.get_running_loop()
    async with Host(app) as host:
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, host.stop.set)
        try:
            await host.stop.wait()
        finally:
            for signum in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(signum)
