"""管理独立 JavaScript cell 的启动、yield、增量查询和取消，进程重启不重放源码。"""

import asyncio
from pathlib import Path
import tempfile
import secrets
from uuid import uuid4

from p_ai.context.live_output import buffer_page, bounded_page
from p_ai.context.resources import OutputBuffer
from p_ai.runtime.cell_rpc import serve_cell
from p_ai.security.process import kill_group
from p_ai.security.script_sandbox import script_launch
from p_ai.tools.executor import ToolError


class Cell:
    """单次解释器进程；工具桥、输出缓冲和资源租约在结束时统一回收。"""

    def __init__(self, manager, identifier, record, lease, limit):
        """调用身份来自宿主任务表，源码只作为不可信输入传入子进程。"""
        self.manager, self.id, self.record, self.lease = manager, identifier, record, lease
        self.buffers = [OutputBuffer(limit), OutputBuffer(limit)]
        self.done = asyncio.Event()
        self.connected = self.finished = self.failed = False
        self.process = self.task = None
        self.token = secrets.token_hex(32)
        self.server = None

    async def run(self):
        """socket 和 stdout/stderr 分离，等待超时只在明确总期限到达时终止进程。"""
        clients, readers = [], []
        record, runtime = self.record, self.manager.runtime
        try:
            with tempfile.TemporaryDirectory(prefix="p-ai-cell-", dir="/tmp") as directory:
                async def connected(reader, writer):
                    """跟踪 RPC 服务协程，退出时不能留下未完成的子调用。"""
                    if self.connected or len(clients) >= 16:
                        writer.close()
                        await writer.wait_closed()
                        return
                    task = asyncio.current_task()
                    clients.append(task)
                    await serve_cell(self, reader, writer)
                server = await asyncio.start_unix_server(connected, path=str(Path(directory) / "channel"), limit=32_768)
                self.server = server
                try:
                    policy = runtime.processes.sandbox.workspace.permissions
                    launch = script_launch(runtime.limits.node_path, Path(directory), record["timeout_ms"],
                                           token=self.token, denied_paths=(policy.root, *policy.protected))
                    creation = asyncio.create_task(asyncio.create_subprocess_exec(*launch.argv, cwd=launch.cwd, env=launch.env,
                        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                        close_fds=True, start_new_session=True))
                    try:
                        self.process = await asyncio.shield(creation)
                    except asyncio.CancelledError:
                        self.process = await creation
                        raise
                    readers = [asyncio.create_task(self.drain(stream)) for stream in (self.process.stdout, self.process.stderr)]
                    async with asyncio.timeout(record["timeout_ms"] / 1000):
                        await self.process.wait()
                        await asyncio.gather(*readers)
                        await asyncio.gather(*clients)
                finally:
                    server.close()
                    await server.wait_closed()
        except TimeoutError:
            record["error_code"] = "script_timeout"
            self.failed = True
        except asyncio.CancelledError:
            record["status"] = "cancelled"
            raise
        except Exception as exc:
            from p_ai.sessions.journal import SessionError
            if isinstance(exc, SessionError):
                runtime.fail(exc)
            record["error_code"] = exc.code if isinstance(exc, ToolError) else "script_failed"
            self.failed = True
        finally:
            if self.process is not None and self.process.returncode is None:
                kill_group(self.process)
                await self.process.wait()
            for task in clients:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*clients, *readers, return_exceptions=True)
            if record["status"] != "cancelled":
                record["status"] = "completed" if self.finished and not self.failed and self.process.returncode == 0 else "failed"
            out, err = self.buffers
            saved = runtime.resources.save_output(self.lease, stdout=out.value(), stderr=err.value(),
                stdout_total=out.total, stderr_total=err.total, stdout_omitted=out.omitted_bytes,
                stderr_omitted=err.omitted_bytes, exit_code=self.process.returncode if self.process is not None else 127,
                timed_out=record.get("error_code") == "script_timeout")
            record.update(saved.metadata())
            self.done.set()
            runtime.job_changed(self.id)

    async def drain(self, stream):
        """解释器普通输出仅作为诊断数据，不解析为工具调用。"""
        while chunk := await stream.read(8192):
            self.buffers[1].append(chunk)


