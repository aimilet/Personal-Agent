-- M0 交付验收：冻结要求、候选检查与发布报告分开保存；旧工作必须经过显式迁移才能继续执行。
BEGIN IMMEDIATE;
ALTER TABLE mandates ADD COLUMN deliverables_json TEXT;
ALTER TABLE jobs ADD COLUMN delivery_contract_json TEXT;
ALTER TABLE jobs ADD COLUMN delivery_check_json TEXT;
ALTER TABLE jobs ADD COLUMN delivery_report_json TEXT;
ALTER TABLE jobs ADD COLUMN delivery_state TEXT NOT NULL DEFAULT 'blocked'
    CHECK(delivery_state IN ('blocked','pending','checked','passed','historical','withdrawn','failed'));
ALTER TABLE jobs ADD COLUMN session_file TEXT;
UPDATE jobs SET delivery_state='historical' WHERE state IN ('completed','failed','cancelled');
UPDATE jobs SET delivery_state='withdrawn' WHERE state='withdrawn';
UPDATE jobs SET stop_code='delivery_contract_required' WHERE delivery_state='blocked';
CREATE TABLE job_migrations (
    job_id TEXT PRIMARY KEY REFERENCES jobs(id), source_file TEXT, source_sha256 TEXT,
    target_file TEXT, target_sha256 TEXT, error_code TEXT, migrated_at TEXT NOT NULL
);
-- 旧的工作提案缺少交付要求，不能在升级后静默变成已授权工作；保留响应和调用消耗供检查。
UPDATE analyses SET state='rejected',error_code='delivery_contract_upgrade'
    WHERE state='ready' AND (json_type(proposal_json,'$.mandate')='object'
                            OR json_array_length(proposal_json,'$.mandate_matches')>0);
UPDATE events SET state='failed',error_code='delivery_contract_upgrade'
    WHERE id IN (SELECT event_id FROM analyses WHERE error_code='delivery_contract_upgrade') AND state='ready_to_apply';
PRAGMA user_version = 3;
COMMIT;
