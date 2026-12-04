"""固定中文场景演示建议闭环与一次性委托；离线脚本只服务演示，不作为真实模型失败的兜底。"""

from dataclasses import replace
import json
from pathlib import Path

from p_ai.common.validation import HarnessError
from p_ai.context.manager import ContextLimits
from p_ai.models.base import ModelResponse
from p_ai.models.offline import ScriptedModel
from p_ai.models.offline import request_view
from p_ai.runtime.task_types import ToolRuntimeLimits
from p_ai.runtime.types import RunLimits
from personal_assistant.application import Application
from personal_assistant.config import initialize
from personal_assistant.contracts import encode
from personal_assistant.integration import ExecutionProfile

PREFERENCE = "我旅游一直喜欢宽松一点，别每天换酒店。"
INTENTION = "假期可能去日本，行程还没定。"
FEEDBACK = "这个建议不错。"
WORK_REQUEST = "帮我做一个五天、少换酒店的日本行程方案，保存成 Markdown 文件。"
ITINERARY = "# 日本五天行程草案\n\n- 第 1-3 天：东京，同一家酒店\n- 第 4-5 天：京都，同一家酒店\n\n全程只换一次酒店。\n"


def empty_proposal(reply: str) -> dict:
    """演示和场景测试共享完整协议骨架，空列表代表没有应写入的业务变化。"""
    return {"reply": reply, "request_kind": "conversation", "memories": [],
            "matters": [], "suggestions": [], "feedback": None,
            "mandate": None, "mandate_matches": [], "mandate_changes": []}


def job_script() -> ScriptedModel:
    """离线后台工作脚本：计划、写产物、提出完成并通过核验，全部经过真实 AgentLoop 与工具执行。"""
    step = [{"step_id": "draft", "status": "completed", "evidence_ids": ["c1", "c2"]}]
    return ScriptedModel([
        {"action": "plan", "steps": [{"id": "draft", "description": "写出五天少换酒店的日本行程草案"}],
         "success_criteria": ["工作目录中有行程方案文件"]},
        {"action": "call_tool", "step_id": "draft", "tool": "write_file",
         "arguments": {"path": "itinerary.md", "content": ITINERARY, "expected_revision": "missing"}},
        {"action": "call_tool", "step_id": "draft", "tool": "declare_deliverables",
         "arguments": {"bindings": [{"id": "itinerary", "path": "itinerary.md"}]}},
        {"action": "propose_finish", "answer": "已写出五天行程草案：东京三晚、京都两晚，只换一次酒店。产物：itinerary.md",
         "evidence_ids": ["c1", "c2"], "progress": step},
        {"approved": True, "feedback": "产物已写入，满足少换酒店的要求"},
    ])


def offline_profile(model) -> ExecutionProfile:
    """演示与测试使用的执行参数；身份明确标为离线脚本，不能恢复真实模型的工作会话。"""
    return ExecutionProfile(model, {"model": "offline-script", "protocol": "offline", "binding": "offline"},
                            RunLimits(), ContextLimits(), {}, ToolRuntimeLimits(), ())


class DemoModel:
    """只识别三条固定演示消息，不能处理任意用户对话或冒充真实语义能力。"""

    def __init__(self):
        """调用数用于展示打开、重复消息和按钮反馈没有额外模型消耗。"""
        self.calls = 0

    async def complete(self, messages):
        """按当前事件生成确定提案，仍经过全部真实校验、事务和投递流程。"""
        self.calls += 1
        context = json.loads(messages[-1].content)
        text = context["event"]["text"]
        result = empty_proposal("已记下。")
        if text == PREFERENCE:
            result["reply"] = "记下了：旅行时偏好宽松行程，尽量少换酒店。"
            result["memories"] = [{
                "id": None, "expected_version": 0, "kind": "semantic", "subject": "user",
                "scope": "旅行", "content": "旅行偏好宽松行程，尽量少换酒店。",
                "basis": "stable_statement", "quote": text, "valid_until": None,
            }]
        elif text == INTENTION:
            result["reply"] = "先记为暂定意向，天数和预算还未确定。"
            result["matters"] = [{
                "ref": "trip", "id": None, "expected_version": 0, "title": "假期去日本",
                "scope": "旅行", "detail": "日期、天数和预算未确定。", "subject": "user",
                "intent": "tentative", "status": "active", "quote": text,
            }]
            result["suggestions"] = [{
                "matter_ref": "trip", "help_type": "planning",
                "text": "可以先确定天数和预算，再比较少换酒店的城市路线。",
                "reason": "用户有暂定旅行意向，并明确偏好宽松行程。",
                "relevance": "high", "importance": "normal", "not_before": None,
            }]
        elif text == WORK_REQUEST:
            matter = next(item for item in context["matters"] if item["title"] == "假期去日本")
            result.update(request_kind="work_request", reply="好的。")
            result["mandate"] = {
                "kind": "one_off", "title": "日本五天行程方案", "request": "做一个五天、尽量少换酒店的日本行程方案。",
                "quote": text, "matter_ref": matter["id"], "trigger": None, "work": True,
                "allow_reminders": False, "reminders": [],
                "deliverables": [{"id": "itinerary", "kind": "file", "required": True, "format": "markdown",
                                  "path": None, "source_event_id": context["event"]["id"], "quote": text,
                                  "contains": [], "reminder": None}],
            }
        elif text == FEEDBACK:
            result["reply"] = "记下这次对旅行规划建议的认可。"
            result["feedback"] = {
                "suggestion_id": context["conversation"]["suggestion_id"],
                "action": "accept", "quote": text, "until": None,
            }
        else:
            raise HarnessError("demo_input", "离线演示只支持固定场景，请使用 chat 接入真实模型")
        return ModelResponse(encode(result))


