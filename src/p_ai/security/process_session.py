"""管理会话内持续运行的命令；沿用沙箱、输出额度和冻结权限，退出事实独立于启动响应。"""

import asyncio
import math
from pathlib import Path
import sys
from uuid import uuid4

from p_ai.common.validation import HarnessError
from p_ai.context.live_output import buffer_page, bounded_page
from p_ai.context.resources import OutputBuffer
from p_ai.security.policy import PermissionMode
from p_ai.security.process import kill_group
from p_ai.security.pty import Pty
from p_ai.tools.executor import ToolError


class ProcessSession:
    """只保存存活的 OS 对象；可恢复事实通过所属管理器提交。"""

    def __init__(self, manager, identifier, request, tty, lease, limit):
        """在创建子进程前预留输出和任务位置。"""
        self.manager, self.id, self.request, self.tty = manager, identifier, request, tty
        self.lease, self.limit = lease, limit
        self.buffers = [OutputBuffer(limit), OutputBuffer(limit)]
        self.process = self.terminal = None
        self.started, self.done = asyncio.Event(), asyncio.Event()
        self.closed_input = False
        self.task = None

    async def run(self):
        """持有全部挂载直到进程和输出流结束，异常或取消也回收进程组。"""
        manager, readers, timed_out = self.manager, [], False
        record = manager.records[self.id]
        try:
            async with manager.sandbox.launch(self.request.argv, self.request, tty=self.tty) as launch:
                argv = launch.argv
                if self.tty:
                    self.terminal = Pty()
                    if self.request.mode == PermissionMode.FULL:
                        argv = (sys.executable, "-I", str(Path(__file__).with_name("pty_runner.py")), *argv)
                fd = self.terminal.slave if self.terminal else asyncio.subprocess.PIPE
                creation = asyncio.create_task(asyncio.create_subprocess_exec(
                    *argv, cwd=launch.cwd, env=launch.env, stdin=fd,
                    stdout=fd, stderr=fd, close_fds=True, start_new_session=True))
                try:
                    self.process = await asyncio.shield(creation)
                except asyncio.CancelledError:
                    self.process = await creation
                    raise
                if self.terminal:
                    self.terminal.close_slave()
                self.started.set()
                streams = [self.terminal] if self.terminal else [self.process.stdout, self.process.stderr]
                readers = [asyncio.create_task(self.drain(stream, self.buffers[i])) for i, stream in enumerate(streams)]
                try:
                    async with asyncio.timeout(record["timeout_ms"] / 1000):
                        await asyncio.shield(self.process.wait())
                        await asyncio.gather(*readers)
                except TimeoutError:
                    timed_out = True
                finally:
                    if self.process.returncode is None or any(not reader.done() for reader in readers):
                        kill_group(self.process)
                    await self.process.wait()
                    await asyncio.gather(*readers, return_exceptions=True)
                self.save(timed_out=timed_out)
        except asyncio.CancelledError:
            if self.process is not None:
                kill_group(self.process)
                await self.process.wait()
                await asyncio.gather(*readers, return_exceptions=True)
                self.save(cancelled=True)
            else:
                record.update(status="unknown", error_code="launch_interrupted")
            raise
        except Exception as exc:
            if self.process is not None and self.process.returncode is None:
                kill_group(self.process)
                await self.process.wait()
            await asyncio.gather(*readers, return_exceptions=True)
            record.update(status="unknown" if self.process is not None else "failed",
                          error_code=exc.code if isinstance(exc, ToolError) else "process_failed")
            manager.failure(exc)
        finally:
            if self.terminal:
                self.terminal.close()
            manager.resources.release_output(self.lease)
            self.started.set()
            self.done.set()
            manager.changed(self.id)

    async def drain(self, stream, buffer):
        """超过保留额度仍持续排空管道，不按每个输出块写运行日志。"""
        while chunk := await stream.read(8192):
            buffer.append(chunk)

    def save(self, *, timed_out=False, cancelled=False):
        """一次性保存真实退出码和有界原始输出，查询仅复用该结果。"""
        record = self.manager.records[self.id]
        if record.get("output_id"):
            return
        out, err = self.buffers
        saved = self.manager.resources.save_output(self.lease, stdout=out.value(), stderr=err.value(),
            stdout_total=out.total, stderr_total=err.total, stdout_omitted=out.omitted_bytes,
            stderr_omitted=err.omitted_bytes, exit_code=self.process.returncode, timed_out=timed_out)
        record.update(status="cancelled" if cancelled else "completed", **saved.metadata())


