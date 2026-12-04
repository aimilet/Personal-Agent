"""提供 Linux 终端的一次性操作批准；具体参数与访问范围来自执行器的冻结请求。"""

import asyncio
import json
import os
import sys
from typing import TextIO

from p_ai.security.policy import PermissionRequest


async def terminal_approval(
    request: PermissionRequest, *, input_stream: TextIO | None = None, output_stream: TextIO | None = None,
) -> bool | None:
    """终端输入 y 才批准，空输入拒绝；非交互或 EOF 保留待审批供会话恢复。"""
    source = sys.stdin if input_stream is None else input_stream
    destination = sys.stderr if output_stream is None else output_stream
    if not source.isatty():
        print("操作仍待批准：当前输入不是交互终端，请在终端恢复此会话。", file=destination, flush=True)
        return None
    # JSON 转义防止模型生成的参数在权限界面注入终端控制序列或伪造新提示。
    details = {"tool": request.tool, "operation": request.kind.value, "path": request.resolved_path or request.path,
               "arguments": json.loads(request.arguments_json), "read_paths": request.read_paths,
               "write_paths": request.write_paths, "network": request.network}
    if request.argv:
        details["argv"] = list(request.argv)
    if request.kind.value == "mcp":
        details["notice"] = "本地 MCP 进程在本次运行内持有展示的沙箱范围；逐次审批控制请求，服务进程须由用户信任。"
    preview = json.dumps(details, ensure_ascii=True, indent=2)
    print("\n+-- 操作权限请求 ----------------------------------+\n"
          f"{preview}\n| 超时: {request.timeout} 秒\n"
          "| 文件和命令操作同一真实工作区；修改立即保留\n"
          "+-------------------------------------------------+\n"
          "仅本次允许？输入 y，其他输入拒绝 [y/N]: ", end="", file=destination, flush=True)
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    fd = source.fileno()
    received = bytearray()

    def readable() -> None:
        """读取有界的一行，无线程阻塞；取消后移除 reader 即可停止等待。"""
        if result.done():
            return
        try:
            chunk = os.read(fd, 256)
        except OSError as exc:
            result.set_exception(exc)
            return
        received.extend(chunk)
        if not chunk or b"\n" in received or len(received) >= 256:
            result.set_result(None if not received else bytes(received).strip().lower() == b"y")

    loop.add_reader(fd, readable)
    try:
        return await result
    finally:
        loop.remove_reader(fd)
