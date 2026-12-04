-- M3 连接、来源与效果账本；外部请求不在业务事务内，旧会话和原预算保留。
PRAGMA foreign_keys=OFF;
BEGIN IMMEDIATE;
CREATE TABLE jobs_next (
    id TEXT PRIMARY KEY, mandate_id TEXT NOT NULL REFERENCES mandates(id), mandate_version INTEGER NOT NULL,
    trigger_event_id TEXT NOT NULL REFERENCES events(id),
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    input_hash TEXT NOT NULL, title TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','running','waiting_input','waiting_approval','waiting_effect','paused','completed','failed','cancelled','withdrawn')),
    task_json TEXT NOT NULL, reference_json TEXT NOT NULL, profile_json TEXT,
    budget_day TEXT, reserved_calls INTEGER NOT NULL DEFAULT 0, model_calls INTEGER NOT NULL DEFAULT 0,
    usage_json TEXT, question TEXT, question_id TEXT, answer TEXT,
    -- 提问时会话中已有的用户答复数；答复只在计数仍相等时交付，会话检查点因此保证恰好一次。
    question_answers INTEGER,
    result TEXT, artifacts_json TEXT, stop_code TEXT, not_before TEXT,
    purge INTEGER NOT NULL DEFAULT 0 CHECK(purge IN (0,1)),
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, delivery_contract_json TEXT, delivery_check_json TEXT, delivery_report_json TEXT, delivery_state TEXT NOT NULL DEFAULT 'blocked'
    CHECK(delivery_state IN ('blocked','pending','checked','passed','historical','withdrawn','failed')), session_file TEXT, reference_revision INTEGER NOT NULL DEFAULT 0 CHECK(reference_revision>=0), reference_dirty INTEGER NOT NULL DEFAULT 1 CHECK(reference_dirty IN (0,1)),
    UNIQUE(mandate_id, input_hash)
);
INSERT INTO jobs_next SELECT * FROM jobs;
DROP TABLE jobs;
ALTER TABLE jobs_next RENAME TO jobs;
CREATE INDEX runnable_jobs ON jobs(state,not_before,created_at);
CREATE TABLE source_accounts (
    id TEXT PRIMARY KEY,version INTEGER NOT NULL,provider TEXT NOT NULL CHECK(provider='google'),
    email TEXT NOT NULL,subject TEXT NOT NULL,credential_ref TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','active','disabled','auth_required')),
    gmail_label TEXT NOT NULL,calendar_id TEXT NOT NULL,interval_seconds INTEGER NOT NULL,
    daily_requests INTEGER NOT NULL,error_code TEXT,created_at TEXT NOT NULL
);
CREATE TABLE source_cursors (
    account_id TEXT NOT NULL REFERENCES source_accounts(id),stream TEXT NOT NULL CHECK(stream IN ('gmail','calendar')),
    cursor_json TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'pending',next_sync_at TEXT,error_code TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(account_id,stream)
);
CREATE TABLE source_objects (
    account_id TEXT NOT NULL REFERENCES source_accounts(id),stream TEXT NOT NULL,object_id TEXT NOT NULL,
    version INTEGER NOT NULL,content_hash TEXT NOT NULL,event_id TEXT NOT NULL REFERENCES events(id),
    payload_json TEXT NOT NULL,active INTEGER NOT NULL,seen_generation TEXT NOT NULL,
    PRIMARY KEY(account_id,stream,object_id)
);
CREATE TABLE source_versions (
    event_id TEXT PRIMARY KEY REFERENCES events(id),account_id TEXT NOT NULL,stream TEXT NOT NULL,
    object_id TEXT NOT NULL,version INTEGER NOT NULL,UNIQUE(account_id,stream,object_id,version)
);
CREATE TABLE source_excluded_objects (
    account_id TEXT NOT NULL,stream TEXT NOT NULL,object_id TEXT NOT NULL,PRIMARY KEY(account_id,stream,object_id)
);
CREATE TABLE source_grants (
    mandate_id TEXT PRIMARY KEY REFERENCES mandates(id),account_id TEXT NOT NULL REFERENCES source_accounts(id),
    version INTEGER NOT NULL,scope_json TEXT NOT NULL,source_event_id TEXT NOT NULL REFERENCES events(id)
);
CREATE TABLE source_requests (
    id INTEGER PRIMARY KEY,account_id TEXT NOT NULL REFERENCES source_accounts(id),day TEXT NOT NULL,
    kind TEXT NOT NULL,state TEXT NOT NULL,error_code TEXT,started_at TEXT NOT NULL
);
CREATE INDEX source_requests_day ON source_requests(account_id,day);
CREATE TABLE external_actions (
    id TEXT PRIMARY KEY,job_id TEXT NOT NULL REFERENCES jobs(id),call_id TEXT NOT NULL,
    account_id TEXT NOT NULL REFERENCES source_accounts(id),operation TEXT NOT NULL,object_id TEXT NOT NULL,
    request_json TEXT NOT NULL,request_hash TEXT NOT NULL,source_key TEXT NOT NULL,expected_hash TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('prepared','started','confirmed','unknown','failed','cancelled')),
    result_json TEXT,error_code TEXT,checks INTEGER NOT NULL DEFAULT 0,next_check_at TEXT,
    created_at TEXT NOT NULL,updated_at TEXT NOT NULL,UNIQUE(job_id,call_id)
);
CREATE TABLE external_objects (
    account_id TEXT NOT NULL,object_id TEXT NOT NULL,mandate_id TEXT NOT NULL,source_key TEXT NOT NULL,
    action_id TEXT NOT NULL REFERENCES external_actions(id),PRIMARY KEY(account_id,object_id),
    UNIQUE(account_id,mandate_id,source_key)
);
CREATE TABLE external_approvals (
    id TEXT PRIMARY KEY,job_id TEXT NOT NULL REFERENCES jobs(id),request_hash TEXT NOT NULL,request_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','approved','rejected','invalidated')),
    source_event_id TEXT REFERENCES events(id),created_at TEXT NOT NULL,UNIQUE(job_id,request_hash)
);
CREATE TABLE job_external_sources (
    job_id TEXT NOT NULL,reference_revision INTEGER NOT NULL,account_id TEXT NOT NULL,stream TEXT NOT NULL,
    object_id TEXT NOT NULL,object_version INTEGER NOT NULL,PRIMARY KEY(job_id,reference_revision,account_id,stream,object_id),
    FOREIGN KEY(job_id,reference_revision) REFERENCES job_references(job_id,revision)
);
PRAGMA user_version=6;
COMMIT;
PRAGMA foreign_keys=ON;
