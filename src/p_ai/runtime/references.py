"""宿主参考资料更新与补读；资料先持久排队，再在 Loop 安全边界替换，原工具事实及预算保留。"""

from dataclasses import asdict
import json

from p_ai.common.validation import HarnessError, object_schema
from p_ai.runtime.reference_types import MAX_INPUT_VERSION, ReferenceContext, copy_reference, reference_id
from p_ai.runtime.types import RunStatus
from p_ai.tools.executor import Tool, ToolError


class InputSuperseded(Exception):
    """旧请求被宿主资料更新取代；这是继续决策的控制信号，不是工作失败或新的调用预算。"""


def advance_input(loop) -> int:
    """统一用户答复、代理更新与参考更新的有效输入版本，未启用工具运行时同样生效。"""
    state = loop._current()
    if state.input_version >= MAX_INPUT_VERSION:
        raise HarnessError("input_version_limit", "当前轮输入版本达到上限")
    state.input_version += 1
    return state.input_version


def queue_reference(loop, reference: ReferenceContext) -> bool:
    """只接受单调新修订；相同快照重送不计版本、不产生模型请求，冲突直接拒绝。"""
    state, value = loop._current(), copy_reference(reference)
    if value is None or state.status == RunStatus.COMPLETED:
        raise HarnessError("reference_update_unavailable", "已完成工作不能更新参考资料，请在新任务轮次提供资料")
    if loop._storage_failed:
        raise HarnessError("session_io", "会话存储已失效，不能提交资料更新")
    previous = state.pending_reference or state.reference_context
    if previous is not None and value.revision <= previous.revision:
        if asdict(value) == asdict(previous):
            return False
        raise HarnessError("stale_reference", "资料更新必须使用更高修订，同一修订不能对应不同内容")
    advance_input(loop)
    state.pending_reference = value
    loop._checkpoint("reference.queued")
    loop._reference_wake.set()
    if loop.tasks is not None:
        loop.tasks.wake.set()
        if loop.tasks.broker is not None and hasattr(loop.tasks.broker, "invalidate"):
            loop.tasks.broker.invalidate()
    if loop.agents is not None and loop is loop.agents.root:
        loop.agents.queue_reference_children(value)
    return True


def apply_reference(loop) -> bool:
    """替换当前数据视图并使旧候选失效；已开始工具继续收敛，未开始工具由统一版本门拒绝。"""
    state = loop._current()
    value = state.pending_reference
    if value is None:
        return False
    previous = state.reference_context.revision if state.reference_context else None
    state.reference_context, state.pending_reference = value, None
    loop.context.reference_context = value
    loop.continuation.decision, loop.continuation.verification = None, None
    state.feedback = ("参考资料已更新为修订 " + str(value.revision)
        + "；旧决定和旧核验失效。请按当前事实修正受影响产物并重新验收；历史步骤描述保留，"
        "可沿原步骤返工，确需不同子目标时用新 step_id。")
    loop.context.record_task_event({"type": "reference_updated", "previous_revision": previous,
        "revision": value.revision, "input_version": state.input_version, "withdrawn": list(value.withdrawn)})
    loop._checkpoint("reference.applied")
    loop._reference_wake.clear()
    loop._emit("reference.updated", {"revision": value.revision, "input_version": state.input_version})
    return True


def discard_request(loop) -> None:
    """被取代的请求和候选不再恢复执行，已保存请求、响应、调用消耗仍保留在会话历史。"""
    apply_reference(loop)
    loop.continuation.request, loop.continuation.decision, loop.continuation.verification = None, None, None
    loop.state.phase = "deciding" if loop.state.plan else "planning"
    loop._reference_wake.clear()
    loop._checkpoint("model.input_superseded")


def read_reference(reference: ReferenceContext | None, revision: int, item_id: str | None = None,
                   offset: int = 0, limit: int = 2048) -> dict:
    """只补读当前已提交快照；分页和元信息来自原文，不查库、不生成摘要、不写长期记忆。"""
    if (type(revision) is not int or type(offset) is not int or not 0 <= offset <= 32_768
            or type(limit) is not int or not 1 <= limit <= 4096):
        raise HarnessError("invalid_reference_read", "参考补读需要有效修订、偏移和 1 至 4096 的页大小")
    if reference is None or reference.revision != revision:
        raise HarnessError("stale_reference", "参考修订已经变化或不存在，请先查看当前修订")
    if item_id is None:
        items = []
        for item in reference.items[offset:offset + min(limit, 16)]:
            record = {key: asdict(item)[key] for key in
                ("id", "layer", "source_id", "version", "trust", "read_handle", "valid_until", "recorded_at", "historical")}
            if len(json.dumps([*items, record], ensure_ascii=False).encode("utf-8")) > 12_288:
                break
            items.append(record)
        return {"revision": revision, "items": items,
            "next_offset": offset + len(items) if offset + len(items) < len(reference.items) else None}
    reference_id(item_id)
    item = next((item for item in reference.items if item.id == item_id or item.read_handle == item_id), None)
    if item is None:
        raise HarnessError("reference_not_found", "该资料不在当前参考包中，不能补读旧修订或撤回内容")
    # 页大小以字符偏移，另留 UTF-8 字节余量给元信息；四字节字符不能使工具结果越过 16 KiB。
    text = item.text[offset:offset + limit].encode("utf-8")[:8192].decode("utf-8", errors="ignore")
    return {"revision": revision, "id": item.id, "source_id": item.source_id, "version": item.version,
            "trust": item.trust, "historical": item.historical, "recorded_at": item.recorded_at, "text": text, "offset": offset,
            "next_offset": offset + len(text) if offset + len(text) < len(item.text) else None}


def reference_tool(provider) -> Tool:
    """宿主显式注册的纯补读工具；provider 提供当前快照，不开放任何数据库或文件路径。"""
    async def read(arguments):
        """过时补读返回可纠正错误，模型不能通过句柄恢复被撤回的内容。"""
        try:
            return read_reference(provider(), **arguments)
        except HarnessError as exc:
            raise ToolError(exc.code, str(exc)) from None
    return Tool("read_reference", "读取当前参考快照原文。revision 取当前 reference_context.revision；"
        "省略 item_id 列出有界目录，指定 item_id 或 read_handle 分页补读正文。此工具不生成或保存记忆。",
        object_schema({"revision": {"type": "integer", "minimum": 1, "maximum": MAX_INPUT_VERSION},
            "item_id": {"type": "string", "minLength": 1, "maxLength": 256},
            "offset": {"type": "integer", "minimum": 0, "maximum": 32_768},
            "limit": {"type": "integer", "minimum": 1, "maximum": 4096}}, ["revision"]), read,
        parallel_safe=True)
