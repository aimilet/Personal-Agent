"""可解释的未委托建议策略；先核对版本、控制和价值，再创建短建议身份。"""

from datetime import timedelta
import json

from personal_assistant.contracts import digest, encode, new_id, parse_time, timestamp
from personal_assistant.proactivity.feedback import dimension, preference


def blocked(connection, matter_id: str, help_type: str, scope: str) -> bool:
    """明确控制优先于兴趣分，取消后不能退回同范围的新建议。"""
    return connection.execute("""
        SELECT 1 FROM controls WHERE (target_kind='matter' AND target_key=?)
           OR (target_kind='category' AND target_key=?)""",
        (matter_id, dimension(help_type, scope))).fetchone() is not None


def valid_dependencies(connection, dependencies: dict, now: str) -> bool:
    """投递前复核每条被采用的记忆版本及有效期，不能只检查生成时的状态。"""
    for memory_id, version in dependencies.items():
        current = connection.execute("""
            SELECT v.version,v.status,v.valid_until,e.state AS source_state FROM memories m
            JOIN memory_versions v ON v.memory_id=m.id AND v.version=m.version
            JOIN events e ON e.id=v.source_event_id WHERE m.id=?""", (memory_id,)).fetchone()
        if (current is None or current["version"] != version or current["status"] != "active"
                or current["source_state"] == "excluded"
                or current["valid_until"] is not None and current["valid_until"] <= now):
            return False
    return True


def current_suggestion(connection, suggestion, now: str) -> bool:
    """展示、打开和投递复用真实依据检查，未核对的新输入暂缓旧建议。"""
    matter = connection.execute("SELECT * FROM matters WHERE id=?", (suggestion["matter_id"],)).fetchone()
    decision = connection.execute("SELECT memory_versions FROM decisions WHERE id=?",
                                  (suggestion["decision_id"],)).fetchone()
    source = connection.execute("SELECT state FROM events WHERE id=?", (suggestion["source_event_id"],)).fetchone()
    return bool(matter and matter["version"] == suggestion["matter_version"]
                and matter["status"] == "active" and source["state"] != "excluded"
                and suggestion["expires_at"] > now
                and not blocked(connection, matter["id"], suggestion["help_type"], matter["scope"])
                and valid_dependencies(connection, json.loads(decision["memory_versions"]), now))


class Policy:
    """一次 outbox 消费保存一次决定；没有后台工作表或工具调用路径。"""

    def __init__(self, settings):
        """配置快照和版本随决定保存，不用热度覆盖禁止规则。"""
        self.settings = settings

    def reconsider(self, connection, entry: dict, now: str):
        """在短事务中把有效提案变成建议；忽略原因同样保留便于验收。"""
        payload = json.loads(entry["payload_json"])
        candidate = payload["candidate"]
        matter = connection.execute("SELECT * FROM matters WHERE id=?", (entry["object_id"],)).fetchone()
        selection, reason = "notify", candidate["reason"]
        not_before = candidate["not_before"] or now
        signal = preference(connection, candidate["help_type"], matter["scope"], self.settings.preference_prior)
        fingerprint = digest({"matter_id": matter["id"], "input": matter["input_hash"],
                              "help_type": candidate["help_type"]})
        if matter["version"] != entry["version"] or matter["status"] != "active":
            selection, reason = "ignore", "事项版本或进展已经变化"
        elif not valid_dependencies(connection, payload["memory_versions"], now):
            selection, reason = "ignore", "记忆依据已经变化或到期"
        elif blocked(connection, matter["id"], candidate["help_type"], matter["scope"]):
            selection, reason = "ignore", "用户已禁止此范围建议"
        elif matter["intent"] == "mentioned" or candidate["relevance"] != "high":
            selection, reason = "ignore", "尚无明确的本人意向或相关帮助价值"
        elif signal["estimate"] < 0.4 and candidate["importance"] != "high":
            selection, reason = "ignore", "同范围明确负反馈降低本次普通建议的排序"
        elif connection.execute("SELECT 1 FROM suggestions WHERE fingerprint=?", (fingerprint,)).fetchone():
            selection, reason = "ignore", "相同事项输入和帮助类型已经形成过建议"
        elif parse_time(not_before) > parse_time(now) + timedelta(days=30):
            selection, reason = "ignore", "建议时机超出当前三十天窗口"
        elif not_before > now:
            selection = "review_later"
        decision_id = new_id("decision")
        connection.execute("INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (decision_id, payload["event_id"], matter["id"], entry["version"],
                            payload["input_revision"], encode(payload["memory_versions"]),
                            self.settings.policy_version, selection,
                            encode({"reason": reason, "preference": signal,
                                    "relevance": candidate["relevance"], "importance": candidate["importance"]}), now))
        if selection != "ignore":
            expires = timestamp(max(parse_time(now), parse_time(not_before))
                                + timedelta(hours=self.settings.suggestion_lifetime_hours))
            connection.execute("""INSERT INTO suggestions
                (id,matter_id,matter_version,decision_id,choice_id,fingerprint,help_type,scope,text,reason,
                 source_event_id,state,not_before,expires_at,created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,'queued',?,?,?)""",
                (new_id("suggestion"), matter["id"], matter["version"], decision_id, new_id("choice"),
                 fingerprint, candidate["help_type"], matter["scope"], candidate["text"], reason,
                 payload["event_id"], not_before, expires, now))
        connection.execute("UPDATE outbox SET state='done',attempts=attempts+1 WHERE id=?", (entry["id"],))
