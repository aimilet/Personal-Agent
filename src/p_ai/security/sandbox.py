"""在真实连续工作区执行命令；review/default 用 bubblewrap，full 直接使用 OS 权限。"""

import os
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
import shutil
import tempfile

from p_ai.context.resources import TaskResources, output_preview
from p_ai.security.mounts import sandbox_arguments
from p_ai.security.policy import AccessDenied, PermissionMode, PermissionRequest
from p_ai.security.process import ProcessResult, execute_process
from p_ai.tools.executor import ToolError
from p_ai.tools.workspace import Workspace
from p_ai.common.validation import bounded_text, json_snapshot


@dataclass(frozen=True)
class ProcessLaunch:
    """一次性命令和长驻 MCP 进程共用同一个已授权启动配置。"""
    argv: tuple[str, ...]
    cwd: str
    env: dict[str, str] = field(repr=False)


class BubblewrapSandbox:
    """审批范围来自执行器；后端缺失时受限模式明确失败，不降级为宿主执行。"""

    def __init__(self, workspace: Workspace, resources: TaskResources | None = None) -> None:
        """绑定固定工作区和任务输出存储。"""
        self.workspace = workspace
        self.resources = resources if resources is not None else TaskResources()
        self.executable = shutil.which("bwrap", path="/usr/bin:/bin")

    @asynccontextmanager
    async def launch(self, argv: tuple[str, ...], request: PermissionRequest, *, readonly: bool = False,
                     environment: dict[str, str] | None = None, cpu_seconds: int | None = None, tty: bool = False):
        """保持遮罩直到进程退出；额外环境通过 env 传递，不把密钥放到 argv。"""
        if self.workspace.permissions.mode == PermissionMode.FULL:
            yield ProcessLaunch(argv, request.resolved_path, {**os.environ, **(environment or {})})
            return
        if self.executable is None or not Path('/usr/bin/python3').is_file():
            raise ToolError("sandbox_unavailable", "需要可用的 bubblewrap 和系统 Python；受限模式不会在宿主裸跑")
        self.workspace.directory_exists(request.path)
        with tempfile.TemporaryDirectory(prefix="p-ai-masks-", dir="/tmp") as directory:
            args = await sandbox_arguments(self.workspace.permissions, request, Path(directory), readonly=readonly)
            env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"}
            if environment:
                # LD_PRELOAD 等不能作用于外层 bwrap；编码为惰性数据，由沙箱内 runner 展开。
                encoded = json.dumps(json_snapshot(environment, 65_536), ensure_ascii=True, separators=(",", ":"))
                env["P_AI_PROCESS_ENV"] = bounded_text(encoded, "进程环境", 65_536)
                args.remove("--clearenv")
            runner = Path(__file__).with_name("runner.py")
            command = argv
            if tty:
                args += ["--ro-bind", str(Path(__file__).with_name("pty_runner.py")), "/p-ai-pty.py"]
                command = ("/usr/bin/python3", "-I", "/p-ai-pty.py", *argv)
            args += ["--ro-bind", str(runner), "/p-ai-runner.py", "--", "/usr/bin/python3", "-I",
                     "/p-ai-runner.py", str(cpu_seconds or request.timeout), *command]
            yield ProcessLaunch((self.executable, *args), "/", env)

    async def execute(self, argv: tuple[str, ...], request: PermissionRequest, *, readonly: bool = False,
                      output_limit: int = 65_536) -> ProcessResult:
        """只执行已确认范围；完整输出和进程清理由独立模块管理。"""
        async with self.launch(argv, request, readonly=readonly) as launch:
            result = await execute_process(launch.argv, cwd=launch.cwd, env=launch.env,
                                           timeout=request.timeout, output_limit=output_limit)
            if result.exit_code and result.stderr.startswith(b"bwrap:"):
                raise ToolError("sandbox_unavailable", "无法建立要求的隔离环境，命令没有降级到宿主执行")
        return result

    async def command(self, argv: tuple[str, ...], cwd: str, timeout: int, *, network: bool = False,
                      read_paths: tuple[str, ...] = (), write_paths: tuple[str, ...] = ()) -> dict[str, object]:
        """命令与文件工具使用同一目录，成功、失败和超时前已发生的文件效果都会保留。"""
        try:
            request = self.workspace.permissions.command_scope(argv, cwd, {"timeout": timeout, "network": network,
                                                                           "read_paths": list(read_paths), "write_paths": list(write_paths)})
            self.workspace.directory_exists(cwd)
        except AccessDenied as exc:
            raise ToolError(exc.code, str(exc)) from exc
        lease, capture_limit = self.resources.reserve_output()
        try:
            result = await self.execute(argv, request, output_limit=capture_limit)
            saved = self.resources.save_output(lease, stdout=result.stdout, stderr=result.stderr,
                stdout_total=result.stdout_total_bytes, stderr_total=result.stderr_total_bytes,
                stdout_omitted=result.stdout_omitted_bytes, stderr_omitted=result.stderr_omitted_bytes,
                exit_code=result.exit_code, timed_out=result.timed_out)
        finally:
            self.resources.release_output(lease)
        stdout, short_out = output_preview(saved.stdout.decode("utf-8", errors="replace"))
        stderr, short_err = output_preview(saved.stderr.decode("utf-8", errors="replace"))
        return {**saved.metadata(), "stdout": stdout, "stderr": stderr,
                "output_truncated": result.output_truncated or short_out or short_err,
                "workspace_changes_persisted": True}

    async def git_diff(self, path: str, staged: bool, offset: int, limit: int,
                       read_paths: tuple[str, ...] = ()) -> dict[str, object]:
        """固定 Git 检查使用真实仓库的只读挂载，额外元数据范围仍需批准。"""
        from p_ai.tools.git import inspect_diff
        return await inspect_diff(self, path, staged, offset, limit, read_paths)
