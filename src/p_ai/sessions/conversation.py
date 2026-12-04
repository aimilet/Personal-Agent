"""验证检查点附带的用户轮次索引；旧单轮检查点等价于空历史，不改写原头部。"""

import math
import re

from p_ai.runtime.conversation import ConversationState
from p_ai.sessions.journal import SessionError


def validate_conversation(value, state):
    """历史只供回顾和计数，不能携带审批、可执行对象或替换当前续跑位置。"""
    if not isinstance(value, ConversationState) or len(value.history) >= 10_000:
        raise SessionError("session_corrupt", "用户轮次索引无效")
    seen = {state.id}
    for item in value.history:
        valid = (re.fullmatch(r"[0-9a-f]{32}", item.id) is not None and item.id not in seen
                 and len(item.answer.encode("utf-8")) <= 65_536 and bool(item.answer.strip())
                 and 0 <= item.model_calls <= 1000 and 0 <= item.tool_calls <= 4096
                 and 0 <= item.compactions <= item.model_calls
                 and math.isfinite(item.active_seconds) and 0 <= item.active_seconds <= 172_800
                 and len(item.agents) <= 256 and len(set(item.agents)) == len(item.agents)
                 and all(re.fullmatch(r"a_[0-9a-f]{32}", key) is not None for key in item.agents))
        if not valid:
            raise SessionError("session_corrupt", "已完成轮次的身份、用量或交付无效")
        seen.add(item.id)
    return value
