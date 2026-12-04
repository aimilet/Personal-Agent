"""通过固定 Git 命令查看连续工作区，禁用外部转换和写入，结果按权限与长度过滤。"""

import json
from pathlib import Path
import re
from typing import TYPE_CHECKING

from p_ai.security.policy import AccessDenied, AccessKind, PermissionRequest
from p_ai.tools.executor import ToolError
from p_ai.tools.workspace import text_page

if TYPE_CHECKING:
    from p_ai.security.sandbox import BubblewrapSandbox


async def inspect_diff(backend: 'BubblewrapSandbox', path: str, staged: bool, offset: int,
                       limit: int, read_paths: tuple[str, ...]) -> dict[str, object]:
    """实际 Git 负责仓库格式与 worktree 解析，外部元数据必须在用户批准的挂载内。"""
    workspace = backend.workspace
    selected = workspace.permissions.check(path)
    request = PermissionRequest('git_diff', AccessKind.READ, '.', resolved_path=str(workspace.root), directory=True,
                                read_paths=tuple(str(workspace.permissions.resolve(item)) for item in read_paths),
                                mode=workspace.permissions.mode)
    prefix = ('/usr/bin/git', '--no-pager', '--no-optional-locks', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null',
              '-c', 'status.renames=false')
    config = await backend.execute((*prefix, 'config', '--includes', '--null', '--name-only', '--get-regexp',
                                    r'^filter\..*\.(clean|smudge|process|required)$'), request, readonly=True)
    if config.exit_code not in (0, 1) or config.output_truncated or config.timed_out:
        raise ToolError('git_failed', '无法读取有界的 Git 配置名称')
    overrides = []
    for raw in config.stdout.split(b'\0'):
        if not raw:
            continue
        try:
            key = raw.decode('utf-8')
        except UnicodeError as exc:
            raise ToolError('git_failed', 'Git 配置名称不是 UTF-8') from exc
        if not re.fullmatch(r'filter\.[^\x00-\x1f]{1,256}\.(clean|smudge|process|required)', key):
            raise ToolError('git_failed', 'Git 过滤器配置名称无效')
        suffix = key.rsplit('.', 1)[1]
        value = '/usr/bin/cat' if suffix in ('clean', 'smudge') else 'false' if suffix == 'required' else ''
        overrides += ['-c', key + '=' + value]
    prefix = (*prefix, *overrides)
    top = await backend.execute((*prefix, 'rev-parse', '--show-toplevel'), request, readonly=True)
    if top.exit_code or top.timed_out:
        raise ToolError('not_git_repository', '工作区不是可访问的 Git 工作树，外部元数据需要 read_paths 授权')
    root = Path(top.stdout.decode('utf-8').strip())
    status = await backend.execute((*prefix, 'status', '--porcelain=v1', '-z', '--untracked-files=all',
                                    '--ignore-submodules=all'), request, readonly=True, output_limit=1_048_576)
    if status.exit_code or status.timed_out or status.output_truncated:
        raise ToolError('git_failed', '无法读取完整且有界的 Git 状态')
    changes = []
    paths = []
    for record in status.stdout.split(b'\0'):
        if not record:
            continue
        try:
            relative = record[3:].decode('utf-8')
            target = (root / relative).resolve()
            workspace.permissions.check(str(target))
        except (UnicodeError, AccessDenied):
            continue
        if target != selected and selected not in target.parents:
            continue
        display = str(target.relative_to(workspace.root)) if target.is_relative_to(workspace.root) else str(target)
        changes.append({'path': display, 'status': record[:2].decode('ascii')})
        if record[:2] != b'??':
            paths.append(':(literal)' + relative)
    text = ''
    if paths:
        diff = await backend.execute((*prefix, '-C', str(root), 'diff', '--no-ext-diff', '--no-textconv', '--no-renames',
                                      '--no-color', '--ignore-submodules=all', *(("--cached",) if staged else ()), '--', *paths),
                                     request, readonly=True, output_limit=2_097_152)
        if diff.exit_code or diff.timed_out or diff.output_truncated:
            raise ToolError('git_diff_too_large', 'Git 差异未完整读取，请缩小范围')
        text = diff.stdout.decode('utf-8', errors='replace')
    visible, size = [], 0
    for item in changes[:30]:
        length = len(json.dumps(item, ensure_ascii=False).encode('utf-8')) + 1
        if size + length > 6000:
            break
        visible.append(item)
        size += length
    return {'staged': staged, 'changes': visible, 'changes_truncated': len(visible) < len(changes),
            'untracked_note': '未跟踪文件通过 read_file 查看正文', **text_page(text, offset, limit)}
