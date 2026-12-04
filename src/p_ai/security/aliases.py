"""识别已知工作区和受保护范围内的敏感硬链接，供文件工具与挂载遮罩共用。"""

import os
from pathlib import Path
import stat
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from p_ai.security.policy import PermissionPolicy


def linked_risks(policy: 'PermissionPolicy') -> dict[tuple[int, int], str]:
    """仅检查元数据，不读取秘密正文；不能确认完整范围时明确拒绝当前访问。"""
    from p_ai.security.policy import AccessDenied
    scope = policy._scope.get()
    roots = [policy.root, *policy.protected]
    if scope is not None:
        roots.extend(Path(path) for path in (*scope[0].read_paths, *scope[0].write_paths))
    roots = list(dict.fromkeys(roots))
    pending = [path for path in roots if not any(other in path.parents for other in roots)]
    risks: dict[tuple[int, int], str] = {}
    count = 0
    try:
        while pending:
            path = pending.pop()
            count += 1
            if count > 200_000:
                raise AccessDenied("inode_scan_limit", "硬链接检查的目录范围超过上限，请缩小工作区")
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                with os.scandir(path) as entries:
                    pending.extend(Path(entry.path) for entry in entries)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                key = (info.st_dev, info.st_ino)
                if policy.private(path):
                    risks[key] = "private"
                elif policy.sensitive(path) and risks.get(key) != "private":
                    risks[key] = "sensitive"
    except OSError as exc:
        raise AccessDenied("inode_scan_failed", "无法完成硬链接访问边界检查") from exc
    return risks
