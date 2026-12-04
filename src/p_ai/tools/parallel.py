"""提供有界并行工具入口；子调用的授权、执行和持久事实由同一个任务运行时负责。"""

import asyncio
import json

from p_ai.common.validation import object_schema
from p_ai.tools.executor import Tool, ToolError


def parallel_tool(runtime):
    """先校验整个批次，只有宿主明确登记的只读/纯计算工具可进入并行执行。"""
    async def execute(args):
        """普通业务失败分别返回，取消或权限等待先收敛本批次再传播。"""
        calls = args["tool_uses"]
        if len(calls) > runtime.limits.max_parallel:
            raise ToolError("parallel_limit", "并行批次超过宿主上限")
        for call in calls:
            prepared = runtime.executor.prepare(call["name"], call["arguments"])
            if not prepared.tool.parallel_safe:
                raise ToolError("parallel_unsafe", "该工具未被宿主登记为可并行，只能单独调用")
        results = await asyncio.gather(*(runtime.child(call["name"], call["arguments"], index)
                                       for index, call in enumerate(calls)), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        # 单个子工具可以返回 16 KiB；外层按引用缩短，完整结果已独立保存。
        compact = []
        for result in results:
            if len(json.dumps(result, ensure_ascii=False).encode()) > 2000:
                compact.append({"call_id": result["call_id"], "status": result["status"],
                                "detail": "结果已保存，请用 read_observation 补读"})
            else:
                compact.append(result)
        return {"results": compact}
    item = object_schema({"name": {"type": "string", "maxLength": 64}, "arguments": {"type": "object"}}, ["name", "arguments"])
    return Tool("parallel_tools", "并行调用独立的宿主只读/纯计算工具，每项独立授权和保存结果。不能包含命令、写入、MCP 业务调用或嵌套编排。",
                object_schema({"tool_uses": {"type": "array", "minItems": 1, "maxItems": 16, "items": item}}, ["tool_uses"]), execute)