class ProcessManager:
    """运行句柄只属于当前会话；重启只恢复事实，不重连 PID 或重放输入。"""

    def __init__(self, sandbox, limits):
        """绑定同一真实工作区与共享输出额度，运行器随后绑定持久提交回调。"""
        self.sandbox, self.resources, self.limits = sandbox, sandbox.resources, limits
        self.records, self.live = {}, {}
        self.runtime = None

    def changed(self, identifier):
        """终态交给唯一运行器登记；没有 Loop 的直接 API 调用仍保留本地事实。"""
        if self.runtime is not None:
            self.runtime.job_changed(identifier)

    def failure(self, exc):
        """会话存储错误不能伪装成普通命令失败。"""
        from p_ai.sessions.journal import SessionError
        if isinstance(exc, SessionError) and self.runtime is not None:
            self.runtime.fail(exc)

    def exec_scope(self, args):
        """宿主把字符串命令翻译成固定非 login Shell，审批看到最终 argv 和原始参数。"""
        if ("cmd" in args) == ("argv" in args):
            raise ToolError("invalid_command", "cmd 与 argv 必须恰好提供一种")
        argv = args.get("argv", ["/bin/bash", "--noprofile", "--norc", "-c", args.get("cmd", "")])
        duration = int(args.get("timeout_ms", self.limits.command_timeout_ms))
        if duration > self.limits.command_timeout_ms:
            raise ToolError("command_limit", "命令期限超过宿主配置")
        return {**args, "argv": argv, "timeout": math.ceil(duration / 1000), "cwd": args.get("cwd", ".")}

    def input_scope(self, args):
        """输入授权绑定原命令与本次字节，不能由模型提供新的挂载或网络范围。"""
        record = self.get(args["session_id"])
        if (args.get("terminate", False) and (args.get("chars") or args.get("close_stdin"))):
            raise ToolError("invalid_input", "终止不能与输入或 EOF 同时请求")
        control = "input" if args.get("chars") or args.get("close_stdin") else "query"
        if args.get("terminate"):
            control = "terminate"
        scope = record["scope"]
        return {**scope, **args, "control": control, "original_command": scope["argv"]}

    def get(self, identifier):
        """未知或其他会话句柄在任何输入发生前拒绝。"""
        if identifier not in self.records:
            raise ToolError("process_not_found", "当前会话没有这个进程句柄")
        return self.records[identifier]

    async def start(self, args):
        """预留资源并持久登记开始，再启动进程；yield 只结束当前 RPC 的等待。"""
        if sum(not item.done.is_set() for item in self.live.values()) >= self.limits.max_processes:
            raise ToolError("process_limit", "活动进程数量已达到上限")
        if len(self.records) >= self.limits.max_jobs:
            raise ToolError("job_limit", "会话进程记录已达到上限")
        scope = self.exec_scope(args)
        request = self.sandbox.workspace.permissions.command_scope(tuple(scope["argv"]), scope["cwd"], scope)
        lease, limit = self.resources.reserve_output()
        identifier = "p_" + uuid4().hex
        self.records[identifier] = {"kind": "process", "status": "running", "scope": scope,
            "tty": args.get("tty", False), "cursor": {"stdout": 0, "stderr": 0},
            "timeout_ms": int(args.get("timeout_ms", self.limits.command_timeout_ms)), "head_limit": limit // 2,
            "exit_code": None, "output_id": None, "consumed": False}
        self.records[identifier]["scope"] = {**scope, "cwd": request.resolved_path, "network": request.network,
                                            "read_paths": list(request.read_paths), "write_paths": list(request.write_paths)}
        session = self.live[identifier] = ProcessSession(self, identifier, request, args.get("tty", False), lease, limit)
        try:
            if self.runtime is not None:
                self.runtime.job_started(identifier)
            session.task = asyncio.create_task(session.run())
            await session.started.wait()
            await self.wait(session, args.get("yield_time_ms", 1000))
            return self.reply(identifier, args)
        except BaseException:
            if session.task is None:
                self.records[identifier].update(status="failed", error_code="launch_not_started")
                session.done.set()
            if session.task is not None and not session.task.done():
                session.task.cancel()
                await asyncio.gather(session.task, return_exceptions=True)
            self.resources.release_output(lease)
            raise

    async def wait(self, session, milliseconds):
        """shield 保留进程任务；轮询期限不会取消后台命令。"""
        try:
            async with asyncio.timeout(milliseconds / 1000):
                await session.done.wait()
        except TimeoutError:
            return

    async def write(self, args):
        """写入、关闭输入、终止或查询；发送过的字节没有自动重试路径。"""
        record = self.get(args["session_id"])
        session = self.live.get(args["session_id"])
        sending = bool(args.get("chars") or args.get("close_stdin"))
        if sending and (session is None or session.done.is_set() or session.closed_input):
            raise ToolError("stdin_closed", "进程已退出、中断或输入已关闭")
        if session is not None and not session.done.is_set():
            if args.get("terminate"):
                session.task.cancel()
                await asyncio.gather(session.task, return_exceptions=True)
            elif sending:
                try:
                    data = args.get("chars", "").encode()
                    if session.terminal:
                        await session.terminal.write(data + (b"\x04" if args.get("close_stdin") else b""))
                    else:
                        session.process.stdin.write(data)
                        await session.process.stdin.drain()
                        if args.get("close_stdin"):
                            session.process.stdin.close()
                    session.closed_input |= args.get("close_stdin", False)
                except (OSError, ConnectionError) as exc:
                    raise HarnessError("stdin_unsettled", "输入可能已部分送达，必须先检查现场，不能自动重复发送") from exc
            await self.wait(session, args.get("yield_time_ms", 1000))
        return self.reply(args["session_id"], args)

    def reply(self, identifier, args):
        """同一结果引用可重复读取，只有查询游标前进；未结束时退出码保持 null。"""
        record = self.get(identifier)
        cursor = {key: int(value) for key, value in args.get("cursor", record["cursor"]).items()}
        budget = min(4000, int(args.get("max_output_tokens", 2000)))
        result = {"session_id": identifier, "status": record["status"], "exit_code": record["exit_code"],
                  "output_id": record.get("output_id"), "timed_out": record.get("timed_out", False),
                  "retention_truncated": record.get("retention_truncated", False),
                  "stream_mode": "pty_merged" if record["tty"] else "separate", "workspace_changes_persisted": True}
        for i, name in enumerate(("stdout", "stderr")):
            if identifier in self.live:
                buffer = self.live[identifier].buffers[i]
                data, end, omitted = buffer_page(buffer, cursor[name], budget)
                total = buffer.total
            elif record.get("output_id"):
                saved = self.resources.output(record["output_id"])
                total = getattr(saved, name + "_total")
                data, end, omitted = bounded_page(getattr(saved, name), total, getattr(saved, name + "_omitted"),
                                         record["head_limit"], cursor[name], budget)
            else:
                data, end, omitted, total = b"", cursor[name], 0, cursor[name]
            result[name] = data.decode("utf-8", errors="replace")
            result[name + "_omitted_bytes"], result[name + "_total_bytes"] = omitted, total
            cursor[name] = end
        result["cursor"] = cursor
        result["output_truncated"] = any(cursor[name] < result[name + "_total_bytes"] or result[name + "_omitted_bytes"]
                                         for name in ("stdout", "stderr"))
        record["cursor"] = cursor
        if record["status"] != "running":
            record["consumed"] = True
        if record.get("error_code"):
            result["error_code"] = record["error_code"]
        return result

    async def close(self):
        """结束会话运行作用域时回收所有未完成进程，磁盘事实由 Loop 最后提交。"""
        pending = [item.task for item in self.live.values() if item.task is not None and not item.task.done()]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
