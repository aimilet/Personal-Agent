"""本地收件箱的可靠投递：建议的生成、入箱、展示与打开分开记录，工作通知与提醒使用独立通知表。"""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from personal_assistant.contracts import new_id, parse_time, timestamp
from personal_assistant.proactivity.analysis import next_day
from personal_assistant.proactivity.policy import current_suggestion
from personal_assistant.store.database import rows


def quiet_until(now, settings):
    """安静时段按本地时区计算；起止相同表示关闭，不建立额外周期任务。"""
    local = now.astimezone(ZoneInfo(settings.timezone))
    start, end = settings.quiet_start_hour, settings.quiet_end_hour
    quiet = start <= local.hour < end if start < end else local.hour >= start or local.hour < end
    if start == end or not quiet:
        return now
    result = local.replace(hour=end, minute=0, second=0, microsecond=0)
    if result <= local:
        result += timedelta(days=1)
    return result


def has_pending_input(connection, suggestion) -> bool:
    """同一对话有尚未解释或失败的新消息时，不发送可能已被纠正的旧建议。"""
    return connection.execute("""
        SELECT 1 FROM events pending JOIN events source ON source.id=?
        WHERE pending.conversation_id=source.conversation_id AND pending.kind='message'
        AND pending.sequence>source.sequence AND pending.state NOT IN ('applied','excluded') LIMIT 1""",
        (suggestion["source_event_id"],)).fetchone() is not None


def add_notice(connection, key: str, kind: str, object_id: str, conversation_id: str | None, text: str, now: str) -> None:
    """工作结果、问题、失败和提醒进入同一收件箱；稳定键使恢复重放不会重复通知。"""
    connection.execute("INSERT OR IGNORE INTO notices VALUES (?,?,?,?,?,?,?,NULL)",
                       (new_id("notice"), key, kind, object_id, conversation_id, text, now))


