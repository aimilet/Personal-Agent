"""构造 JavaScript 专用隔离环境；仅挂载解释器、桥程序和本次受控 RPC socket。"""

import math
import json
import os
from pathlib import Path
import shutil

from p_ai.security.sandbox import ProcessLaunch
from p_ai.tools.executor import ToolError


def script_launch(node_path: str, socket_dir: Path, timeout_ms: int, *, token: str | None = None,
                  denied_paths: tuple[Path, ...] = ()) -> ProcessLaunch:
    """不复用会挂载项目的命令沙箱，full 模式的脚本也通过工具桥访问用户资源。"""
    node = Path(node_path).resolve()
    executable = shutil.which("bwrap", path="/usr/bin:/bin")
    if any(path == Path("/") or path.is_relative_to("/usr") for path in denied_paths):
        raise ToolError("script_mount_conflict", "工作区或私有数据与解释器系统挂载重叠，不能启用脚本隔离")
    if executable is None or not node.is_file() or not node.is_relative_to("/usr"):
        raise ToolError("script_runtime_unavailable", "JavaScript 需要 /usr 下的 Node.js 与 bubblewrap，不在宿主降级执行")
    args = [executable, "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup",
            "--unshare-net", "--disable-userns", "--assert-userns-disabled", "--die-with-parent",
            "--new-session", "--cap-drop", "ALL", "--ro-bind", "/usr", "/usr"]
    for name in ("bin", "lib", "lib64", "sbin"):
        path = Path("/") / name
        if path.is_symlink():
            args += ["--symlink", os.readlink(path), str(path)]
        elif path.is_dir():
            args += ["--ro-bind", str(path), str(path)]
    package = Path(__file__).parent.parent
    args += ["--proc", "/proc", "--dev", "/dev", "--dir", "/etc", "--size", "16777216", "--tmpfs", "/tmp",
             "--ro-bind", str(socket_dir), "/p-ai-rpc", "--ro-bind", str(package / "scripts" / "bridge.mjs"), "/bridge.mjs",
             "--ro-bind", str(Path(__file__).with_name("runner.py")), "/runner.py",
             "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/tmp", "--setenv", "LANG", "C.UTF-8",
             "--chdir", "/tmp", "--", "/usr/bin/python3", "-I", "/runner.py", str(math.ceil(timeout_ms / 1000)),
             str(node), "--jitless", "--no-expose-wasm", "--max-old-space-size=64", "/bridge.mjs"]
    # 外层只收到固定环境与惰性 JSON，复用 runner 在隔离内展开，随机凭据不进入 argv。
    environment = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"}
    if token is not None:
        environment["P_AI_PROCESS_ENV"] = json.dumps({"P_AI_CELL_TOKEN": token})
    return ProcessLaunch(tuple(args), "/", environment)
