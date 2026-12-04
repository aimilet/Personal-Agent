-- 第二批明确委托闭环：委托、后台工作、准入记录、提醒与通知；只从版本 1 显式升级。
BEGIN IMMEDIATE;
-- version 每次内容或状态变化都递增，用于模型提案和控制命令的乐观并发检查。
CREATE TABLE mandates (
    id TEXT PRIMARY KEY, version INTEGER NOT NULL CHECK(version > 0),
    kind TEXT NOT NULL CHECK(kind IN ('one_off','ongoing')),
    status TEXT NOT NULL CHECK(status IN ('active','paused','cancelled','completed')),
    title TEXT NOT NULL, request TEXT NOT NULL, quote TEXT NOT NULL, trigger TEXT,
    work INTEGER NOT NULL CHECK(work IN (0,1)),
    allow_reminders INTEGER NOT NULL CHECK(allow_reminders IN (0,1)),
    conversation_id TEXT NOT NULL REFERENCES conversations(id), matter_id TEXT REFERENCES matters(id),
    source_event_id TEXT NOT NULL REFERENCES events(id),
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
-- 每项后台工作必须绑定委托；任务与参考资料在建立时冻结，执行契约在首次启动时冻结。
CREATE TABLE jobs (
    id TEXT PRIMARY KEY, mandate_id TEXT NOT NULL REFERENCES mandates(id), mandate_version INTEGER NOT NULL,
    trigger_event_id TEXT NOT NULL REFERENCES events(id),
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    input_hash TEXT NOT NULL, title TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','running','waiting_input','paused','completed','failed','cancelled','withdrawn')),
    task_json TEXT NOT NULL, reference_json TEXT NOT NULL, profile_json TEXT,
    budget_day TEXT, reserved_calls INTEGER NOT NULL DEFAULT 0, model_calls INTEGER NOT NULL DEFAULT 0,
    usage_json TEXT, question TEXT, question_id TEXT, answer TEXT,
    -- 提问时会话中已有的用户答复数；答复只在计数仍相等时交付，会话检查点因此保证恰好一次。
    question_answers INTEGER,
    result TEXT, artifacts_json TEXT, stop_code TEXT, not_before TEXT,
    purge INTEGER NOT NULL DEFAULT 0 CHECK(purge IN (0,1)),
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(mandate_id, input_hash)
);
CREATE INDEX runnable_jobs ON jobs(state, not_before, created_at);
-- 工作引用过的原始事件；遗忘任一来源时据此撤回工作、会话和产物。
CREATE TABLE job_sources (
    job_id TEXT NOT NULL REFERENCES jobs(id), event_id TEXT NOT NULL REFERENCES events(id),
    PRIMARY KEY(job_id, event_id)
);
CREATE TABLE job_admissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id),
    call_id TEXT NOT NULL, tool TEXT NOT NULL, admitted INTEGER NOT NULL CHECK(admitted IN (0,1)),
    code TEXT NOT NULL, mandate_version INTEGER NOT NULL, decided_at TEXT NOT NULL
);
CREATE INDEX admissions_by_job ON job_admissions(job_id, id);
CREATE TABLE work_decisions (
    id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(id),
    mandate_id TEXT REFERENCES mandates(id), mandate_version INTEGER,
    selection TEXT NOT NULL CHECK(selection IN ('prepare','remind','ignore','clarify')),
    reason TEXT NOT NULL, job_id TEXT REFERENCES jobs(id), policy_version TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE reminders (
    id TEXT PRIMARY KEY, key TEXT NOT NULL UNIQUE, mandate_id TEXT NOT NULL REFERENCES mandates(id),
    job_id TEXT REFERENCES jobs(id), source_event_id TEXT NOT NULL REFERENCES events(id),
    text TEXT NOT NULL, due_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','delivered','cancelled')),
    created_at TEXT NOT NULL, delivered_at TEXT
);
CREATE INDEX due_reminders ON reminders(state, due_at);
-- 工作结果、待答问题、失败和提醒的本地收件箱；key 保证同一事实只通知一次。
CREATE TABLE notices (
    id TEXT PRIMARY KEY, key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK(kind IN ('job_result','job_question','job_failed','reminder')),
    object_id TEXT NOT NULL, conversation_id TEXT REFERENCES conversations(id),
    text TEXT NOT NULL, created_at TEXT NOT NULL, shown_at TEXT
);
-- 版本 1 的提案没有委托概念，补上等价的空字段后按原提案应用，不重新调用模型或消耗尝试次数。
UPDATE analyses SET proposal_json=json_set(proposal_json,'$.mandate',json('null'),
    '$.mandate_matches',json('[]'),'$.mandate_changes',json('[]')) WHERE state='ready';
PRAGMA user_version = 2;
COMMIT;
