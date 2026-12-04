"""校验手动压缩的可选检查点：只恢复摘要请求，不能夹带工具动作或任意裁剪边界。"""

import json

from p_ai.context.manager import ContextManager, data_message
from p_ai.common.validation import HarnessError
from p_ai.runtime.compaction import ManualCompaction
from p_ai.sessions.journal import SessionError


def validate_manual_compaction(value, snapshot, loop):
    """来源必须对应当前历史前缀，已保存模型响应必须关联同一个摘要请求。"""
    if value is None:
        return None
    try:
        if not isinstance(value, ManualCompaction) or snapshot.agent.id != "main":
            raise ValueError("invalid compaction")
        pending, view, state = snapshot.continuation, snapshot.context, snapshot.state
        draft, call = value.draft, value.call
        valid = (not any(item is not None for item in (pending.tool, pending.request, pending.decision, pending.verification))
            and all(turn.closed for turn in view.history)
            and 1 <= draft.drop_count <= len(view.history)
            and view.history[draft.drop_count - 1].number == draft.through_turn
            and 256 <= draft.max_summary_bytes <= loop.context_limits.summary_max_bytes
            and len(value.messages) > len(view.prefix) and value.messages[-1] == value.control
            and value.control.role == "user" and json.loads(value.control.content).get("phase") in {"planning", "deciding"}
            and draft.before_tokens == loop.context.estimate(value.messages)
            and call.phase == "compacting" and call.messages == draft.messages
            and 0 <= call.attempts <= loop.limits.model_retries + 1)
        if not valid:
            raise ValueError("invalid boundary")
        checkpoint = (data_message(view.checkpoints[-1]),) if view.checkpoints else ()
        body = (*view.prefix, *checkpoint, *(message for turn in view.history for message in turn.messages))
        if body[:len(value.messages) - 1] != value.messages[:-1]:
            raise ValueError("changed source")
        selected = view.history[:draft.drop_count]
        allowed = {key for turn in selected for key in turn.evidence_ids}
        if view.checkpoints:
            allowed.update(item["call_id"] for item in view.checkpoints[-1]["evidence"])
        source = (*view.prefix, *checkpoint, *(ContextManager._summary_source(message) for turn in selected for message in turn.messages))
        control = json.loads(draft.messages[-1].content)
        if (draft.messages[:-1] != source or draft.allowed_evidence != frozenset(allowed)
                or control.get("phase") != "compacting" or control.get("through_turn") != draft.through_turn
                or control.get("summary_max_bytes") != draft.max_summary_bytes
                or control.get("allowed_evidence_ids") != sorted(allowed)):
            raise ValueError("invalid summary source")
        if call.exchange_index is not None:
            exchange = state.messages[call.exchange_index] if 0 <= call.exchange_index < len(state.messages) else None
            if (exchange is None or exchange.phase != "compacting" or exchange.messages != call.messages
                    or call.response is not None and call.response != exchange.response):
                raise ValueError("invalid saved response")
        elif call.response is not None:
            raise ValueError("missing saved response")
        loop.context.ensure_fits(draft.messages)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, HarnessError) as exc:
        raise SessionError("session_corrupt", "手动压缩请求与已有会话历史或模型记录不一致") from exc
    return value
