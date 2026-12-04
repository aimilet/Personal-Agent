-- M2 保存图更新意图、来源映射与已发布修订；业务记忆仍是唯一事实提交入口。
BEGIN IMMEDIATE;
CREATE TABLE graph_updates (
    sequence INTEGER PRIMARY KEY,id TEXT UNIQUE NOT NULL,kind TEXT NOT NULL CHECK(kind IN ('index','forget')),
    memory_id TEXT,version INTEGER,source_id TEXT,payload_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,error_code TEXT,created_at TEXT NOT NULL
);
CREATE INDEX graph_updates_ready ON graph_updates(state,next_attempt_at,sequence);
CREATE TABLE graph_bindings (
    memory_id TEXT NOT NULL,version INTEGER NOT NULL,source_id TEXT NOT NULL,
    episode_id TEXT NOT NULL,graph_revision INTEGER NOT NULL,PRIMARY KEY(memory_id,version)
);
CREATE TABLE graph_projection_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),revision INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'pending',error_code TEXT,configured INTEGER NOT NULL DEFAULT 0 CHECK(configured IN (0,1))
);
INSERT INTO graph_projection_state(singleton) VALUES (1);
CREATE TABLE memory_view_updates (
    kind TEXT NOT NULL,object_id TEXT NOT NULL,version INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',error_code TEXT,PRIMARY KEY(kind,object_id,version)
);
CREATE TABLE memory_view_publications (
    kind TEXT NOT NULL,object_id TEXT NOT NULL,version INTEGER NOT NULL,content_hash TEXT NOT NULL,
    PRIMARY KEY(kind,object_id)
);
CREATE TABLE graph_entity_sources (
    entity_id TEXT NOT NULL,name TEXT NOT NULL,memory_id TEXT NOT NULL,version INTEGER NOT NULL,source_id TEXT NOT NULL,
    PRIMARY KEY(entity_id,memory_id,version)
);
CREATE TABLE preference_inductions (
    dimension TEXT PRIMARY KEY,revision INTEGER NOT NULL,strategy_version INTEGER NOT NULL,
    evidence_hash TEXT NOT NULL,evidence_json TEXT NOT NULL,omitted_groups INTEGER NOT NULL,
    positive INTEGER NOT NULL,negative INTEGER NOT NULL,withdrawn INTEGER NOT NULL,
    first_at TEXT,last_at TEXT,updated_at TEXT NOT NULL,
    confirmation TEXT NOT NULL CHECK(confirmation='candidate')
);
INSERT INTO graph_updates(id,kind,memory_id,version,source_id,payload_json,created_at)
    SELECT 'gindex_'||v.memory_id||'_'||v.version,'index',v.memory_id,v.version,v.source_event_id,'{}',v.created_at
    FROM memory_versions v JOIN events e ON e.id=v.source_event_id
    WHERE v.status IN ('active','superseded') AND e.state!='excluded' AND v.content!=''
    ORDER BY v.created_at,v.memory_id,v.version;
PRAGMA user_version = 5;
COMMIT;
