"""执行与回收子进程，流式保存有界输出；是否隔离由 sandbox 模块决定。"""

import asyncio
from dataclasses import dataclass
import os
import signal

from p_ai.context.resources import OutputBuffer
from p_ai.tools.executor import ToolError


@dataclass(frozen=True)
class ProcessResult:
    """退出事实与实际保留量，超时不代表文件副作用没有发生。"""
    exit_code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool
    output_truncated: bool
    stdout_total_bytes: int
    stderr_total_bytes: int
    stdout_omitted_bytes: int
    stderr_omitted_bytes: int


def kill_group(process: asyncio.subprocess.Process) -> None:
    """杀死本次进程组；受限模式的 PID namespace 负责其脱离会话的后代。"""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return


async def execute_process(argv: list[str] | tuple[str, ...], *, cwd: str, env: dict[str, str],
                          timeout: int, output_limit: int) -> ProcessResult:
    """同时排空两路输出，取消时完成清理，不自动重跑有副作用的命令。"""
    creation = asyncio.create_task(asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, close_fds=True, start_new_session=True))
    try:
        process = await asyncio.shield(creation)
    except asyncio.CancelledError:
        process = await creation
        kill_group(process)
        await process.communicate()
        raise
    except OSError as exc:
        raise ToolError("command_start_failed", "无法启动命令，请检查可执行文件与工作目录") from exc
    buffers = [OutputBuffer(output_limit), OutputBuffer(output_limit)]

    async def drain(stream: asyncio.StreamReader, buffer: OutputBuffer) -> None:
        """输出额度满后仍持续读取，保留尾部并避免管道死锁。"""
        while chunk := await stream.read(8192):
            buffer.append(chunk)

    readers = [asyncio.create_task(drain(process.stdout, buffers[0])),
               asyncio.create_task(drain(process.stderr, buffers[1])), asyncio.create_task(process.wait())]
    collection = asyncio.gather(*readers)
    timed_out = False
    try:
        await asyncio.wait_for(asyncio.shield(collection), timeout)
    except TimeoutError:
        timed_out = True
    finally:
        if process.returncode is None or not collection.done():
            kill_group(process)
        await asyncio.gather(collection, *readers, return_exceptions=True)
    return ProcessResult(process.returncode, buffers[0].value(), buffers[1].value(), timed_out,
                         any(item.omitted_bytes for item in buffers), buffers[0].total, buffers[1].total,
                         buffers[0].omitted_bytes, buffers[1].omitted_bytes)