class Delivery:
    """只有本地收件箱已接入，外部通知渠道及其未知投递效果不在本批次范围。"""

    def __init__(self, database, settings, clock):
        """投递策略与判断共用配置，真实展示由交互层明确回执。"""
        self.db, self.settings, self.clock = database, settings, clock

    async def remind(self) -> bool:
        """到期提醒只投递一次；停机期间错过的提醒在恢复后补发一次，暂停的委托暂缓投递。"""
        from personal_assistant.proactivity.mandates import settle
        now = timestamp(self.clock())

        def commit(connection):
            """用户要求的提醒不受建议配额与安静时段限制，投递后核对一次性委托是否完成。"""
            due = rows(connection, """SELECT r.id,r.text,r.due_at,r.created_at,r.mandate_id,m.conversation_id FROM reminders r
                JOIN mandates m ON m.id=r.mandate_id WHERE r.state='pending' AND r.due_at<=? AND m.status='active'
                ORDER BY r.due_at,r.id LIMIT 16""", (now,))
            for item in due:
                # 显示原计划时刻及用户时区，停机补投递时不会把收到通知的时刻误当成提醒时间。
                local = parse_time(item["due_at"]).astimezone(ZoneInfo(self.settings.timezone))
                prefix = "已过期提醒" if item["due_at"] <= item["created_at"] else "提醒"
                text = f"{prefix}：{item['text']}\n原计划时刻：{local:%Y-%m-%d %H:%M}（{self.settings.timezone}）" if prefix == "已过期提醒" else f"提醒：{item['text']}\n提醒时间：{local:%Y-%m-%d %H:%M}（{self.settings.timezone}）"
                add_notice(connection, f"reminder:{item['id']}", "reminder", item["id"], item["conversation_id"],
                           text, now)
                connection.execute("UPDATE reminders SET state='delivered',delivered_at=? WHERE id=?", (now, item["id"]))
                settle(connection, item["mandate_id"], now)
            return bool(due)

        return await self.db.call(commit, write=True)

    async def notices(self, *, history: bool = False) -> list[dict]:
        """默认只返回尚未展示的通知；查询本身不写展示回执。"""
        condition = "" if history else "WHERE shown_at IS NULL"
        order = "DESC" if history else "ASC"
        return await self.db.call(lambda connection: rows(connection, f"""SELECT id,kind,object_id,conversation_id,
            text,created_at,shown_at FROM notices {condition} ORDER BY created_at {order},id {order} LIMIT 100"""))

    async def notice_shown(self, notice_id: str) -> None:
        """终端实际输出后记录展示时间，重复回执保留首次时间。"""
        from p_ai.common.validation import HarnessError
        from personal_assistant.contracts import identifier
        identifier(notice_id)

        def commit(connection):
            """未知 ID 不伪造新的通知记录。"""
            cursor = connection.execute("UPDATE notices SET shown_at=COALESCE(shown_at,?) WHERE id=?",
                                        (timestamp(self.clock()), notice_id))
            if cursor.rowcount != 1:
                raise HarnessError("notice_not_found", "通知不存在")

        await self.db.call(commit, write=True)

    async def deliver(self) -> bool:
        """依次检查到期、版本、待处理输入和打扰预算，再原子写入收件箱。"""
        now = self.clock()
        stamp = timestamp(now)

        def commit(connection):
            """延后只移动展示时刻，不启动研究或再次生成模型建议。"""
            changed = False
            entries = rows(connection, """SELECT * FROM suggestions
                WHERE state IN ('queued','deferred','available','opened') ORDER BY created_at,id""")
            for suggestion in entries:
                if suggestion["expires_at"] <= stamp:
                    connection.execute("UPDATE suggestions SET state='expired' WHERE id=?", (suggestion["id"],))
                    changed = True
                    continue
                if not current_suggestion(connection, suggestion, stamp):
                    connection.execute("UPDATE suggestions SET state='invalidated' WHERE id=?", (suggestion["id"],))
                    changed = True
                    continue
                if suggestion["state"] in ("available", "opened") or has_pending_input(connection, suggestion):
                    continue
                if suggestion["not_before"] is None or suggestion["not_before"] > stamp:
                    continue
                next_time = quiet_until(now, self.settings)
                local = now.astimezone(ZoneInfo(self.settings.timezone))
                start = timestamp(datetime.combine(local.date(), time.min, local.tzinfo))
                tomorrow = timestamp(next_day(now, self.settings.timezone))
                delivered = connection.execute(
                    "SELECT count(*) FROM deliveries WHERE delivered_at>=? AND delivered_at<?", (start, tomorrow)).fetchone()[0]
                if delivered >= self.settings.daily_suggestions:
                    next_time = max(next_time, parse_time(tomorrow))
                last = connection.execute("SELECT max(delivered_at) FROM deliveries").fetchone()[0]
                if last:
                    next_time = max(next_time, parse_time(last) + timedelta(seconds=self.settings.cooldown_seconds))
                if next_time > now:
                    connection.execute("UPDATE suggestions SET not_before=? WHERE id=?",
                                       (timestamp(next_time), suggestion["id"]))
                    changed = True
                    continue
                connection.execute("INSERT OR IGNORE INTO deliveries VALUES (?,?,?,'inbox',?,NULL,NULL)",
                                   (new_id("delivery"), suggestion["id"], suggestion["generation"], stamp))
                connection.execute("UPDATE suggestions SET state='available' WHERE id=?", (suggestion["id"],))
                changed = True
            return changed

        return await self.db.call(commit, write=True)

    async def list(self, *, history: bool = False) -> list[dict]:
        """查询不会被当成展示或采纳；调用方实际输出后再显式记录展示回执。"""
        def read(connection):
            """结果带稳定投递 ID，使同一次展示回执可幂等重放。"""
            condition = "" if history else "WHERE s.state IN ('available','opened')"
            values = rows(connection, f"""SELECT s.*,d.id AS delivery_id,d.shown_at,d.opened_at,
                c.id AS conversation_id FROM suggestions s
                LEFT JOIN deliveries d ON d.suggestion_id=s.id AND d.generation=s.generation
                LEFT JOIN conversations c ON c.suggestion_id=s.id {condition}
                ORDER BY s.created_at DESC LIMIT 100""")
            if history:
                return values
            now = timestamp(self.clock())
            return [item for item in values if current_suggestion(connection, item, now)
                    and not has_pending_input(connection, item)]
        return await self.db.call(read)

    async def displayed(self, delivery_id: str):
        """实际终端输出后标记展示，不增加投递次数或反馈贡献。"""
        from p_ai.common.validation import HarnessError
        from personal_assistant.contracts import identifier
        identifier(delivery_id)
        def commit(connection):
            """错误回执不伪造新投递，重复回执保留首次展示时间。"""
            cursor = connection.execute("UPDATE deliveries SET shown_at=COALESCE(shown_at,?) WHERE id=?",
                                        (timestamp(self.clock()), delivery_id))
            if cursor.rowcount != 1:
                raise HarnessError("delivery_not_found", "投递记录不存在")
        await self.db.call(commit, write=True)
