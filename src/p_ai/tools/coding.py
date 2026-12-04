"""组装 coding 文件、搜索、编辑、命令和 Git 工具，将所有外部访问接入统一权限策略。"""

from pathlib import Path
from dataclasses import replace
import json
import sys
from typing import Any

from p_ai.security.policy import AccessKind, ApprovalHandler, PermissionMode, PermissionPolicy
from p_ai.context.resources import TaskResources
from p_ai.security.sandbox import BubblewrapSandbox
from p_ai.tools.executor import Admission, Tool, ToolError, ToolExecutor
from p_ai.common.validation import object_schema
from p_ai.tools.workspace import MAX_FILE_BYTES, MAX_SEARCH_BYTES, Workspace, text_page
from p_ai.runtime.tasks import ToolTaskRuntime
from p_ai.runtime.task_types import ToolRuntimeLimits
from p_ai.tools.terminal import terminal_tools
from p_ai.tools.patch import patch_tool
from p_ai.tools.parallel import parallel_tool
from p_ai.tools.interaction import question_tool


PATH = {"type": "string", "minLength": 1, "maxLength": 512}
OFFSET = {"type": "integer", "minimum": 0, "maximum": 67_108_864}
LIMIT = {"type": "integer", "minimum": 1, "maximum": 4000}
REVISION = {"type": "string", "pattern": "^[0-9a-f]{64}$"}