async def run_demo(root: Path) -> dict:
    """在独立数据目录运行真实 SQLite 时间线，并重开数据库验证已提交结果。"""
    if (root / "assistant.json").exists():
        raise HarnessError("demo_requires_fresh_directory", "演示需要新的数据目录，避免把脚本样本混入已有个人记忆")
    settings = replace(initialize(root), quiet_start_hour=0, quiet_end_hour=0, cooldown_seconds=0)
    model, worker = DemoModel(), job_script()
    async with Application(root, settings, model, background=False, profile=offline_profile(worker)) as app:
        first = await app.submit_message(PREFERENCE, event_key="demo_preference")
        await app.drain()
        if (await app.ingestion.event(first.event_id))["state"] != "applied":
            raise HarnessError("demo_failed", "固定偏好消息未成功应用")
        second = await app.submit_message(INTENTION, event_key="demo_intention")
        await app.drain()
        state = await app.ingestion.event(second.event_id)
        if state["state"] != "applied":
            raise HarnessError("demo_failed", "固定演示事件未成功应用")
        suggestions = await app.list_suggestions()
        if len(suggestions) != 1:
            raise HarnessError("demo_failed", "固定演示没有生成唯一建议")
        suggestion = suggestions[0]
        await app.delivery.displayed(suggestion["delivery_id"])
        before_open = model.calls
        conversation = await app.open_suggestion(suggestion["id"])
        reopened = await app.open_suggestion(suggestion["id"])
        if model.calls != before_open or reopened["id"] != conversation["id"]:
            raise HarnessError("demo_failed", "打开建议改变了模型调用或对话身份")
        repeated = await app.submit_message(INTENTION, event_key="demo_intention")
        await app.drain()
        if not repeated.duplicate or model.calls != before_open:
            raise HarnessError("demo_failed", "重复事件未正确去重")
        third = await app.submit_message(FEEDBACK, conversation_id=conversation["id"], event_key="demo_feedback")
        await app.drain()
        if (await app.ingestion.event(third.event_id))["state"] != "applied":
            raise HarnessError("demo_failed", "固定反馈消息未成功应用")
        await app.submit_feedback(suggestion["id"], "accept", event_key="demo_button")
        signal = await app.preference("planning", "旅行")
        if signal["samples"] != 1:
            raise HarnessError("demo_failed", "同一次选择的反馈被重复计数")
        jobs_before = len(await app.list_jobs())
        request = await app.submit_message(WORK_REQUEST, conversation_id=conversation["id"], event_key="demo_request")
        await app.drain()
        reply = (await app.ingestion.event(request.event_id))["reply"]
        jobs = await app.list_jobs()
        if jobs_before != 0 or len(jobs) != 1 or jobs[0]["state"] != "completed":
            raise HarnessError("demo_failed", "明确委托前出现了工作，或委托工作没有完成")
        job = await app.job(jobs[0]["id"])
        reference = request_view(worker.requests[0])["reference_context"]
        if not any("少换酒店" in item.get("text", "") for item in reference["items"] if item["layer"] == "long_term"):
            raise HarnessError("demo_failed", "后台工作没有收到相关记忆")
        notices = await app.list_notices()
        counts = (await app.status())["counts"]
    async with Application(root, settings, model, background=False, profile=offline_profile(job_script())) as restored:
        await restored.drain()
        memory = await restored.list_memories()
        restored_signal = await restored.preference("planning", "旅行")
        if (restored_signal != signal or len(memory) != 1 or model.calls != 4
                or (await restored.status())["counts"]["job_model_calls"] != worker_calls(worker)):
            raise HarnessError("demo_failed", "重开数据后状态不一致或重复调用了模型")
    return {"mode": "固定脚本；未调用云端模型", "suggestion": suggestion["text"],
            "conversation_id": conversation["id"], "model_calls": model.calls,
            "feedback_samples": signal["samples"], "preference_estimate": signal["estimate"],
            "duplicate_event_reused": repeated.event_id == second.event_id,
            "open_reused_conversation": reopened["id"] == conversation["id"],
            "jobs_before_request": jobs_before, "mandate_reply": reply, "job_state": job["state"],
            "artifacts": [item["path"] for item in job["artifacts"]], "job_model_calls": worker_calls(worker),
            "notices": [item["kind"] for item in notices], "restored": True, "counts": counts}


def worker_calls(model: ScriptedModel) -> int:
    """离线脚本的实际请求数，用于确认重开没有重放后台工作。"""
    return len(model.requests)