class CellManager:
    """每次 exec 创建独立 cell；wait 只读取旧工作，已完成的子调用保留独立证据。"""

    def __init__(self, runtime):
        """Node 可选启用，使用现有运行时预算和输出存储。"""
        self.runtime, self.live = runtime, {}

    async def start(self, args):
        """先预留资源和保存开始事实，再把源码发送到专用隔离解释器。"""
        if any(not cell.done.is_set() for cell in self.live.values()):
            raise ToolError("cell_limit", "每会话最多一个活动 JavaScript cell")
        if len(self.runtime.records.jobs) >= self.runtime.limits.max_jobs:
            raise ToolError("job_limit", "工具任务数量达到上限")
        if len(args["source"].encode()) > 12_288:
            raise ToolError("script_too_large", "JavaScript 源码超过 12 KiB")
        timeout = int(args.get("timeout_ms", self.runtime.limits.command_timeout_ms))
        if timeout > self.runtime.limits.command_timeout_ms:
            raise ToolError("script_limit", "脚本期限超过宿主上限")
        lease, limit = self.runtime.resources.reserve_output()
        identifier = "k_" + uuid4().hex
        record = {"kind": "cell", "status": "running", "source": args["source"], "timeout_ms": timeout,
                  "consumed": False, "cursor": {"stdout": 0, "stderr": 0}, "head_limit": limit // 2,
                  "exit_code": None, "output_id": None}
        self.runtime.records.jobs[identifier] = record
        cell = self.live[identifier] = Cell(self, identifier, record, lease, limit)
        try:
            self.runtime.job_started(identifier)
        except BaseException:
            record.update(status="failed", error_code="launch_not_started")
            cell.done.set()
            self.runtime.resources.release_output(lease)
            raise
        cell.task = asyncio.create_task(cell.run())
        try:
            return await self.wait({**args, "cell_id": identifier})
        except BaseException:
            cell.task.cancel()
            await asyncio.gather(cell.task, return_exceptions=True)
            raise

    async def wait(self, args):
        """每次只等有限时间，未结束返回同一个句柄；terminate 显式取消原 cell。"""
        identifier = args["cell_id"]
        if identifier not in self.runtime.records.jobs or not identifier.startswith("k_"):
            raise ToolError("cell_not_found", "当前会话没有这个脚本句柄")
        cell = self.live.get(identifier)
        if cell is not None and not cell.done.is_set():
            if args.get("terminate"):
                cell.task.cancel()
                await asyncio.gather(cell.task, return_exceptions=True)
            else:
                try:
                    async with asyncio.timeout(args.get("yield_time_ms", 1000) / 1000):
                        await cell.done.wait()
                except TimeoutError:
                    return self.reply(identifier, args)
        return self.reply(identifier, args)

    def reply(self, identifier, args):
        """查询游标和终态与会话一起保存，重复 wait 不会重新执行 JavaScript。"""
        record = self.runtime.records.jobs[identifier]
        result = {"cell_id": identifier, "status": record["status"], "exit_code": record["exit_code"],
                  "output_id": record.get("output_id"), "error_code": record.get("error_code")}
        budget = min(4000, int(args.get("max_output_tokens", 2000)))
        cursor = dict(record["cursor"])
        for index, name in enumerate(("stdout", "stderr")):
            if identifier in self.live:
                data, end, omitted = buffer_page(self.live[identifier].buffers[index], cursor[name], budget)
            elif record.get("output_id"):
                saved = self.runtime.resources.output(record["output_id"])
                data, end, omitted = bounded_page(getattr(saved, name), getattr(saved, name + "_total"),
                    getattr(saved, name + "_omitted"), record["head_limit"], cursor[name], budget)
            else:
                data, end, omitted = b"", cursor[name], 0
            result[name], result[name + "_omitted_bytes"] = data.decode("utf-8", errors="replace"), omitted
            cursor[name] = end
        record["cursor"] = result["cursor"] = cursor
        if record["status"] != "running":
            record["consumed"] = True
        return result

    async def close(self):
        """统一停止尚未退出的解释器和 RPC；已转交会话的命令由 ProcessManager 回收。"""
        pending = [cell.task for cell in self.live.values() if cell.task is not None and not cell.task.done()]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
