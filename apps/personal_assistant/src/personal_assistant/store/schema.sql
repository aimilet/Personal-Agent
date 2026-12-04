-- 版本 1：第一批建议闭环的基础表；委托与后台工作由 schema_v2.sql 显式升级加入。
BEGIN IMMEDIATE;
CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO metadata VALUES ('revision', '0');
CREATE TABLE conversations (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, suggestion_id TEXT UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT UNIQUE NOT NULL, source TEXT NOT NULL, account TEXT NOT NULL,
    source_event_id TEXT NOT NULL, kind TEXT NOT NULL,
    conversation_id TEXT REFERENCES conversations(id), body TEXT NOT NULL,
    body_hash TEXT NOT NULL, occurred_at TEXT NOT NULL, received_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('received','analyzing','ready_to_apply','retry_due','applied','failed','excluded')),
    attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT,
    reply TEXT, error_code TEXT,
    UNIQUE(source, account, source_event_id)
);
CREATE INDEX pending_events ON events(state, next_attempt_at, sequence);
CREATE TABLE event_conflicts (
    event_id TEXT NOT NULL REFERENCES events(id), conflicting_hash TEXT NOT NULL,
    received_at TEXT NOT NULL, PRIMARY KEY (event_id, conflicting_hash)
);
CREATE TABLE source_exclusions (
    source TEXT NOT NULL, account TEXT NOT NULL, source_event_id TEXT NOT NULL,
    PRIMARY KEY (source, account, source_event_id)
);
CREATE TABLE analyses (
    id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(id),
    attempt INTEGER NOT NULL, input_revision INTEGER NOT NULL,
    prompt_version INTEGER NOT NULL, schema_version INTEGER NOT NULL,
    context_json TEXT, response_text TEXT, proposal_json TEXT,
    state TEXT NOT NULL, error_code TEXT, created_at TEXT NOT NULL,
    UNIQUE(event_id, attempt)
);
CREATE TABLE analysis_sources (
    analysis_id TEXT NOT NULL REFERENCES analyses(id), event_id TEXT NOT NULL REFERENCES events(id),
    PRIMARY KEY (analysis_id, event_id)
);
CREATE TABLE budget_allocations (
    analysis_id TEXT PRIMARY KEY REFERENCES analyses(id), day TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved','settled','unknown')),
    usage_json TEXT, policy_version TEXT NOT NULL
);
CREATE INDEX budget_day ON budget_allocations(day);
CREATE TABLE memories (id TEXT PRIMARY KEY, version INTEGER NOT NULL CHECK(version > 0));
CREATE TABLE memory_versions (
    memory_id TEXT NOT NULL REFERENCES memories(id), version INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('episodic','semantic','procedural')),
    subject TEXT NOT NULL CHECK(subject IN ('user','other','unknown')),
    scope TEXT NOT NULL, content TEXT NOT NULL, confirmation TEXT NOT NULL,
    source_event_id TEXT NOT NULL REFERENCES events(id), quote TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('active','superseded','withdrawn')),
    valid_until TEXT, created_at TEXT NOT NULL,
    PRIMARY KEY (memory_id, version)
);
CREATE TABLE memory_evidence (
    memory_id TEXT NOT NULL, version INTEGER NOT NULL, event_id TEXT NOT NULL REFERENCES events(id),
    PRIMARY KEY(memory_id, version, event_id),
    FOREIGN KEY(memory_id, version) REFERENCES memory_versions(memory_id, version)
);
CREATE TABLE matters (
    id TEXT PRIMARY KEY, version INTEGER NOT NULL, title TEXT NOT NULL, scope TEXT NOT NULL,
    detail TEXT NOT NULL, intent TEXT NOT NULL, status TEXT NOT NULL,
    source_event_id TEXT NOT NULL REFERENCES events(id), occurred_at TEXT NOT NULL,
    input_hash TEXT NOT NULL
);
CREATE TABLE decisions (
    id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(id),
    matter_id TEXT NOT NULL REFERENCES matters(id), matter_version INTEGER NOT NULL,
    input_revision INTEGER NOT NULL, memory_versions TEXT NOT NULL, policy_version TEXT NOT NULL,
    selection TEXT NOT NULL CHECK(selection IN ('ignore','review_later','notify')),
    reason TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE suggestions (
    id TEXT PRIMARY KEY, matter_id TEXT NOT NULL REFERENCES matters(id), matter_version INTEGER NOT NULL,
    decision_id TEXT NOT NULL UNIQUE REFERENCES decisions(id), choice_id TEXT NOT NULL UNIQUE,
    fingerprint TEXT NOT NULL UNIQUE, help_type TEXT NOT NULL, scope TEXT NOT NULL,
    text TEXT NOT NULL, reason TEXT NOT NULL, source_event_id TEXT NOT NULL REFERENCES events(id),
    state TEXT NOT NULL CHECK(state IN ('queued','available','opened','deferred','dismissed','invalidated','expired')),
    not_before TEXT, expires_at TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE deliveries (
    id TEXT PRIMARY KEY, suggestion_id TEXT NOT NULL REFERENCES suggestions(id),
    generation INTEGER NOT NULL, channel TEXT NOT NULL, delivered_at TEXT NOT NULL,
    shown_at TEXT, opened_at TEXT, UNIQUE(suggestion_id, generation, channel)
);
CREATE TABLE feedback_contributions (
    account TEXT NOT NULL, choice_id TEXT NOT NULL REFERENCES suggestions(choice_id),
    dimension TEXT NOT NULL, value INTEGER NOT NULL CHECK(value IN (-1,0,1)),
    source_event_id TEXT NOT NULL REFERENCES events(id), revision INTEGER NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(account, choice_id, dimension)
);
CREATE TABLE controls (
    target_kind TEXT NOT NULL CHECK(target_kind IN ('matter','category')),
    target_key TEXT NOT NULL, version INTEGER NOT NULL, source_event_id TEXT NOT NULL REFERENCES events(id),
    PRIMARY KEY(target_kind, target_key)
);
CREATE TABLE outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT, unique_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK(kind IN ('reconsider','note')),
    object_id TEXT NOT NULL, version INTEGER NOT NULL, payload_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
    not_before TEXT, error_code TEXT
);
CREATE INDEX pending_outbox ON outbox(state, not_before, id);
CREATE TABLE note_publications (
    memory_id TEXT PRIMARY KEY REFERENCES memories(id),
    version INTEGER NOT NULL, content_hash TEXT NOT NULL
);
PRAGMA user_version = 1;
COMMIT;
