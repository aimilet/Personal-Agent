"""校验持久化扩展状态；会话层只恢复数据，不根据磁盘内容注册工具或启动服务。"""

from pathlib import PurePosixPath
import re
from typing import Any

from p_ai.common.validation import HarnessError, json_snapshot
from p_ai.mcp.catalog import validate_tool
from p_ai.sessions.journal import SessionError

EXTENSION_BYTES = 25_165_824
DOCUMENT_BYTES = 4_194_304


def require(valid: bool) -> None:
    """损坏状态只返回安全错误，禁止把原始正文或认证拼入异常。"""
    if not valid:
        raise SessionError("session_corrupt", "扩展状态的类型、标识、范围或容量无效")


def text(value: Any, limit: int, *, empty: bool = False) -> bool:
    """通用 JSON 校验已保证 UTF-8；此处检查字段含义和长度。"""
    return type(value) is str and (empty or bool(value)) and len(value.encode()) <= limit


def documents_size(documents: Any, maximum: int) -> int:
    """核对正文 ID、真实字节数和截断事实，返回计入共享输出额度的大小。"""
    require(type(documents) is dict)
    size = 0
    fields = {"document_id", "text", "total_bytes", "retained_bytes", "truncated"}
    for identifier, record in documents.items():
        require(re.fullmatch(r"d_[0-9a-f]{32}", identifier) is not None
                and type(record) is dict and set(record) == fields)
        require(record["document_id"] == identifier and type(record["text"]) is str
                and type(record["truncated"]) is bool
                and type(record["total_bytes"]) is int and 0 <= record["total_bytes"] <= 67_108_864
                and type(record["retained_bytes"]) is int)
        retained = len(record["text"].encode())
        require(record["retained_bytes"] == retained
                and (record["truncated"] or record["total_bytes"] == retained))
        size += retained + 512
    require(size <= min(DOCUMENT_BYTES, maximum))
    return size


def validate_skills(skills: Any) -> None:
    """读取范围必须有序且不重叠，完整加载状态不能缺少从零开始的正文。"""
    require(type(skills) is dict and len(skills) <= 256)
    fields = {"path", "revision", "ranges", "complete", "explicit"}
    for name, record in skills.items():
        require(text(name, 256) and type(record) is dict and set(record) == fields)
        require(text(record["path"], 4096) and PurePosixPath(record["path"]).is_absolute()
                and text(record["revision"], 64) and re.fullmatch(r"[0-9a-f]{64}", record["revision"]) is not None
                and type(record["complete"]) is bool and type(record["explicit"]) is bool
                and type(record["ranges"]) is list and 1 <= len(record["ranges"]) <= 4096)
        previous = -1
        for span in record["ranges"]:
            require(type(span) is list and len(span) == 2 and all(type(n) is int for n in span)
                    and previous < span[0] <= span[1] <= 65_536)
            previous = span[1]
        require(not record["complete"] or (len(record["ranges"]) == 1 and record["ranges"][0][0] == 0))


def validate_mcp(servers: Any) -> None:
    """目录只能恢复为经过同一 schema 规则校验的缓存，不能凭文件内容扩大连接清单。"""
    require(type(servers) is dict and len(servers) <= 16)
    for name, record in servers.items():
        require(re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name) is not None
                and type(record) is dict and set(record) == {"tools", "pages", "connections", "dirty"})
        require(type(record["tools"]) is dict and len(record["tools"]) <= 256
                and type(record["pages"]) is dict and set(record["pages"]).issubset({"tools", "resources", "templates", "prompts"})
                and type(record["connections"]) is int and 0 <= record["connections"] <= 100_000
                and type(record["dirty"]) is bool)
        for tool_name, tool in record["tools"].items():
            require(type(tool) is dict and tool.get("name") == tool_name)
            validate_tool(tool)
        for page in record["pages"].values():
            require(type(page) is dict and set(page) == {"cursor", "items", "next_cursor"})
            require(all(value is None or text(value, 2048) for value in (page["cursor"], page["next_cursor"]))
                    and type(page["items"]) is list and len(page["items"]) <= 256
                    and all(type(item) is dict for item in page["items"]))
        json_snapshot(record, 2_097_152)


def restore_extensions(value: Any, maximum: int) -> tuple[dict[str, Any], int]:
    """整体快照在修改资源前校验；返回数据与文档占用量供会话层原子安装。"""
    try:
        value = json_snapshot(value, EXTENSION_BYTES)
        require(type(value) is dict and set(value).issubset({"documents", "skills", "mcp"}))
        size = documents_size(value.get("documents", {}), maximum)
        validate_skills(value.get("skills", {}))
        validate_mcp(value.get("mcp", {}))
        return value, size
    except HarnessError as exc:
        raise SessionError("session_corrupt", "扩展状态校验失败，不能恢复运行") from exc
