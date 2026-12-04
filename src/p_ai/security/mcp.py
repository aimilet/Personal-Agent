"""把宿主配置的 MCP 目的地和进程范围转换为统一审批请求，不信任服务器权限提示。"""

from dataclasses import replace
import json

from p_ai.security.policy import AccessKind, PermissionDecision, PermissionMode, PermissionPolicy, PermissionRequest


def inspect_mcp(policy: PermissionPolicy, tool: str, scope: dict) -> tuple[PermissionRequest, PermissionDecision]:
    """本地服务器沿用命令沙箱权限，HTTP 每次调用均属于外部访问。"""
    if scope["transport"] == "stdio":
        args = {key: scope[key] for key in ("argv", "cwd", "network", "read_paths", "write_paths", "timeout")}
        request, decision = policy.inspect(tool, AccessKind.COMMAND, args)
    else:
        request = PermissionRequest(tool, AccessKind.MCP, ".", timeout=scope["timeout"],
                                    resolved_path=str(policy.root), directory=True, network=True, mode=policy.mode)
        decision = (PermissionDecision("allow") if policy.mode == PermissionMode.FULL else
                    PermissionDecision("ask", "approval_required", "访问远程 MCP 服务需要本次调用的明确批准"))
    if scope["method"] == "tools/call" and not scope.get("catalog_ready"):
        decision = PermissionDecision("deny", "mcp_tool_not_discovered", "先通过 mcp_list 发现工具，再查看参数定义后调用")
    return replace(request, kind=AccessKind.MCP, arguments_json=json.dumps(scope, ensure_ascii=False, sort_keys=True)), decision
