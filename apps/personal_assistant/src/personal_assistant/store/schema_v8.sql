-- 提醒时间意图与可配置轮询：由显式迁移入口执行；JSONL、UID 游标和已用请求额度保持原事实。
BEGIN IMMEDIATE;
-- 已发布的默认 500 次不足以覆盖 60 秒空轮询；其它自定义额度保持原值。
UPDATE source_accounts SET daily_requests=3000 WHERE provider='qq' AND daily_requests=500;
-- schedule_reminder 参数契约已变化，已开始的提醒工作必须先转换原会话，不能直接换执行器。
UPDATE jobs SET delivery_state='blocked' WHERE state IN
    ('queued','running','waiting_input','waiting_approval','waiting_effect','paused')
    AND budget_day IS NOT NULL AND json_extract(profile_json,'$.allow_reminders')=1
    AND mandate_id NOT IN (SELECT mandate_id FROM retired_google_mandates);
PRAGMA user_version=8;
COMMIT;
