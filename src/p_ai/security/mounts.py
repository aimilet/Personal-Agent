"""构造真实工作区的 bubblewrap 挂载；审批提供范围，命名空间强制执行范围。"""

import asyncio
import os
from pathlib import Path
import stat

from p_ai.common.validation import HarnessError
from p_ai.security.policy import PermissionPolicy, PermissionRequest


def _covered(path: Path, roots: tuple[str, ...]) -> bool:
    """额外文件授权只覆盖文件，目录授权覆盖其后代。"""
    return any(path == Path(root) or (Path(root).is_dir() and Path(root) in path.parents) for root in roots)


async def sandbox_arguments(policy: PermissionPolicy, request: PermissionRequest, masks: Path,
                            *, readonly: bool = False) -> list[str]:
    """只映射固定工作区和明确批准的额外路径，cd 不会改变这些挂载。"""
    args = ["--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup",
            "--disable-userns", "--assert-userns-disabled", "--die-with-parent", "--new-session",
            "--cap-drop", "ALL", "--ro-bind", "/usr", "/usr"]
    if not request.network:
        args.append("--unshare-net")
    for name in ("bin", "lib", "lib64", "sbin"):
        path = Path("/") / name
        if path.is_symlink():
            args += ["--symlink", os.readlink(path), str(path)]
        elif path.is_dir():
            args += ["--ro-bind", str(path), str(path)]
    args += ["--proc", "/proc", "--dev", "/dev", "--dir", "/etc", "--size", "134217728", "--tmpfs", "/tmp"]
    if request.network:
        for name in ("resolv.conf", "hosts", "nsswitch.conf", "ssl/certs"):
            path = Path("/etc") / name
            if path.exists():
                args += ["--ro-bind", str(path.resolve()), str(path)]
    mounts: dict[Path, bool] = {policy.root: not readonly}
    for paths, writable in ((request.read_paths, False), (request.write_paths, not readonly)):
        for value in paths:
            path = Path(value)
            if path == Path("/") or any(path == Path(item) or Path(item) in path.parents for item in ("/proc", "/dev", "/sys")):
                raise HarnessError("unsupported_sandbox_scope", "受限后端不挂载整机根目录或内核接口；需要时显式选择 full 模式")
            if not path.exists():
                raise HarnessError("missing_sandbox_scope", "额外授权路径必须已经存在")
            if not path.is_relative_to(policy.root):
                mounts[path] = mounts.get(path, False) or writable
    # 父目录的只读挂载先装入，再挂工作区/可写范围，避免父挂载遮住连续工作区。
    roots = sorted(mounts, key=lambda path: (mounts[path], len(path.parts), str(path)))
    for path in roots:
        args += ["--bind" if mounts[path] else "--ro-bind", str(path), str(path)]
    empty_file, empty_dir = masks / "denied-file", masks / "denied-dir"
    empty_file.touch(mode=0o000)
    empty_dir.mkdir(mode=0o000)
    count = 0
    seen = set()
    for root in roots:
        pending = [root]
        while pending:
            path = pending.pop()
            if path in seen:
                continue
            seen.add(path)
            count += 1
            if count % 128 == 0:
                await asyncio.sleep(0)
            if count > 200_000:
                raise HarnessError("sandbox_tree_limit", "工作区条目超过受限后端的检查上限")
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode):
                continue  # 目标只有处于已挂载范围内才可访问。
            private = policy.private(path) or (stat.S_ISREG(info.st_mode) and policy.private_inode(info))
            sensitive = policy.sensitive(path) or policy.inode_risk(info) == "sensitive"
            granted_read = _covered(path, (*request.read_paths, *request.write_paths))
            denied = private or (sensitive and not granted_read)
            special = not stat.S_ISDIR(info.st_mode) and not stat.S_ISREG(info.st_mode)
            if denied or (special and (not request.network or not stat.S_ISSOCK(info.st_mode))):
                source = empty_dir if stat.S_ISDIR(info.st_mode) else empty_file
                args += ["--ro-bind", str(source), str(path)]
                continue
            if sensitive and granted_read and not _covered(path, request.write_paths):
                args += ["--ro-bind", str(path), str(path)]
            elif stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                # 不能通过工作区内的硬链接改写范围外同一 inode；文件工具可原子替换本地链接。
                args += ["--ro-bind", str(path), str(path)]
            if stat.S_ISDIR(info.st_mode):
                with os.scandir(path) as entries:
                    pending.extend(Path(entry.path) for entry in entries)
    paths = f"{policy.root}/.venv/bin:{policy.root}/node_modules/.bin:/usr/bin:/bin:/usr/sbin:/sbin"
    args += ["--clearenv", "--setenv", "PATH", paths, "--setenv", "HOME", "/tmp",
             "--setenv", "TMPDIR", "/tmp", "--setenv", "LANG", "C.UTF-8", "--setenv", "LC_ALL", "C.UTF-8",
             "--setenv", "GIT_CONFIG_NOSYSTEM", "1", "--setenv", "GIT_CONFIG_GLOBAL", "/dev/null",
             "--setenv", "GIT_TERMINAL_PROMPT", "0", "--setenv", "GIT_OPTIONAL_LOCKS", "0",
             "--chdir", request.resolved_path]
    return args
