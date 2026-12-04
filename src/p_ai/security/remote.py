"""将宿主注册的 HTTPS 服务操作冻结为远程权限请求；不将 REST 操作伪装成本地文件或 MCP。"""

import json
from urllib.parse import urlsplit

from p_ai.common.validation import HarnessError, bounded_text, json_snapshot
from p_ai.security.policy import AccessKind, PermissionRequest, PermissionDecision, PermissionMode


def inspect_remote(policy, tool, value):
    """连接、目标、完整业务参数和授权版本同时冻结，模型不能通过普通路径字段扩张网络权限。"""
    value = json_snapshot(value, 32768)
    if (type(value) is not dict or set(value) != {"connection", "endpoint", "operation", "object_id", "write", "arguments", "authority"}
            or type(value["write"]) is not bool or type(value["arguments"]) is not dict or type(value["authority"]) is not dict):
        raise HarnessError("invalid_remote_scope", "远程操作范围格式无效")
    for name in ("connection", "operation", "object_id", "endpoint"):
        bounded_text(value[name], "远程范围字段", 4096)
    parsed = urlsplit(value["endpoint"])
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query
            or parsed.fragment or any(ord(c) < 33 or ord(c) == 127 for c in value["endpoint"])):
        raise HarnessError("invalid_remote_scope", "远程服务必须为不含凭据的固定 HTTPS 端点")
    request = PermissionRequest(tool, AccessKind.REMOTE, value["endpoint"], resolved_path=value["endpoint"],
                                network=True, mode=policy.mode, arguments_json=json.dumps(value, ensure_ascii=False, sort_keys=True))
    decision = (PermissionDecision("allow") if policy.mode == PermissionMode.FULL else
                PermissionDecision("ask", "approval_required", "等待当前远程操作范围的明确授权"))
    return request, decision
