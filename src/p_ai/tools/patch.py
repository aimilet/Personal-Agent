"""把补丁变成经过完整预检的文件操作；逐文件保存事实，不承诺多文件事务或自动回滚。"""

from p_ai.common.validation import object_schema
from p_ai.security.policy import AccessKind
from p_ai.tools.executor import Tool, ToolError, ToolOutcome
from p_ai.tools.patch_parser import apply_hunks, parse_patch


def patch_tool(workspace, runtime):
    """复用 Workspace 的路径、版本和原子写入；新增删除也走同一权限范围。"""
    def scope(args):
        """冻结原始补丁和全部目标，避免只审批第一个文件。"""
        patches = parse_patch(args["patch"])
        if set(args["expected_revisions"]) != {patch.path for patch in patches}:
            raise ToolError("invalid_patch", "expected_revisions 必须恰好覆盖全部补丁目标")
        return {**args, "paths": [patch.path for patch in patches]}

    async def apply(args):
        """任何前置冲突发生时不写文件；写入中断返回逐文件效果供恢复检查。"""
        patches, prepared, resolved = parse_patch(args["patch"]), [], set()
        for patch in patches:
            path = workspace.path(patch.path, write=True).as_posix()
            if path in resolved:
                raise ToolError("invalid_patch", "多个补丁路径指向同一个实际文件")
            resolved.add(path)
            expected = args["expected_revisions"][patch.path]
            try:
                previous = workspace.read(patch.path)
            except ToolError as exc:
                if exc.code not in ("file_missing", "directory_missing"):
                    raise
                previous = None
            actual = previous.revision if previous else "missing"
            if actual != expected or (patch.operation == "add") != (actual == "missing"):
                raise ToolError("revision_conflict", "补丁目标的存在状态或版本已改变")
            content = None if patch.operation == "delete" else apply_hunks(previous.text() if previous else "", patch)
            if content is not None and len(content.encode()) > 1_048_576:
                raise ToolError("file_too_large", "补丁后的文件超过大小上限")
            prepared.append((patch, expected, content))
        call_id = runtime.current[0]
        records = [{"path": patch.path, "operation": patch.operation, "before": expected, "status": "prepared"}
                   for patch, expected, _ in prepared]
        runtime.records.patches[call_id] = records
        runtime.checkpoint("patch.prepared")
        for index, (patch, expected, content) in enumerate(prepared):
            record = records[index]
            record["status"] = "started"
            runtime.checkpoint("patch.started")
            try:
                result = (workspace.delete(patch.path, expected) if content is None
                          else workspace.write(patch.path, content, expected))
            except ToolError as exc:
                record.update(status="unknown" if exc.code in ("write_failed", "delete_failed") else "failed", error_code=exc.code)
                runtime.checkpoint("patch.failed")
                return ToolOutcome("error", {"files": records}, "patch_partial", "补丁未全部应用，请根据逐文件记录检查现场")
            record.update(status="applied", after=result["revision"])
            runtime.checkpoint("patch.applied")
        return {"files": records}

    return Tool("apply_patch", "通过严格文本补丁新增、修改、删除文件。必须提供所有目标的 SHA-256 expected_revisions，新文件为 missing。先完整预检，逐文件应用；部分失败需检查现场。",
        object_schema({"patch": {"type": "string", "minLength": 1, "maxLength": 12288},
                       "expected_revisions": {"type": "object", "minProperties": 1, "maxProperties": 16,
                           "propertyNames": {"maxLength": 512},
                           "additionalProperties": {"type": "string", "pattern": "^(missing|[0-9a-f]{64})$"}}},
                      ["patch", "expected_revisions"]), apply, AccessKind.PATCH, scope=scope)
