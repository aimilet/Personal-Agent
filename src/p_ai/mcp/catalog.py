"""校验并分页呈现 MCP 目录，工具输入 schema 只允许本地引用且不会触发联网解析。"""

import json
from typing import Any

from jsonschema import Draft202012Validator, SchemaError

from p_ai.common.validation import bounded_text, json_snapshot
from p_ai.tools.executor import ToolError


def validate_tool(tool: dict[str, Any]) -> dict[str, Any]:
    """在工具调用之前检查整个声明，服务端注解不用于权限自动批准。"""
    tool = json_snapshot(tool, 32_768)
    bounded_text(tool.get("name"), "MCP 工具名称", 512)
    def visit(value):
        """禁止远程引用和远程动态引用，合法 $defs/本地 JSON Pointer 保留。"""
        if isinstance(value, dict):
            for key, item in value.items():
                if key in ("$ref", "$dynamicRef") and (type(item) is not str or not item.startswith("#")):
                    raise ToolError("invalid_mcp_schema", "MCP schema 只能引用本地定义")
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
    for key in ("inputSchema", "outputSchema"):
        if key == "outputSchema" and key not in tool:
            continue
        schema = tool.get(key)
        if type(schema) is not dict or schema.get("type") != "object":
            raise ToolError("invalid_mcp_schema", "MCP 工具必须声明 object schema")
        visit(schema)
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as exc:
            raise ToolError("invalid_mcp_schema", "MCP 工具 schema 无效") from exc
    return tool


def page_catalog(items: list[dict[str, Any]], offset: int, limit: int, category: str) -> dict[str, Any]:
    """只把名称和用途作为目录页给模型，详细 schema 通过 describe 工具按需加载。"""
    if offset > len(items):
        raise ToolError("invalid_offset", "MCP 目录偏移超过条目数量")
    page, size = [], 0
    for item in items[offset:offset + limit]:
        value = {key: item[key] for key in ("name", "title", "uri", "uriTemplate", "mimeType") if key in item}
        description = item.get("description", "")
        if description:
            value["description"] = description[:400]
            value["description_truncated"] = len(description) > 400
        if category == "tools":
            value["schema_available"] = True
        if category == "prompts":
            arguments = item.get("arguments", [])
            if len(arguments) > 32:
                raise ToolError("mcp_catalog_limit", "MCP 提示模板参数超过 32 项")
            value["arguments"] = [{"name": argument["name"], "required": argument.get("required", False),
                                   "description": argument.get("description", "")[:200]} for argument in arguments]
        encoded = len(json.dumps(value, ensure_ascii=False).encode())
        if encoded > 8000:
            raise ToolError("mcp_catalog_limit", "MCP 单个目录条目超过展示上限")
        if page and size + encoded > 8000:
            break
        page.append(value)
        size += encoded
    end = offset + len(page)
    return {"items": page, "total": len(items), "next_offset": end if end < len(items) else None}
