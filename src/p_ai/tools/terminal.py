"""声明命令会话和 stdin 的有界接口；实际进程和授权范围由 ProcessManager 管理。"""

from p_ai.common.validation import object_schema
from p_ai.security.policy import AccessKind
from p_ai.tools.executor import Tool


def terminal_tools(manager):
    """两项工具分别处理启动与后续控制，返回真实退出状态和原始流游标。"""
    path = {"type": "string", "minLength": 1, "maxLength": 512}
    wait = {"type": "integer", "minimum": 0, "maximum": 60_000}
    budget = {"type": "integer", "minimum": 1, "maximum": 4000}
    position = {"type": "integer", "minimum": 0, "maximum": 2 ** 53 - 1}
    command = object_schema({"argv": {"type": "array", "minItems": 1, "maxItems": 64,
                                      "items": {"type": "string", "maxLength": 2048}},
        "cmd": {"type": "string", "minLength": 1, "maxLength": 8192}, "cwd": path,
        "timeout_ms": {"type": "integer", "minimum": 100, "maximum": 86_400_000},
        "yield_time_ms": wait, "max_output_tokens": budget, "tty": {"type": "boolean"},
        "network": {"type": "boolean"}, "read_paths": {"type": "array", "items": path, "maxItems": 16},
        "write_paths": {"type": "array", "items": path, "maxItems": 16}}, [])
    command["oneOf"] = [{"required": ["cmd"]}, {"required": ["argv"]}]
    follow = object_schema({"session_id": {"type": "string", "pattern": "^p_[0-9a-f]{32}$"},
        "chars": {"type": "string", "maxLength": 8192}, "close_stdin": {"type": "boolean"},
        "terminate": {"type": "boolean"}, "yield_time_ms": wait, "max_output_tokens": budget,
        "cursor": object_schema({"stdout": position, "stderr": position}, ["stdout", "stderr"])}, ["session_id"])
    return [Tool("exec_command", "执行 cmd 或 argv（恰好一种）。yield_time_ms 只交还控制权；running 的进程必须用 write_stdin 继续读取。检查实际 exit_code；文件修改持续保留。", command,
                 manager.start, AccessKind.COMMAND, scope=manager.exec_scope),
            Tool("write_stdin", "按 session_id 继续原进程。空 chars 查询新增输出；输入不自动补换行，close_stdin 关闭输入，terminate 终止。不能把 running 当作成功。", follow,
                 manager.write, AccessKind.PROCESS, scope=manager.input_scope)]
