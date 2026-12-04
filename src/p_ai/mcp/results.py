"""归一化 MCP 正文与业务错误，大结果保存引用；内容不会升级成系统指令。"""

import json
from typing import Any

from p_ai.context.resources import OutputBuffer, TaskResources, output_preview
from p_ai.tools.executor import ToolOutcome


def redact(value: Any, secrets: tuple[str, ...]) -> Any:
    """只处理外部数据正文，配置认证不进入模型和运行事件。"""
    if isinstance(value, str):
        for secret in sorted(set(secrets), key=len, reverse=True):
            if secret:
                value = value.replace(secret, "*" * len(secret))
        return value
    if isinstance(value, list):
        return [redact(item, secrets) for item in value]
    if isinstance(value, dict):
        return {redact(key, secrets): redact(item, secrets) for key, item in value.items()}
    return value


def text_view(value: Any) -> Any:
    """当前模型接口仅接收文本，二进制内容保存在正文引用中，不把 base64 当成图像理解。"""
    if isinstance(value, list):
        return [text_view(item) for item in value]
    if isinstance(value, dict):
        output = {key: text_view(item) for key, item in value.items() if key != "blob" and not (key == "data" and value.get("type") in {"image", "audio"})}
        if "blob" in value or ("data" in value and value.get("type") in {"image", "audio"}):
            output["binary_in_document"] = True
        return output
    return value


def save_result(resources: TaskResources, lease: object, limit: int, result: dict[str, Any],
                metadata: dict[str, Any], secrets: tuple[str, ...]) -> ToolOutcome:
    """保留完整额度内正文，以 isError 而非 HTTP 成功判断 MCP 工具的业务状态。"""
    result = redact(result, secrets)
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()
    buffer = OutputBuffer(limit)
    buffer.append(encoded)
    document = resources.save_document(lease, buffer.value().decode("utf-8", errors="replace"),
                                       total_bytes=len(encoded), truncated=bool(buffer.omitted_bytes))
    view = text_view(result)
    text = json.dumps(view, ensure_ascii=False, separators=(",", ":"))
    data = {**metadata, **document}
    if len(text.encode()) <= 9000:
        data["result"] = view
    else:
        data["preview"], _ = output_preview(text, reader="read_mcp_result")
        data["result_omitted"] = True
    failed = bool(result.get("isError") or "rpc_error" in result or "inputRequests" in result)
    code = "mcp_input_required" if "inputRequests" in result else "mcp_tool_error"
    return ToolOutcome("error" if failed else "success", data,
                       code if failed else None, "MCP 服务返回错误或要求未启用的输入交互，请查看保存结果" if failed else None)
