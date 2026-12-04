"""提交外部来源及版本，按用户明确绑定的过滤触发已有委托；正文从不建立委托、偏好或权限。"""

import json
from email import policy

from p_ai.common.validation import HarnessError
from personal_assistant.contracts import digest, encode, new_id
from personal_assistant.connectors.content import header_value
from personal_assistant.proactivity.mandates import queue_job


def source_key(stream, object_id):
    """稳定业务来源身份跨版本保留，用于在恢复和遗忘时识别同一来源。"""
    return stream + ":" + object_id


def source_checksum(value):
    """工作来源版本包含时间校验事实；遗忘仍按原规范正文排除，跨 UID 世代也不会复活。"""
    content = {name: value[name] for name in ("subject", "sender", "active", "text")}
    return digest({**content, **{name: value[name] for name in ("sent_at", "sent_at_issue") if name in value}})


def source_content_hash(value):
    """遗忘按原有规范正文去重；Date 的展示格式沿用标准库，原始时间校验仍由独立元数据负责。"""
    content = {name: value[name] for name in ("subject", "sender", "active", "text")}
    if content["text"].startswith("{"):
        body = json.loads(content["text"])
        if type(body) is dict and type(body.get("date")) is str:
            body["date"] = header_value({"Date": policy.default.header_factory("Date", body["date"])}, "Date", 160)
            content["text"] = encode(body)
    return digest(content)


def store_source(connection, account, stream, value, generation, now, *, initial=False):
    """对象、不可变来源事件和后续工作同事务落盘；重复页面只更新本轮出现标记。"""
    key = value["id"]
    if connection.execute("SELECT 1 FROM source_excluded_objects WHERE account_id=? AND stream=? AND object_id=?", (account, stream, key)).fetchone():
        return
    previous = connection.execute("SELECT * FROM source_objects WHERE account_id=? AND stream=? AND object_id=?", (account, stream, key)).fetchone()
    if not value["active"] and previous is None:
        return  # 未导入过的撤回对象不成为新来源，也不能触发匹配委托。
    checksum = source_checksum(value)
    content_hash = source_content_hash(value)
    if connection.execute("SELECT 1 FROM source_excluded_content WHERE account_id=? AND stream=? AND content_hash=?", (account, stream, content_hash)).fetchone():
        connection.execute("INSERT OR IGNORE INTO source_excluded_objects VALUES (?,?,?)", (account, stream, key))
        return
    if previous and previous["content_hash"] == checksum:
        connection.execute("UPDATE source_objects SET seen_generation=?,payload_json=? WHERE account_id=? AND stream=? AND object_id=?",
                           (generation, encode(value), account, stream, key))
        return
    version = previous["version"] + 1 if previous else 1
    event = new_id("event")
    connection.execute("INSERT OR IGNORE INTO conversations VALUES ('main','日常对话',NULL,?)", (now,))
    body = {"text": value["text"], "account_id": account, "stream": stream, "object_id": key, "version": version,
            "active": value["active"], "subject": value["subject"], "sender": value["sender"]}
    connection.execute("""INSERT INTO events(id,source,account,source_event_id,kind,conversation_id,body,body_hash,occurred_at,received_at,state)
        VALUES (?,'mail',?,?,'source_update','main',?,?,?,?,'applied')""",
        (event, account, source_key(stream, key) + ":" + str(version), encode(body), digest(body), now, now))
    connection.execute("INSERT INTO source_versions VALUES (?,?,?,?,?)", (event, account, stream, key, version))
    connection.execute("INSERT OR REPLACE INTO source_objects VALUES (?,?,?,?,?,?,?,?,?)",
                       (account, stream, key, version, checksum, event, encode(value), int(value["active"]), generation))
    # 旧版本已被当前对象替换；正在运行的工作先采用新参考，未使用变化对象的工作不受影响。
    busy = connection.execute("""SELECT DISTINCT j.id FROM jobs j JOIN job_external_sources x ON x.job_id=j.id
        WHERE x.account_id=? AND x.stream=? AND x.object_id=? AND j.state IN ('queued','running','waiting_input','waiting_approval','waiting_effect','paused')""",
        (account, stream, key)).fetchall()
    for row in busy:
        connection.execute("UPDATE jobs SET reference_dirty=1 WHERE id=?", (row[0],))
        connection.execute("INSERT OR REPLACE INTO reference_updates VALUES (?,?,'source',?)", (row[0], now, event))
    if initial:
        return
    for row in connection.execute("""SELECT m.*,g.scope_json FROM source_grants g JOIN mandates m ON m.id=g.mandate_id
        WHERE g.account_id=? AND m.status='active' AND m.kind='ongoing'""", (account,)):
        mandate = dict(row)
        scope = json.loads(row["scope_json"])
        if (scope["sender"] and scope["sender"] != value["sender"]
                or scope["subject_contains"] not in value["subject"]):
            # 删除事件没有标题，使用先前版本匹配原委托，不能通过缺失标题扩大范围。
            if value["active"] or previous is None:
                continue
            old = json.loads(previous["payload_json"])
            if scope["sender"] and scope["sender"] != old["sender"] or scope["subject_contains"] not in old["subject"]:
                continue
        active_job = connection.execute("""SELECT j.id FROM jobs j JOIN source_versions v ON v.event_id=j.trigger_event_id
            WHERE j.mandate_id=? AND v.account_id=? AND v.stream=? AND v.object_id=?
            AND j.state IN ('queued','running','waiting_input','waiting_approval','waiting_effect','paused') LIMIT 1""",
            (mandate["id"], account, stream, key)).fetchone()
        if active_job:
            continue
        record = dict(connection.execute("SELECT * FROM events WHERE id=?", (event,)).fetchone())
        record["conversation_id"] = mandate["conversation_id"]
        queue_job(connection, mandate, record, mandate["request"], now, "qq_scope_v1")


