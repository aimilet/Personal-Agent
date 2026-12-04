"""遗忘受管记忆的原始来源及派生视图、委托和工作；保留无正文排除标记阻止旧事件重放复活。"""

import json

from p_ai.common.validation import HarnessError
from personal_assistant.contracts import digest, identifier
from personal_assistant.memory.service import queue_note
from personal_assistant.proactivity.mandates import withdraw_sources
from personal_assistant.store.database import advance_revision, rows


async def forget(memory, memory_id: str, expected_version: int, *, event_key: str | None = None):
    """遗忘覆盖该记忆历次来源及同源记忆、建议、派生答复、委托和工作，不删除外部备份或用户文件。"""
    identifier(memory_id)
    if type(expected_version) is not int or not 1 <= expected_version <= 1_000_000_000:
        raise HarnessError("invalid_version", "记忆版本必须为正整数")

    def commit(connection, event_id, now):
        """正文撤回、反馈贡献归零、来源排除和笔记撤回任务在同一事务提交。"""
        current = connection.execute("SELECT version FROM memories WHERE id=?", (memory_id,)).fetchone()
        if current is None or current["version"] != expected_version:
            raise HarnessError("stale_input", "记忆版本已经变化，请查看后重新遗忘")
        sources = {item["event_id"] for item in rows(connection,
                   "SELECT event_id FROM memory_evidence WHERE memory_id=?", (memory_id,))}
        affected_memories = {memory_id}
        for item in rows(connection, "SELECT memory_id,event_id FROM memory_evidence"):
            if item["event_id"] in sources:
                affected_memories.add(item["memory_id"])
        analyses = {item["analysis_id"] for item in rows(connection,
                    "SELECT analysis_id,event_id FROM analysis_sources") if item["event_id"] in sources}
        derived_events = set()
        for analysis_id in analyses:
            analysis = connection.execute("SELECT event_id,state FROM analyses WHERE id=?", (analysis_id,)).fetchone()
            derived_events.add(analysis["event_id"])
            connection.execute("""UPDATE analyses SET context_json=NULL,response_text=NULL,proposal_json=NULL,
                state=CASE WHEN state='started' THEN 'started' ELSE 'redacted' END,error_code='source_excluded'
                WHERE id=?""", (analysis_id,))
            connection.execute("""UPDATE events SET reply=NULL,
                state=CASE WHEN state='ready_to_apply' THEN 'received' ELSE state END WHERE id=?""",
                (analysis["event_id"],))
        for item in rows(connection, """SELECT s.id,s.choice_id,s.source_event_id,d.memory_versions
            FROM suggestions s JOIN decisions d ON d.id=s.decision_id"""):
            if (item["source_event_id"] in sources | derived_events
                    or affected_memories.intersection(json.loads(item["memory_versions"]))):
                connection.execute("""UPDATE suggestions SET text='',reason='',scope='已遗忘',state='invalidated'
                    WHERE id=?""", (item["id"],))
                connection.execute("UPDATE feedback_contributions SET value=0 WHERE choice_id=?",
                                   (item["choice_id"],))
                connection.execute("UPDATE conversations SET title='已遗忘的话题' WHERE suggestion_id=?", (item["id"],))
        for item in rows(connection, "SELECT id,event_id,memory_versions FROM decisions"):
            if item["event_id"] in sources | derived_events or affected_memories.intersection(json.loads(item["memory_versions"])):
                connection.execute("UPDATE decisions SET reason='{}' WHERE id=?", (item["id"],))
        for entry in rows(connection, "SELECT id,kind,object_id,payload_json FROM outbox"):
            payload = json.loads(entry["payload_json"])
            if (entry["kind"] == "reconsider" and payload
                    and (payload["event_id"] in sources | derived_events
                         or affected_memories.intersection(payload["memory_versions"]))):
                connection.execute("UPDATE outbox SET state='done',payload_json='{}' WHERE id=?", (entry["id"],))
        # 委托由派生提案建立，工作资料直接引用来源；二者连同结果、提醒和受管文件一起撤回。
        withdraw_sources(connection, sources | derived_events, now)
        from personal_assistant.memory.projections import queue_forget
        queue_forget(connection, sources, event_id, now)
        for source_id in sources:
            source = connection.execute("SELECT source,account,source_event_id FROM events WHERE id=?", (source_id,)).fetchone()
            connection.execute("INSERT OR IGNORE INTO source_exclusions VALUES (?,?,?)", tuple(source))
            connection.execute("UPDATE events SET body='{}',reply=NULL,state='excluded' WHERE id=?", (source_id,))
            connection.execute("""UPDATE matters SET title='已遗忘事项',scope='已遗忘',detail='',
                status='cancelled',version=version+1,input_hash=? WHERE source_event_id=?""",
                (digest({"excluded": source_id}), source_id))
        for key in affected_memories:
            version = connection.execute("SELECT version FROM memories WHERE id=?", (key,)).fetchone()[0] + 1
            connection.execute("""UPDATE memory_versions SET content='',quote='',scope='已遗忘',status='withdrawn'
                WHERE memory_id=?""", (key,))
            connection.execute("UPDATE memories SET version=? WHERE id=?", (version, key))
            connection.execute("""INSERT INTO memory_versions
                VALUES (?,?,'episodic','unknown','已遗忘','','candidate',?,'','withdrawn',NULL,?)""",
                (key, version, event_id, now))
            queue_note(connection, key, version)
        from personal_assistant.memory.induction import refresh_after_forget
        refresh_after_forget(connection, now)
        advance_revision(connection)

    return await memory.ingestion.control("forget", {"memory_id": memory_id, "version": expected_version},
                                           commit, event_key=event_key)
