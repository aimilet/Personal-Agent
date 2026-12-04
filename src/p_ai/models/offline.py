"""提供明确标记的离线模型响应脚本，用于演示与确定性控制流测试。"""

import asyncio
from collections.abc import Callable, Sequence
import json
from typing import Any

from p_ai.models.base import ModelResponse
from p_ai.runtime.types import Message
from p_ai.common.validation import HarnessError, ProtocolError, json_object, json_snapshot

type ScriptResponse = str | dict[str, Any] | Callable[[dict[str, Any]], str | dict[str, Any]]


def request_view(messages: tuple[Message, ...]) -> dict[str, Any]:
    """为离线脚本投影实际可见消息，不读取隐藏 RunState，也不恢复已压缩的原始正文。"""
    result: dict[str, Any] = {"state": {"observations": [], "user_answers": []}}
    for message in messages:
        if message.role != "user":
            continue
        try:
            item = json_object(message.content, 4_194_304)
        except ProtocolError:
            result["state"]["user_answers"].append(message.content)
            continue
        if item.get("type") == "task":
            result["state"]["task"] = item["task"]
            result["project"] = item["project"]
        elif item.get("type") == "task_turn":
            result["state"]["task"] = item["task"]
            result["user_turn"] = item["turn"]
        elif item.get("type") == "delegated_task":
            result["state"]["task"] = item["task"]
            result["agent_id"] = item["agent_id"]
        elif item.get("type") == "agent_status":
            result.setdefault("agents", {})[item["agent"]["id"]] = item["agent"]
        elif item.get("type") in ("observation", "task_observation"):
            result["state"]["observations"].append(item["observation"])
        elif item.get("type") == "checkpoint":
            result["checkpoint"] = item
        elif item.get("type") == "reference_context":
            result["reference_context"] = item
        elif item.get("type") == "control":
            result["state"].update(item.get("state_update", {}))
            delegated = result["state"].get("tool_tasks", {}).get("delegated_task")
            if delegated:
                result["state"]["task"], result["agent_id"] = delegated["task"], delegated["agent_id"]
            result.update({key: value for key, value in item.items() if key not in ("type", "state_update")})
    return result


class ScriptedModel:
    """按脚本响应模型请求，不进行推理或访问任何模型服务。"""

    def __init__(self, responses: Sequence[ScriptResponse]) -> None:
        """保存独立的脚本序列，原始请求用于确认观测确实进入了后续决策。"""
        self._responses = list(responses)
        self.requests: list[tuple[Message, ...]] = []

    async def complete(self, messages: tuple[Message, ...]) -> ModelResponse:
        """每次调用消费一个响应；脚本用尽直接失败，不自动编造后续动作。"""
        await asyncio.sleep(0)
        index = len(self.requests)
        self.requests.append(messages)
        if index >= len(self._responses):
            raise HarnessError("script_exhausted", "离线模型响应脚本已用尽")
        response = self._responses[index]
        if callable(response):
            response = response(request_view(messages))
        if type(response) is str:
            return ModelResponse(response)
        return ModelResponse(json.dumps(json_snapshot(response), ensure_ascii=False))