def external_snapshot(connection, event):
    """任务来源来自外部时，读取其当前版本；原始用户要求仍单独留在委托中。"""
    found = connection.execute("""SELECT o.*,v.stream FROM source_versions v JOIN source_objects o
        ON o.account_id=v.account_id AND o.stream=v.stream AND o.object_id=v.object_id WHERE v.event_id=?""", (event["id"],)).fetchone()
    if found is None:
        return None
    body = json.loads(found["payload_json"])
    return {"account_id": found["account_id"], "stream": found["stream"], "object_id": found["object_id"],
            "version": found["version"], "source_id": found["event_id"], "text": body["text"], "active": bool(found["active"])}


def validate_external_reference(connection, job, reference_revision):
    """工具准入和发布再次复核来源版本及账号状态，外部更新不能绕过 M1 的过时输入门槛。"""
    for value in connection.execute("SELECT * FROM job_external_sources WHERE job_id=? AND reference_revision=?", (job["id"], reference_revision)):
        current = connection.execute("""SELECT o.version,a.status FROM source_objects o JOIN source_accounts a ON a.id=o.account_id
            WHERE o.account_id=? AND o.stream=? AND o.object_id=?""", (value["account_id"], value["stream"], value["object_id"])).fetchone()
        if current is None or current["version"] != value["object_version"] or current["status"] != "active":
            raise HarnessError("reference_changed", "外部来源或账号状态已变化")


def forget_sources(connection, event_ids):
    """用户遗忘为整个外部对象保留无正文排除标记，后续版本不能重新导入同一来源。"""
    for event_id in event_ids:
        row = connection.execute("SELECT * FROM source_versions WHERE event_id=?", (event_id,)).fetchone()
        if row:
            original = connection.execute("SELECT body FROM events WHERE id=?", (event_id,)).fetchone()
            body = json.loads(original[0]) if original else {}
            if row["stream"] == "mail" and all(name in body for name in ("subject", "sender", "active", "text")):
                checksum = source_content_hash(body)
                connection.execute("INSERT OR IGNORE INTO source_excluded_content VALUES (?,?,?)", (row["account_id"], row["stream"], checksum))
            connection.execute("INSERT OR IGNORE INTO source_excluded_objects VALUES (?,?,?)", (row["account_id"], row["stream"], row["object_id"]))
            connection.execute("UPDATE source_objects SET payload_json='{}',active=0 WHERE account_id=? AND stream=? AND object_id=?",
                               (row["account_id"], row["stream"], row["object_id"]))


def expand_forgotten_sources(connection, event_ids):
    """遗忘同时覆盖旧外部动作的历史派生来源，只修改本地记录。"""
    sources = set(event_ids)
    while sources:
        marks = ",".join("?" for _ in sources)
        created = connection.execute(f"""SELECT DISTINCT a.account_id,a.object_id FROM external_actions a
            JOIN job_sources s ON s.job_id=a.job_id WHERE s.event_id IN ({marks})
            AND a.operation='calendar_create_event' AND a.state IN ('started','unknown','confirmed')""", tuple(sources)).fetchall()
        previous_size = len(sources)
        for account, key in created:
            connection.execute("INSERT OR IGNORE INTO source_excluded_objects VALUES (?,'calendar',?)", (account, key))
            sources.update(row[0] for row in connection.execute("SELECT event_id FROM source_versions WHERE account_id=? AND stream='calendar' AND object_id=?", (account, key)))
        if len(sources) == previous_size:
            break
    forget_sources(connection, sources)
    for source in sources:
        connection.execute("UPDATE events SET body='{}',reply=NULL,state='excluded' WHERE id=? AND source IN ('mail','google')", (source,))
    return sources


def redact_actions(connection, jobs):
    """遗忘保留只读对账所需对象身份与删除回执，清除请求正文和批准副本。"""
    for job_id in jobs:
        connection.execute("UPDATE source_requests SET result_json=NULL WHERE job_id=?", (job_id,))
        connection.execute("""UPDATE external_actions SET request_json=json_object(
            'calendar_id',json_extract(request_json,'$.calendar_id'),
            'deletion_accepted',json_extract(request_json,'$.deletion_accepted')),result_json=NULL WHERE job_id=?""", (job_id,))
        connection.execute("UPDATE external_approvals SET request_json='{}',state='invalidated' WHERE job_id=?", (job_id,))