def make_coding_tools(
    workspace: Path, *, protected_paths: tuple[Path, ...] = (), approve: ApprovalHandler | None = None,
    resources: TaskResources | None = None,
    mode: PermissionMode | str = PermissionMode.DEFAULT,
    tool_runtime: ToolRuntimeLimits | None = None,
    admission: Admission | None = None,
) -> ToolExecutor:
    """面向 Linux/WSL；默认沙箱内读写与命令自动执行，扩展范围没有答复则等待批准。

    admission 由可信宿主注册，在每次 handler 调用前核对业务状态，不改变原权限与沙箱。
    """
    if sys.platform != "linux":
        raise ValueError("coding 文件与沙箱工具目前只支持 Linux/WSL")
    permissions = PermissionPolicy(workspace, protected_paths=protected_paths, mode=mode)
    files = Workspace(permissions)
    resources = resources if resources is not None else TaskResources()
    sandbox = BubblewrapSandbox(files, resources)
    runtime = ToolTaskRuntime(sandbox, tool_runtime or ToolRuntimeLimits())

    async def read_file(arguments: dict[str, Any]) -> dict[str, object]:
        """返回文本页与整个文件的版本，后续编辑必须引用这个版本。"""
        content = files.read(arguments["path"])
        return resources.register_file(files.path(arguments["path"]).as_posix(), content.revision,
                                       text_page(content.text(), arguments.get("offset", 0), arguments.get("limit", 4000)),
                                       force=arguments.get("refresh", False))

    async def list_directory(arguments: dict[str, Any]) -> dict[str, object]:
        """分页返回允许访问的目录项，不把省略的内容当作完整结果。"""
        entries = files.entries(arguments.get("path", "."))
        offset, limit = int(arguments.get("offset", 0)), int(arguments.get("limit", 50))
        if offset > len(entries):
            raise ToolError("invalid_offset", "目录偏移超过条目数，请重新读取")
        # 路径长度也受预算约束，不能只按条目数量估算 JSON 大小。
        page, size = [], 0
        for entry in entries[offset:offset + limit]:
            entry_size = len(json.dumps(entry, ensure_ascii=False).encode("utf-8")) + 1
            if size + entry_size > 10_000:
                break
            size += entry_size
            page.append(entry)
        end = offset + len(page)
        return {"entries": page, "next_offset": end if end < len(entries) else None, "total_entries": len(entries)}

    async def search_code(arguments: dict[str, Any]) -> dict[str, object]:
        """逐行进行字面全文搜索，不编译模型正则；返回行号、字符偏移和明确的跳过数量。"""
        query = arguments["query"]
        if any(char in query for char in ("\x00", "\n", "\r")):
            raise ToolError("invalid_search", "搜索文本不能包含 NUL 或换行")
        sensitive = arguments.get("case_sensitive", True)
        needle = query if sensitive else query.casefold()
        offset, limit = int(arguments.get("offset", 0)), int(arguments.get("limit", 20))
        matches, total, skipped, scanned, size = [], 0, 0, 0, 0
        async for entry in files.files(arguments.get("path", "."), include_ignored=arguments.get("include_ignored", False)):
            if int(entry["bytes"]) > MAX_FILE_BYTES:
                skipped += 1
                continue
            content = files.read(str(entry["path"]))
            scanned += len(content.data)
            if scanned > MAX_SEARCH_BYTES:
                raise ToolError("search_too_large", "搜索总量超过 64 MiB，请缩小目录范围")
            try:
                text = content.text()
            except ToolError as exc:
                if exc.code != "not_text_file":
                    raise
                skipped += 1
                continue
            character_offset = 0
            for line_number, line in enumerate(text.splitlines(keepends=True), 1):
                candidate = line if sensitive else line.casefold()
                if needle in candidate:
                    if total >= offset and len(matches) < limit and size < 6500:
                        excerpt = text_page(line, limit=240)
                        item = {"path": entry["path"], "line": line_number, "offset": character_offset,
                                "text": excerpt["text"], "line_truncated": excerpt["next_offset"] is not None}
                        item_size = len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 1
                        if size + item_size <= 10_000:
                            matches.append(item)
                            size += item_size
                    total += 1
                character_offset += len(line)
        if offset > total:
            raise ToolError("invalid_offset", "搜索偏移超过匹配数，请重新搜索")
        end = offset + len(matches)
        return {"matches": matches, "total_matching_lines": total, "next_offset": end if end < total else None,
                "skipped_nontext_or_large_files": skipped, "searched_bytes": scanned}

    async def write_file(arguments: dict[str, Any]) -> dict[str, object]:
        """新增或整体替换文件；missing 才能创建父目录和新文件。"""
        result = files.write(arguments["path"], arguments["content"], arguments["expected_revision"])
        resources.invalidate_file(str(result["path"]))
        return result

    async def edit_file(arguments: dict[str, Any]) -> dict[str, object]:
        """精确替换指定次数的文本，版本或匹配数不符时不写入。"""
        previous = files.read(arguments["path"])
        if previous.revision != arguments["expected_revision"]:
            raise ToolError("revision_conflict", "文件版本与读取结果不一致，请重新读取后编辑")
        text = previous.text()
        old, new = arguments["old_text"], arguments["new_text"]
        count = text.count(old)
        if count != arguments.get("expected_matches", 1):
            raise ToolError("match_conflict", "待替换文本的匹配次数不符合预期，请重新定位")
        result = files.write(arguments["path"], text.replace(old, new), previous.revision)
        resources.invalidate_file(str(result["path"]))
        return {**result, "replacements": count}

    async def read_output(arguments: dict[str, Any]) -> dict[str, object]:
        """按任务内引用补读命令输出，不经过 Shell，也不重新执行命令。"""
        record = resources.output(arguments["output_id"])
        stream = arguments.get("stream", "stdout")
        content = getattr(record, stream).decode("utf-8", errors="replace")
        return {**record.metadata(), "stream": stream,
                **text_page(content, arguments.get("offset", 0), arguments.get("limit", 4000))}

    async def read_observation(arguments: dict[str, Any]) -> dict[str, object]:
        """恢复摘要中引用的原始观测页，校验状态仍以原始记录为准。"""
        return {"source_call_id": arguments["call_id"],
                **text_page(resources.observation(arguments["call_id"]), arguments.get("offset", 0),
                            arguments.get("limit", 4000))}

    async def list_loaded_context(arguments: dict[str, Any]) -> dict[str, object]:
        """分页查看文件加载范围和最近读取版本；不会将登记当作磁盘当前状态。"""
        records = resources.loaded_files()
        offset = int(arguments.get("offset", 0))
        if offset > len(records):
            raise ToolError("invalid_offset", "加载登记偏移超过记录数量")
        page, size = [], 0
        for record in records[offset:offset + 20]:
            length = len(json.dumps(record, ensure_ascii=False).encode("utf-8"))
            if size + length > 10_000:
                break
            page.append(record)
            size += length
        end = offset + len(page)
        return {"files": page, "next_offset": end if end < len(records) else None,
                "metadata_evicted": resources.evicted_file_records}

    async def bootstrap() -> dict[str, object]:
        """初始只提供有界目录入口和小型项目规则，其余正文交给搜索和读取工具。"""
        entries, size = [], 0
        all_entries = files.entries(".")
        for entry in all_entries[:30]:
            length = len(json.dumps(entry, ensure_ascii=False).encode("utf-8"))
            if size + length > 4000:
                break
            entries.append(entry)
            size += length
        result: dict[str, object] = {"root_entries": entries, "entries_truncated": len(entries) < len(all_entries)}
        if any(entry["path"] == "AGENTS.md" and entry["type"] == "file" for entry in all_entries):
            instructions = files.read("AGENTS.md")
            if len(instructions.data) <= 4096:
                result["project_instructions"] = resources.register_file(
                    "AGENTS.md", instructions.revision, text_page(instructions.text(), limit=4000))
            else:
                result["project_instructions"] = {"path": "AGENTS.md", "requires_read": True,
                                                  "reason": "项目规则超过初始加载预算，请按需分页读取"}
        return result

    async def git_diff(arguments: dict[str, Any]) -> dict[str, object]:
        """自动允许的固定只读检查，与模型提出的任意命令分开执行。"""
        return await sandbox.git_diff(arguments.get("path", "."), arguments.get("staged", False),
                                      arguments.get("offset", 0), arguments.get("limit", 4000), tuple(arguments.get("read_paths", ())))

    registered = [
        Tool("read_file", "读取 UTF-8 文件，最多 1 MiB；按字符分页，revision 用于编辑。同一可见版本和范围返回已有引用，refresh=true 强制重新加载正文。",
             object_schema({"path": PATH, "offset": OFFSET, "limit": LIMIT, "refresh": {"type": "boolean"}}, ["path"]),
             read_file, AccessKind.READ, inspection=True),
        Tool("list_directory", "分页查看目录，依赖目录和链接可见；宿主私有路径不公开，显式访问外部或敏感路径需要批准。",
             object_schema({"path": PATH, "offset": OFFSET,
                            "limit": {"type": "integer", "minimum": 1, "maximum": 100}}, []),
             list_directory, AccessKind.READ, inspection=True),
        Tool("search_code", "递归字面全文搜索 UTF-8 代码。默认跳过依赖和构建目录；指定该目录或 include_ignored=true 可搜索。敏感路径需批准，文件上限 1 MiB。",
             object_schema({"path": PATH, "query": {"type": "string", "minLength": 1, "maxLength": 256},
                            "case_sensitive": {"type": "boolean"}, "offset": OFFSET,
                            "include_ignored": {"type": "boolean"},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 30}}, ["query"]),
             search_code, AccessKind.READ, inspection=True),
        Tool("write_file", "创建或整体写入文件。新建用 expected_revision=missing，修改须用 read_file 返回的 revision。自动创建新文件的父目录。",
             object_schema({"path": PATH, "content": {"type": "string", "maxLength": 8192},
                            "expected_revision": {"type": "string", "pattern": "^(missing|[0-9a-f]{64})$"}},
                           ["path", "content", "expected_revision"]), write_file, AccessKind.WRITE),
        Tool("edit_file", "按读取版本精确替换文本；默认必须匹配一次。版本或次数不符即拒绝，请重新读取。",
             object_schema({"path": PATH, "expected_revision": REVISION,
                            "old_text": {"type": "string", "minLength": 1, "maxLength": 8192},
                            "new_text": {"type": "string", "maxLength": 8192},
                            "expected_matches": {"type": "integer", "minimum": 1, "maximum": 100}},
                           ["path", "expected_revision", "old_text", "new_text"]), edit_file, AccessKind.WRITE),
        Tool("git_diff", "查看根目录普通 Git 仓库的状态与差异；staged=true 查看暂存区。返回文本可分页，未跟踪文件需另行读取。",
             object_schema({"path": PATH, "staged": {"type": "boolean"}, "offset": OFFSET, "limit": LIMIT,
                            "read_paths": {"type": "array", "items": PATH, "maxItems": 16}}, []),
             git_diff, AccessKind.READ, inspection=True),
        Tool("read_output", "按 output_id 分页补读当前任务保存的 stdout/stderr，offset/limit 为保存文本字符数；retention_truncated=true 时硬上限外的中间部分无法恢复。",
             object_schema({"output_id": {"type": "string", "pattern": "^o_[0-9a-f]{32}$"},
                            "stream": {"enum": ["stdout", "stderr"]}, "offset": OFFSET, "limit": LIMIT}, ["output_id"]),
             read_output, AccessKind.READ),
        Tool("read_observation", "按 call_id 补读当前任务的真实观测，包含压缩前记录；不会重跑原始工具。",
             object_schema({"call_id": {"type": "string", "pattern": "^(c[0-9]{1,4}|[se]_[0-9a-f]{32}|a_[0-9a-f]{32}_c[0-9]{1,4})$"},
                            "offset": OFFSET, "limit": LIMIT}, ["call_id"]), read_observation, AccessKind.READ),
        Tool("list_loaded_context", "查看已加载文件的路径、版本、范围和当前上下文可见性；记录不保证磁盘文件尚未变化。",
             object_schema({"offset": OFFSET}, []), list_loaded_context, AccessKind.READ),
    ]
    registered = [replace(tool, parallel_safe=True) if tool.access == AccessKind.READ else tool for tool in registered]
    registered += [*terminal_tools(runtime.processes), patch_tool(files, runtime), parallel_tool(runtime), question_tool(runtime)]
    if runtime.limits.script_enabled:
        from p_ai.tools.scripts import script_tools
        registered += script_tools(runtime)
    executor = ToolExecutor(registered, permissions=permissions, approve=approve, resources=resources,
                            bootstrap=bootstrap, runtime=runtime, admission=admission)
    runtime.executor = executor
    return executor
