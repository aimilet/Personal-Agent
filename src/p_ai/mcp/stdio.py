"""为官方 MCP Client 提供有界 stdio 传输，使用既有沙箱启动配置并回收进程。"""

import asyncio
from contextlib import asynccontextmanager
import subprocess

import anyio
import mcp_types
from mcp.shared.message import SessionMessage

from p_ai.common.validation import HarnessError, json_object
from p_ai.context.resources import OutputBuffer
from p_ai.security.process import kill_group
from p_ai.security.sandbox import ProcessLaunch

MAX_FRAME_BYTES = 1_048_576


@asynccontextmanager
async def stdio_transport(launch: ProcessLaunch):
    """限制每条 JSON-RPC 的字节和结构；stderr 与协议 stdout 分离，不公开原始日志。"""
    creation = asyncio.create_task(anyio.open_process(launch.argv, cwd=launch.cwd, env=launch.env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True))
    try:
        process = await asyncio.shield(creation)
    except asyncio.CancelledError:
        process = await creation
        kill_group(process)
        await process.aclose()
        raise
    except OSError:
        raise HarnessError("mcp_start_failed", "无法启动 MCP 服务器，请检查命令、工作目录和依赖") from None
    incoming_send, incoming = anyio.create_memory_object_stream(0)
    outgoing, outgoing_receive = anyio.create_memory_object_stream(0)
    diagnostics = OutputBuffer(16_384)

    async def fail(code: str, message: str) -> None:
        """只向 SDK 传递安全异常，禁止把服务器原文拼进日志或错误。"""
        try:
            await incoming_send.send(HarnessError(code, message))
        except (anyio.BrokenResourceError, anyio.ClosedResourceError):
            return

    async def read_stdout():
        """帧先经过有界 JSON 校验，再交给 SDK 的类型和请求分发器。"""
        try:
            buffer = bytearray()
            async for chunk in process.stdout:
                buffer.extend(chunk)
                while b"\n" in buffer:
                    end = buffer.index(b"\n") + 1
                    if end > MAX_FRAME_BYTES:
                        raise ValueError("frame limit")
                    line = bytes(buffer[:end])
                    del buffer[:end]
                    data = json_object(line.decode("utf-8"), MAX_FRAME_BYTES)
                    message = mcp_types.jsonrpc_message_adapter.validate_python(data, by_name=False)
                    await incoming_send.send(SessionMessage(message))
                if len(buffer) > MAX_FRAME_BYTES:
                    raise ValueError("frame limit")
            if buffer:
                raise ValueError("incomplete frame")
        except (ValueError, UnicodeError, HarnessError):
            await fail("mcp_invalid_message", "MCP stdout 必须是有界、完整且逐行的 JSON-RPC")
        except (BrokenPipeError, ConnectionError):
            await fail("mcp_connection_lost", "MCP stdio 连接中断")
        except (anyio.BrokenResourceError, anyio.ClosedResourceError):
            return
        finally:
            await incoming_send.aclose()

    async def write_stdin():
        """只发送 SDK 生成的协议消息，不把工具参数当作 Shell 输入。"""
        try:
            async with outgoing_receive:
                async for message in outgoing_receive:
                    data = (message.message.model_dump_json(by_alias=True, exclude_unset=True) + "\n").encode()
                    if len(data) > MAX_FRAME_BYTES:
                        await fail("mcp_request_too_large", "MCP 请求超过传输上限")
                        return
                    await process.stdin.send(data)
        except (BrokenPipeError, ConnectionError):
            await fail("mcp_connection_lost", "MCP 服务器已关闭输入通道")
        except (anyio.BrokenResourceError, anyio.ClosedResourceError):
            return

    async def drain_stderr():
        """持续排空有界诊断，避免服务器被管道阻塞；不将任意 stderr 当作可信日志。"""
        async for chunk in process.stderr:
            diagnostics.append(chunk)

    tasks = [asyncio.create_task(fn()) for fn in (read_stdout, write_stdin, drain_stderr)]
    try:
        yield incoming, outgoing
    finally:
        async def cleanup():
            """关闭本端管道并回收进程组，脱离进程组的 full 后代也不能卡住管道等待。"""
            await process.stdin.aclose()
            if process.returncode is None:
                try:
                    await asyncio.wait_for(process.wait(), 0.25)
                except TimeoutError:
                    kill_group(process)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await process.aclose()
            for stream in (incoming, outgoing, incoming_send, outgoing_receive):
                await stream.aclose()
        with anyio.CancelScope(shield=True):
            cleaned = asyncio.create_task(cleanup())
            try:
                await asyncio.shield(cleaned)
            except asyncio.CancelledError:
                await cleaned
                raise
