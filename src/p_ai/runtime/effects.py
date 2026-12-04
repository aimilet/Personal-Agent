"""可信宿主的逐调用效果对账；另存有来源观测，原 unknown 与原始参数不被改写。"""

from dataclasses import asdict
import hashlib
import json

from p_ai.common.validation import HarnessError, json_snapshot
from p_ai.runtime.types import Observation
from p_ai.security.policy import AccessKind, PermissionMode, PermissionRequest

HOST_EFFECT = "__host_effect__"


def fingerprint(value):
    """绑定完整冻结请求；证明不能移用到另一组参数或目的地。"""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def resolved_calls(loop):
    """只有宿主专用观测可解除对应门槛；模型不能注册或调用下划线开头的工具。"""
    return {item.arguments["call_id"] for item in (loop.state.observations if loop.state else [])
            if item.tool == HOST_EFFECT and item.status == "success" and set(item.arguments) == {"call_id"}
            and type(item.output) is dict and set(item.output) == {"request_hash", "evidence"}}


async def reconcile(loop):
    """仅在空闲恢复位置调用宿主只读核验器，其他未证明的 unknown 继续阻止后续副作用。"""
    if loop._active or loop.state is None or loop.effect_verifier is None:
        raise HarnessError("effect_verifier_unavailable", "效果对账需要空闲任务及宿主注册的核验器")
    from p_ai.runtime.tool_step import record_unknown
    record_unknown(loop)
    if loop.continuation.tool is not None:
        raise HarnessError("effect_reconcile_position", "先处理已保存的工具位置，再进行效果对账")
    resolved = resolved_calls(loop)
    observations = {item.call_id: item for item in [*loop.state.observations, *(loop.tasks.records.observations if loop.tasks else [])]}
    count = 0
    for call_id in dict.fromkeys(loop.continuation.unknown_calls):
        if call_id in resolved:
            continue
        observed = observations.get(call_id)
        if observed is None or observed.status != "unknown":
            continue
        prepared = loop.tools.prepare(observed.tool, observed.arguments)
        if prepared.tool.access not in (AccessKind.REMOTE, AccessKind.MCP):
            continue
        frozen = observed.output.get("request") if type(observed.output) is dict else None
        if type(frozen) is not dict:
            continue
        request = PermissionRequest(**{**frozen, "kind": AccessKind(frozen["kind"]), "mode": PermissionMode(frozen["mode"]),
            **{key: tuple(frozen[key]) for key in ("argv", "read_paths", "write_paths")}})
        scope = json.loads(request.arguments_json)
        if request.kind == AccessKind.MCP and scope.get("method") != "tools/call":
            continue  # 本接口仅核对工具调用；资源与提示请求保留 unknown，不伪装成无效冻结请求。
        # MCP 适配工具可能包装 server/name/arguments；由可信 scope 还原实际业务参数后比较。
        parameters = prepared.tool.scope(observed.arguments).get("parameters") if request.kind == AccessKind.MCP else None
        matching = (scope.get("arguments") == observed.arguments if request.kind == AccessKind.REMOTE
                    else scope.get("method") == "tools/call" and type(parameters) is dict
                    and scope.get("parameters") == parameters)
        if request.tool != observed.tool or request.kind != prepared.tool.access or not matching:
            raise HarnessError("invalid_effect_request", "已保存的外部请求与原观测不一致")
        proof = await loop.effect_verifier(observed, request)
        if proof is None:
            continue
        proof = json_snapshot(proof, 12288)
        if type(proof) is not dict or not proof:
            raise HarnessError("invalid_effect_proof", "宿主核验器须提供有界证据对象")
        item = Observation(loop.call_id(len(loop.state.observations) + 1), observed.step_id, HOST_EFFECT,
            {"call_id": call_id}, "success", {"request_hash": fingerprint(asdict(request)), "evidence": proof})
        loop.state.observations.append(item)
        loop.tools.resources.record_observation(asdict(item))
        loop.context.record_task_event({"type": "host_effect", "observation": asdict(item)}, item.call_id)
        loop.state.feedback = "宿主已只读核对该外部调用的效果，按核验证据继续；原始 unknown 保留，不要重发已生效动作。"
        loop._checkpoint("tool.effect_reconciled")
        count += 1
    return count
