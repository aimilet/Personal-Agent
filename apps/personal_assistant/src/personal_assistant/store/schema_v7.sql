-- QQ 邮箱与本地提醒：替换活跃连接约束，停用 Google 执行链路，保留历史来源、会话及外部效果。
PRAGMA foreign_keys=OFF;
BEGIN IMMEDIATE;
CREATE TABLE retired_google_connections (
    id TEXT PRIMARY KEY,subject TEXT NOT NULL,gmail_label TEXT NOT NULL,calendar_id TEXT NOT NULL
);
INSERT INTO retired_google_connections SELECT id,subject,gmail_label,calendar_id FROM source_accounts;
CREATE TABLE source_accounts_next (
    id TEXT PRIMARY KEY,version INTEGER NOT NULL,
    -- retired_google 仅保存不可执行的历史身份，账号运行入口只接受 qq。
    provider TEXT NOT NULL CHECK(provider IN ('qq','retired_google')),
    email TEXT NOT NULL,credential_ref TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','active','disabled','auth_required','retired')),
    mailbox TEXT,interval_seconds INTEGER NOT NULL,daily_requests INTEGER NOT NULL,
    error_code TEXT,created_at TEXT NOT NULL,
    CHECK(provider!='qq' OR mailbox IS NOT NULL)
);
INSERT INTO source_accounts_next SELECT id,version+1,'retired_google',email,credential_ref,'retired',NULL,
    interval_seconds,daily_requests,'google_connector_retired',created_at FROM source_accounts;
DROP TABLE source_accounts;
ALTER TABLE source_accounts_next RENAME TO source_accounts;
CREATE UNIQUE INDEX unique_mail_account ON source_accounts(email,mailbox) WHERE provider='qq';
CREATE TABLE source_cursors_next (
    account_id TEXT NOT NULL REFERENCES source_accounts(id),stream TEXT NOT NULL,
    cursor_json TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'pending',next_sync_at TEXT,error_code TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(account_id,stream)
);
INSERT INTO source_cursors_next SELECT account_id,stream,cursor_json,'retired',next_sync_at,
    'google_connector_retired',attempts FROM source_cursors;
DROP TABLE source_cursors;
ALTER TABLE source_cursors_next RENAME TO source_cursors;
ALTER TABLE source_requests ADD COLUMN job_id TEXT;
ALTER TABLE source_requests ADD COLUMN call_id TEXT;
ALTER TABLE source_requests ADD COLUMN request_json TEXT;
ALTER TABLE source_requests ADD COLUMN result_json TEXT;
ALTER TABLE source_requests ADD COLUMN reconciled INTEGER NOT NULL DEFAULT 0 CHECK(reconciled IN (0,1));
CREATE UNIQUE INDEX unique_mail_receipt ON source_requests(job_id,call_id) WHERE call_id IS NOT NULL;
-- 跨 UID 世代只按已遗忘资料的完整规范正文摘要排除，不能依靠标题推断业务身份。
CREATE TABLE source_excluded_content (
    account_id TEXT NOT NULL,stream TEXT NOT NULL,content_hash TEXT NOT NULL,
    PRIMARY KEY(account_id,stream,content_hash)
);
UPDATE source_requests SET state='unknown',error_code='google_connector_retired' WHERE state='started';
UPDATE external_actions SET state='unknown',error_code='google_connector_retired' WHERE state='started';
UPDATE external_approvals SET state='invalidated' WHERE state IN ('pending','approved');
CREATE TABLE retired_google_mandates (mandate_id TEXT PRIMARY KEY REFERENCES mandates(id));
INSERT OR IGNORE INTO retired_google_mandates SELECT mandate_id FROM source_grants;
INSERT OR IGNORE INTO retired_google_mandates SELECT m.id FROM mandates m,json_each(m.deliverables_json) i
    WHERE json_extract(i.value,'$.kind')='calendar_event';
INSERT OR IGNORE INTO retired_google_mandates SELECT j.mandate_id FROM jobs j,
    json_each(j.delivery_contract_json,'$.items') i WHERE json_extract(i.value,'$.kind')='calendar_event';
UPDATE mandates SET status='paused',version=version+1 WHERE status='active'
    AND id IN (SELECT mandate_id FROM retired_google_mandates);
UPDATE jobs SET state='paused',stop_code='google_connector_retired'
    WHERE state IN ('queued','running','waiting_input','waiting_approval','waiting_effect','paused')
    AND mandate_id IN (SELECT mandate_id FROM retired_google_mandates);
DELETE FROM reference_updates WHERE job_id IN (SELECT id FROM jobs WHERE stop_code='google_connector_retired');
UPDATE jobs SET reference_dirty=0 WHERE stop_code='google_connector_retired';
-- 本地在途提醒工作需要显式更新工具契约；JSONL 与原调用、额度仍由会话迁移保留。
UPDATE jobs SET delivery_state='blocked' WHERE state IN ('queued','running','waiting_input','paused')
    AND budget_day IS NOT NULL AND json_extract(profile_json,'$.allow_reminders')=1
    AND mandate_id NOT IN (SELECT mandate_id FROM retired_google_mandates);
PRAGMA user_version=7;
COMMIT;
PRAGMA foreign_keys=ON;
