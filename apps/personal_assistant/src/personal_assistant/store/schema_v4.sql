-- M1 将当前参考指针、每次快照和更正待办纳入业务事务；旧工作必须经过显式会话转换。
BEGIN IMMEDIATE;
ALTER TABLE jobs ADD COLUMN reference_revision INTEGER NOT NULL DEFAULT 0 CHECK(reference_revision>=0);
ALTER TABLE jobs ADD COLUMN reference_dirty INTEGER NOT NULL DEFAULT 1 CHECK(reference_dirty IN (0,1));
CREATE TABLE job_references (
    job_id TEXT NOT NULL REFERENCES jobs(id), revision INTEGER NOT NULL CHECK(revision>0),
    snapshot_json TEXT NOT NULL, context_json TEXT NOT NULL, sources_json TEXT NOT NULL,
    created_at TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY(job_id,revision)
);
CREATE TABLE job_reference_objects (
    job_id TEXT NOT NULL, revision INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('memory','matter')), object_id TEXT NOT NULL, object_version INTEGER NOT NULL,
    PRIMARY KEY(job_id,revision,kind,object_id), FOREIGN KEY(job_id,revision) REFERENCES job_references(job_id,revision)
);
CREATE INDEX reference_objects_lookup ON job_reference_objects(kind,object_id,job_id,revision);
CREATE TABLE reference_updates (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id), requested_at TEXT NOT NULL,
    cause_kind TEXT NOT NULL, cause_id TEXT NOT NULL
);
UPDATE jobs SET delivery_state='blocked',stop_code='reference_migration_required'
    WHERE state IN ('queued','running','waiting_input','paused') AND delivery_state!='blocked';
PRAGMA user_version = 4;
COMMIT;
