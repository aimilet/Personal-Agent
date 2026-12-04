"""用脚本模型驱动真实文件和 CSV 工具，演示失败、过早完成被拒绝以及重规划。"""

from pathlib import Path
import tempfile
from typing import Any

from p_ai.tools.data import make_data_tools
from p_ai.context.manager import ContextLimits
from p_ai.runtime.events import EventSink
from p_ai.runtime.loop import AgentLoop
from p_ai.models.base import ModelClient
from p_ai.models.offline import ScriptedModel
from p_ai.runtime.types import CheckResult, CompletionCheck, RunLimits, RunState, Task

SALES_TEXT = "item;amount\nA;10.50\nB;20.00\nC;1.25\n"
STEPS = [
    {"id": "read", "description": "读取 sales.csv 的真实内容"},
    {"id": "sum", "description": "汇总 amount 列并确认记录数"},
    {"id": "report", "description": "交付总额与记录数"},
]


def progress(step_id: str, status: str, *evidence: str) -> dict[str, Any]:
    """构造演示用的进度消息，不直接修改 Agent 状态。"""
    return {"step_id": step_id, "status": status, "evidence_ids": list(evidence)}


def demo_model() -> ScriptedModel:
    """故意使用一次错误分隔符和一次错误完成声明，检验反馈闭环。"""
    def sum_call(context: dict[str, Any], delimiter: str) -> dict[str, Any]:
        """从模型实际收到的观测取文件内容，证明数据经过 Loop 回传。"""
        read = next(item for item in context["state"]["observations"] if item["call_id"] == "c1")
        return {"action": "call_tool", "step_id": "sum", "tool": "csv_total",
                "arguments": {"text": read["output"]["text"], "column": "amount", "delimiter": delimiter},
                "progress": [progress("read", "completed", "c1")]}

    return ScriptedModel([
        {"action": "plan", "steps": STEPS,
         "success_criteria": ["使用文件中的实际数据，报告 amount 总额和记录数"]},
        {"action": "call_tool", "step_id": "read", "tool": "read_text", "arguments": {"path": "sales.csv"}},
        lambda context: sum_call(context, ","),
        {"action": "propose_finish", "answer": "已完成，总额为 0。", "evidence_ids": ["c1"],
         "progress": [progress("sum", "completed", "c2"), progress("report", "completed", "c1")]},
        {"action": "update_plan", "reason": "必需检查指出没有成功的汇总结果，使用真实文件中的分号重新计算",
         "steps": STEPS, "progress": [progress("sum", "pending"), progress("report", "pending")]},
        lambda context: sum_call(context, ";"),
        {"action": "propose_finish", "answer": "sales.csv 共 3 条记录，amount 列总额为 31.75。",
         "evidence_ids": ["c1", "c3"],
         "progress": [progress("sum", "completed", "c3"), progress("report", "completed", "c3")]},
        {"approved": True, "feedback": "真实数据、记录数与交付总额均已满足要求"},
    ])


async def check_sales_result(state: dict[str, Any], candidate: dict[str, Any]) -> CheckResult:
    """独立检查真实数据来源及预先已知的样例总额，拒绝模型把失败当完成。"""
    reads = [item for item in state["observations"] if item["tool"] == "read_text"]
    totals = [item for item in state["observations"] if item["tool"] == "csv_total"]
    if not reads or not totals or reads[-1]["status"] != "success" or totals[-1]["status"] != "success":
        return CheckResult(False, "缺少成功的文件读取和 CSV 汇总结果")
    source, result = reads[-1], totals[-1]
    if source["output"]["text"] != SALES_TEXT or result["arguments"]["text"] != source["output"]["text"]:
        return CheckResult(False, "汇总输入必须来自真实读取的样例文件")
    if result["output"] != {"column": "amount", "row_count": 3, "total": "31.75"}:
        return CheckResult(False, "汇总结果与独立的样例预期不一致")
    if result["call_id"] not in candidate["evidence_ids"] or "31.75" not in candidate["answer"] or "3" not in candidate["answer"]:
        return CheckResult(False, "交付需要包含实际总额、记录数和对应证据")
    return CheckResult(True, "真实样例中 3 条记录的收入总额为 31.75")


async def run_demo(
    event_sink: EventSink | None = None, *, model: ModelClient | None = None,
    limits: RunLimits | None = None,
    context_limits: ContextLimits | None = None,
) -> RunState:
    """在私有临时目录中完成真实 I/O，可由离线脚本或调用者提供的真实模型驱动。"""
    with tempfile.TemporaryDirectory(prefix="p-ai-demo-") as directory:
        root = Path(directory)
        (root / "sales.csv").write_text(SALES_TEXT, encoding="utf-8", newline="")
        loop = AgentLoop(model if model is not None else demo_model(), make_data_tools(root),
                         event_sink=event_sink, limits=limits, context_limits=context_limits,
                         checks=(CompletionCheck("sales_correct", "实际文件的总额与记录数必须正确", check_sales_result),))
        return await loop.run(Task("读取 sales.csv，计算 amount 总额，告知记录数和总额。",
                                   constraints=("不修改源文件",),
                                   acceptance_criteria=("使用真实文件数据并给出准确总额与记录数",)))
