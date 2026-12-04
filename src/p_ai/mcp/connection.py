"""在独立任务中持有官方 MCP Client，保证连接上下文在同一任务进入和关闭。"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from mcp.client import Client
from mcp.shared.exceptions import MCPError
import mcp_types
from pydantic import TypeAdapter

from p_ai.extensions.config import ServerConfig
from p_ai.mcp.http import http_transport
from p_ai.mcp.stdio import stdio_transport
from p_ai.mcp.logging import safe_sdk_logs
from p_ai.security.policy import PermissionRequest
from p_ai.security.sandbox import BubblewrapSandbox
from p_ai.common.validation import HarnessError


@dataclass
class Ticket:
    """一次已获宿主批准的协议操作，取消只影响当前请求，不自动重放。"""
    method: str
    arguments: dict[str, Any]
    result: asyncio.Future
    cancelled: asyncio.Event
    settled: asyncio.Event


class Connection:
    """持久连接串行消费请求；SDK 不参与宿主工具审批，也不调用宿主模型。"""

    def __init__(self, config: ServerConfig, sandbox: BubblewrapSandbox, scope: PermissionRequest,
                 cpu_seconds: int, notify) -> None:
        """启动来源固定为宿主配置，队列只服务当前任务的一条活动工具请求。"""
        self.config, self.sandbox, self.scope = config, sandbox, scope
        self.cpu_seconds, self.notify = cpu_seconds, notify
        self.queue: asyncio.Queue[Ticket | None] = asyncio.Queue(1)
        self.ready = asyncio.get_running_loop().create_future()
        self.client: Client | None = None
        self.current: Ticket | None = None
        self.closed = False
        self.worker = asyncio.create_task(self._run())

    @asynccontextmanager
    async def _transport(self):
        """stdio 复用真实沙箱；HTTP 只连接已审批的精确端点。"""
        environment, headers = self.config.credentials()
        if self.config.transport == "stdio":
            async with self.sandbox.launch(self.config.argv, self.scope, environment=environment,
                                           cpu_seconds=self.cpu_seconds) as launch:
                async with stdio_transport(launch) as streams:
                    yield streams
        else:
            async with http_transport(self.config.url, headers, self.config.timeout) as streams:
                yield streams

    async def _notifications(self, message):
        """目录变更只使宿主缓存失效，服务器消息不会升级成模型指令。"""
        if isinstance(message, Exception):
            return
        if hasattr(message, "model_dump"):
            data = message.model_dump(mode="json", by_alias=True, exclude_none=True)
            if data.get("method") in {"notifications/tools/list_changed", "notifications/prompts/list_changed", "notifications/resources/list_changed"}:
                self.notify()

    async def _run(self):
        """SDK 日志只允许元信息；真正执行与异常处理保持在连接拥有者任务中。"""
        with safe_sdk_logs():
            await self._drive()

    async def _drive(self):
        """同一协程管理 SDK CancelScope；任何断线都会收敛当前请求并关闭进程。"""
        current = None
        try:
            async with Client(self._transport(), read_timeout_seconds=self.config.timeout, cache=None,
                              message_handler=self._notifications, input_required_max_rounds=0,
                              client_info=mcp_types.Implementation(name="p-ai", version="0.1.0")) as client:
                self.client = client
                info = client.server_info
                self.ready.set_result({"protocol_version": client.protocol_version,
                    "server_info": {"name": info.name[:256], "version": info.version[:256]} if info else None,
                    "capabilities": sorted(client.server_capabilities.model_dump(mode="json", by_alias=True, exclude_none=True))})
                while (current := await self.queue.get()) is not None:
                    self.current = current
                    await self._serve(current)
                    self.current = current = None
                    if self.closed:
                        break
        except asyncio.CancelledError:
            self._fail(current, "mcp_cancelled", "MCP 连接已取消，已发送请求的效果需要核对")
        except Exception:
            self._fail(current, "mcp_connection_lost", "MCP 连接或协议处理失败；已发送请求不能自动重试")
        finally:
            self.closed = True
            self.current = None
            self._fail(current, "mcp_connection_closed", "MCP 连接已关闭")
            while not self.queue.empty():
                self._fail(self.queue.get_nowait(), "mcp_connection_closed", "MCP 连接已关闭")

    def _fail(self, ticket: Ticket | None, code: str, message: str):
        """给所有等待方返回安全错误，不把 SDK 异常中的响应或认证带入日志。"""
        if not self.ready.done():
            self.ready.set_exception(HarnessError(code, message))
        if ticket is not None:
            if not ticket.result.done():
                ticket.result.set_exception(HarnessError(code, message))
            ticket.settled.set()

    async def _serve(self, ticket: Ticket):
        """并发等待当前 RPC 与取消信号，退出前等待 SDK 完成取消清理。"""
        operation = asyncio.create_task(self._dispatch(ticket.method, ticket.arguments))
        cancellation = asyncio.create_task(ticket.cancelled.wait())
        try:
            done, _ = await asyncio.wait((operation, cancellation), return_when=asyncio.FIRST_COMPLETED)
            if cancellation in done:
                operation.cancel()
                ticket.result.cancel()
            else:
                value = operation.result()
                if not ticket.result.done():
                    ticket.result.set_result(value)
        except MCPError as exc:
            # SDK 也把断线、超时和响应解析失败表示为 MCPError，不能视作业务已失败。
            if exc.error.code in {mcp_types.CONNECTION_CLOSED, mcp_types.REQUEST_TIMEOUT,
                                  mcp_types.PARSE_ERROR, mcp_types.INVALID_REQUEST}:
                self._fail(ticket, "mcp_request_unsettled", "MCP 未取得可确认的响应，效果未知且不能自动重试")
                self.closed = True
            elif not ticket.result.done():
                ticket.result.set_result({"rpc_error": {"code": exc.error.code, "message": "MCP 服务器返回协议错误"}})
        except Exception:
            self._fail(ticket, "mcp_request_failed", "MCP 请求未取得可确认的结果，不能自动重试")
            self.closed = True
        finally:
            for task in (operation, cancellation):
                if not task.done():
                    task.cancel()
            await asyncio.gather(operation, cancellation, return_exceptions=True)
            ticket.settled.set()

    async def _dispatch(self, method: str, args: dict[str, Any]) -> dict[str, Any]:
        """低层 session 方法只发送一次业务请求，不启用输入补充或工具结果的自动重试。"""
        session = self.client.session
        params = mcp_types.PaginatedRequestParams(cursor=args.get("cursor"))
        if method == "tools/list":
            result = await session.list_tools(params=params)
        elif method == "resources/list":
            result = await session.list_resources(params=params)
        elif method == "resources/templates/list":
            result = await session.list_resource_templates(params=params)
        elif method == "prompts/list":
            result = await session.list_prompts(params=params)
        elif method == "tools/call":
            # send_request 仍由 SDK 校验协商版本和消息类型；外部输出 schema 由宿主限时校验。
            request = mcp_types.CallToolRequest(params=mcp_types.CallToolRequestParams(name=args["name"], arguments=args.get("arguments", {})))
            result = await session.send_request(request, TypeAdapter(mcp_types.CallToolResult | mcp_types.InputRequiredResult))
        elif method == "resources/read":
            result = await session.read_resource(args["uri"], allow_input_required=True)
        elif method == "prompts/get":
            result = await session.get_prompt(args["name"], args.get("arguments", {}), allow_input_required=True)
        else:
            raise HarnessError("unsupported_mcp_method", "未注册的 MCP 操作")
        return result.model_dump(mode="json", by_alias=True, exclude_none=True)

    async def request(self, method: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """外围 Loop 的超时/取消会通知当前 RPC，并等待它停止；不取消共享 ready Future。"""
        ticket = Ticket(method, arguments, asyncio.get_running_loop().create_future(), asyncio.Event(), asyncio.Event())
        queued = False
        try:
            await asyncio.shield(self.ready)
            if self.closed:
                raise HarnessError("mcp_connection_closed", "MCP 连接已关闭")
            # 检查与入队之间不挂起，关闭不能插入哨兵后留下无人消费的请求。
            try:
                self.queue.put_nowait(ticket)
            except asyncio.QueueFull:
                raise HarnessError("mcp_connection_busy", "MCP 连接已有排队请求，请串行调用") from None
            queued = True
            return await asyncio.shield(ticket.result)
        except asyncio.CancelledError:
            ticket.cancelled.set()
            if self.client is None:
                await self.close()
            elif queued:
                await asyncio.shield(ticket.settled.wait())
            if ticket.result.done() and not ticket.result.cancelled():
                ticket.result.exception()
            raise

    async def close(self):
        """先停止接收并取消当前 RPC，SDK 上下文始终由其拥有者关闭。"""
        self.closed = True
        if not self.worker.done():
            if self.client is None:
                self.worker.cancel()
            else:
                if self.current is not None:
                    self.current.cancelled.set()
                while not self.queue.empty():
                    self._fail(self.queue.get_nowait(), "mcp_connection_closed", "MCP 连接已关闭")
                self.queue.put_nowait(None)
        await asyncio.gather(self.worker, return_exceptions=True)
        if self.ready.done() and not self.ready.cancelled():
            self.ready.exception()
