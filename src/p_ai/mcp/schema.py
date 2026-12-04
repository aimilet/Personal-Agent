"""用有 CPU/内存时限的固定子进程校验外部 JSON Schema，防止正则或递归阻塞 Agent。"""

import asyncio
import json
from pathlib import Path
import sys
from typing import Any


async def validate_in_process(payload: bytes) -> str:
    """固定解释器与脚本，不继承宿主凭据；超时或取消都回收校验进程。"""
    from p_ai.security.process import kill_group

    creation = asyncio.create_task(asyncio.create_subprocess_exec(sys.executable, "-I", str(Path(__file__).resolve()),
        cwd="/", env={"LC_ALL": "C.UTF-8"}, start_new_session=True, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=1024))
    try:
        process = await asyncio.shield(creation)
    except asyncio.CancelledError:
        process = await creation
        kill_group(process)
        await process.wait()
        raise
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(payload), 5)
        return stdout.decode("ascii") if process.returncode == 0 else "schema_error"
    except TimeoutError:
        return "schema_error"
    finally:
        if process.returncode is None:
            kill_group(process)
        await process.wait()


async def check_arguments(tool: dict[str, Any], arguments: dict[str, Any]) -> None:
    """远端副作用前执行固定校验代码；schema 只是 JSON 数据，不能指定程序或下载引用。"""
    from p_ai.tools.executor import ToolError

    payload = json.dumps({"schema": tool["inputSchema"], "arguments": arguments}, ensure_ascii=False).encode()
    result = await validate_in_process(payload)
    if result != "valid":
        code = "invalid_mcp_arguments" if result == "invalid" else "invalid_mcp_schema"
        raise ToolError(code, "MCP 参数不符合输入 schema，或 schema 超出校验资源限制；本次工具未调用")


async def check_result(tool: dict[str, Any], result: dict[str, Any]) -> bool:
    """服务已返回的结果同样限时校验，失败只标记证据不合格，不重放业务请求。"""
    if result.get("isError") or "outputSchema" not in tool or "content" not in result:
        return True
    if "structuredContent" not in result:
        return False
    payload = json.dumps({"schema": tool["outputSchema"], "arguments": result["structuredContent"]}, ensure_ascii=False).encode()
    return await validate_in_process(payload) == "valid"


def worker() -> int:
    """脚本入口不导入 Harness；只读标准输入和写固定结果，网络检索被禁用。"""
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
    resource.setrlimit(resource.RLIMIT_AS, (268_435_456, 268_435_456))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    from jsonschema import Draft202012Validator
    from referencing import Registry

    try:
        raw = sys.stdin.buffer.read(2_162_689)
        if len(raw) > 2_162_688:
            return 1
        value = json.loads(raw)
        valid = Draft202012Validator(value["schema"], registry=Registry()).is_valid(value["arguments"])
        sys.stdout.write("valid" if valid else "invalid")
        return 0
    except Exception:
        # 异常正文可能包含参数和认证，父进程仅接收退出状态。
        return 1


if __name__ == "__main__":
    sys.exit(worker())
