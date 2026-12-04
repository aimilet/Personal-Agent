"""处理单个脚本的受控 RPC；每个子调用经过统一执行器，脚本文本不作为执行证据。"""

import asyncio
import json
import hmac

from p_ai.common.validation import HarnessError, json_snapshot
from p_ai.runtime.control import StopRun
from p_ai.tools.executor import ToolError


async def serve_cell(cell, reader, writer):
    """只接受一个与本 cell 绑定的连接，限制帧长、请求 ID 和待处理数量。"""
    if cell.connected:
        writer.close()
        await writer.wait_closed()
        return
    try:
        async with asyncio.timeout(1):
            hello = json.loads(await reader.readline())
        authenticated = (type(hello) is dict and set(hello) == {"type", "token"} and hello["type"] == "hello"
                         and type(hello["token"]) is str and len(hello["token"]) == 64 and hello["token"].isascii()
                         and hmac.compare_digest(hello["token"], cell.token))
    except (ValueError, TimeoutError):
        authenticated = False
    except BaseException:
        writer.close()
        await writer.wait_closed()
        raise
    if not authenticated or cell.connected:
        writer.close()
        await writer.wait_closed()
        return
    cell.connected = True
    cell.server.close()
    runtime = cell.manager.runtime
    lock = asyncio.Lock()
    pending, ids = set(), set()
    frames = 0
    async def send(value):
        """多个完成回调共享同一写锁，消息不会交错。"""
        data = json.dumps(value, ensure_ascii=True, allow_nan=False).encode() + b"\n"
        async with lock:
            writer.write(data)
            await writer.drain()

    async def invoke(message):
        """模型只能选择已注册工具，父调用身份来自 socket 所属 cell。"""
        try:
            with runtime.call_scope(cell.id, cell.record["step_id"]):
                result = await runtime.child(message["name"], message["arguments"], message["id"], publish=False)
        except StopRun:
            cell.record["approval_pending"] = True
            result = {"status": "error", "error_code": "approval_required", "message": "子调用仍等待用户批准"}
        except HarnessError as exc:
            from p_ai.sessions.journal import SessionError
            if isinstance(exc, SessionError):
                runtime.fail(exc)
                raise
            result = {"status": "error", "error_code": exc.code, "message": str(exc)}
        await send({"id": message["id"], "result": result})

    try:
        await send({"source": cell.record["source"], "tools": [item["name"] for item in runtime.executor.catalog()
                    if item["name"] not in ("exec_script", "wait_script", "parallel_tools")], "max_calls": runtime.limits.max_calls})
        while line := await reader.readline():
            frames += 1
            if frames > runtime.limits.max_calls * 4 + 64:
                raise ToolError("script_rpc_limit", "脚本 RPC 消息总量超过上限")
            message = json_snapshot(json.loads(line), 32_768)
            if type(message) is not dict:
                raise ToolError("invalid_script_rpc", "脚本 RPC 必须是对象")
            kind = message.get("type")
            if kind == "call":
                if (set(message) != {"type", "id", "name", "arguments"} or type(message["id"]) is not int
                        or not 1 <= message["id"] <= runtime.limits.max_calls or message["id"] in ids
                        or len(pending) >= runtime.limits.max_calls):
                    raise ToolError("invalid_script_rpc", "脚本 RPC 标识或数量无效")
                runtime.executor.prepare(message["name"], message["arguments"])
                ids.add(message["id"])
                task = asyncio.create_task(invoke(message))
                pending.add(task)
            elif kind in ("text", "error"):
                expected = {"type", "value"} if kind == "text" else {"type", "message"}
                if set(message) != expected:
                    raise ToolError("invalid_script_rpc", "脚本输出格式无效")
                value = message.get("value", message.get("message"))
                cell.buffers[0].append((json.dumps(value, ensure_ascii=False) + "\n").encode())
                if kind == "error":
                    cell.failed = True
            elif kind == "done":
                if set(message) != {"type", "failed", "unawaited"} or type(message["failed"]) is not bool or type(message["unawaited"]) is not int:
                    raise ToolError("invalid_script_rpc", "脚本结束消息无效")
                cell.failed |= message["failed"] or message["unawaited"] > 0
                if message["unawaited"]:
                    for task in pending:
                        if not task.done():
                            task.cancel()
                results = await asyncio.gather(*pending, return_exceptions=True)
                cell.failed |= any(isinstance(item, BaseException) for item in results)
                cell.finished = True
                await send({"type": "close", "failed": cell.failed})
                break
            else:
                raise ToolError("invalid_script_rpc", "脚本 RPC 类型无效")
    except (ValueError, HarnessError, OSError) as exc:
        cell.failed = True
        cell.record["error_code"] = exc.code if isinstance(exc, HarnessError) else "invalid_script_rpc"
    finally:
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        writer.close()
        await writer.wait_closed()
