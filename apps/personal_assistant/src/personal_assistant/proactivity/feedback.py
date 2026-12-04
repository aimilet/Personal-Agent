"""按钮与已归因自然语言反馈共用贡献表；独立选择只保留当前一份评价。"""

from datetime import timedelta
import json

from p_ai.common.validation import HarnessError
from personal_assistant.contracts import FEEDBACK_ACTIONS, digest, identifier, parse_time, timestamp
from personal_assistant.store.database import advance_revision
from personal_assistant.memory.induction import consolidate


def dimension(help_type: str, scope: str) -> str:
    """维度绑定类型与范围；指纹避免禁止索引残留已遗忘的范围正文。"""
    return digest({"help_type": help_type, "scope": scope})


def preference(connection, help_type: str, scope: str, prior: float) -> dict:
    """直接聚合可撤回贡献；沉默和打开不参与分母，估计只作为排序信号。"""
    values = connection.execute("""
        SELECT f.value,f.created_at,f.updated_at FROM feedback_contributions f
        JOIN events e ON e.id=f.source_event_id
        WHERE f.account='owner' AND f.dimension=? AND f.value!=0 AND e.state!='excluded'""",
        (dimension(help_type, scope),)).fetchall()
    positive = sum(item["value"] == 1 for item in values)
    negative = sum(item["value"] == -1 for item in values)
    result = {"estimate": (prior * 0.5 + positive) / (prior + positive + negative),
            "samples": len(values), "positive": positive, "negative": negative,
            "first_at": min((item["created_at"] for item in values), default=None),
            "last_at": max((item["updated_at"] for item in values), default=None),
            "confirmation": "candidate"}
    record = connection.execute("SELECT * FROM preference_inductions WHERE dimension=?", (dimension(help_type, scope),)).fetchone()
    if record:
        induction = dict(record)
        induction["evidence_groups"] = json.loads(induction.pop("evidence_json"))
        result["induction"] = induction
    return result


class Feedback:
    """反馈动作只更新建议、控制与偏好；本类不持有任何工作执行器。"""

    def __init__(self, database, ingestion, settings):
        """宿主绑定本地用户和策略，外部正文不能切换账号或学习维度。"""
        self.db, self.ingestion, self.settings = database, ingestion, settings

    def apply(self, connection, payload: dict, event_id: str, now: str):
        """在调用方事务中应用反馈；模型路径与按钮路径遵守相同状态边界。"""
        suggestion = connection.execute("SELECT * FROM suggestions WHERE id=?", (payload["suggestion_id"],)).fetchone()
        if suggestion is None:
            raise HarnessError("suggestion_not_found", "建议不存在")
        action = payload["action"]
        if action != "retract" and suggestion["state"] in ("invalidated", "expired"):
            raise HarnessError("stale_suggestion", "建议依据已失效，请查看当前事项")
        until = payload.get("until")
        if until is not None:
            when = parse_time(until)
            if action != "snooze" or not parse_time(now) < when <= parse_time(now) + timedelta(days=30):
                raise HarnessError("invalid_feedback_time", "延后时间必须在未来三十天内")
            until = timestamp(when)
        if action in ("accept", "reject_category", "retract"):
            value = {"accept": 1, "reject_category": -1, "retract": 0}[action]
            key = dimension(suggestion["help_type"], suggestion["scope"])
            connection.execute("""INSERT INTO feedback_contributions VALUES ('owner',?,?,?,?,1,?,?)
                ON CONFLICT(account,choice_id,dimension) DO UPDATE SET value=excluded.value,
                source_event_id=excluded.source_event_id,revision=revision+1,updated_at=excluded.updated_at""",
                (suggestion["choice_id"], key, value, event_id, now, now))
            consolidate(connection, key, now)
        if action in ("dismiss", "reject_category"):
            connection.execute("UPDATE suggestions SET state='dismissed' WHERE id=?", (suggestion["id"],))
        elif action == "snooze":
            expires = (timestamp(parse_time(until) + timedelta(hours=self.settings.suggestion_lifetime_hours))
                       if until else suggestion["expires_at"])
            connection.execute("""UPDATE suggestions SET state='deferred',not_before=?,expires_at=?,
                generation=generation+1 WHERE id=?""", (until, expires, suggestion["id"]))
        elif action in ("stop_matter", "stop_category"):
            kind = "matter" if action == "stop_matter" else "category"
            key = suggestion["matter_id"] if kind == "matter" else dimension(suggestion["help_type"], suggestion["scope"])
            connection.execute("""INSERT INTO controls VALUES (?,?,1,?)
                ON CONFLICT(target_kind,target_key) DO UPDATE SET version=version+1,
                source_event_id=excluded.source_event_id""", (kind, key, event_id))
            if kind == "matter":
                connection.execute("UPDATE suggestions SET state='invalidated' WHERE matter_id=?", (key,))
            else:
                connection.execute("UPDATE suggestions SET state='invalidated' WHERE help_type=? AND scope=?",
                                   (suggestion["help_type"], suggestion["scope"]))
        advance_revision(connection)

    async def submit(self, suggestion_id: str, action: str, *, until: str | None = None,
                     event_key: str | None = None):
        """按钮动作经过类型校验和事件去重，同一次重放不会再增加贡献或延后次数。"""
        identifier(suggestion_id)
        if type(action) is not str or action not in FEEDBACK_ACTIONS:
            raise HarnessError("invalid_feedback", "不支持的反馈动作")
        if until is not None:
            until = timestamp(parse_time(until))
        payload = {"suggestion_id": suggestion_id, "action": action, "until": until}
        return await self.ingestion.control(
            "feedback", payload, lambda connection, event_id, now: self.apply(connection, payload, event_id, now),
            event_key=event_key)
