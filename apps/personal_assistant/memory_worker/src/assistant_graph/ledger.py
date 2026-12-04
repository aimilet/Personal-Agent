"""图维护的持久模型额度与调用事实；预留先于网络，未知调用占用原额度且不保存记忆正文。"""

from contextlib import ExitStack
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import sqlite3

from p_ai.app.storage import directory, open_file
from p_ai.common.validation import HarnessError


class Ledger:
    """单工作进程的同步短事务；按 UTC 日计量，与业务记忆数据库各自保存所属事实。"""

    def __init__(self, root: Path, *, model_limit: int, embedding_limit: int):
        """仅在受管私有目录建立账本，不记录模型端点、凭据、输入或输出正文。"""
        if any(type(value) is not int or not 1 <= value <= 10000 for value in (model_limit, embedding_limit)):
            raise HarnessError("invalid_graph_budget", "图维护日调用额度须为 1 至 10000 的整数")
        self.limits = {"model": model_limit, "embedding": embedding_limit}
        self.stack = ExitStack()
        parent = self.stack.enter_context(directory(root, create=True, private=True))
        lock = self.stack.enter_context(open_file(parent, "worker.lock", os.O_RDWR | os.O_CREAT))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.stack.close()
            raise HarnessError("graph_worker_in_use", "此图记忆目录已由另一个工作进程使用") from None
        with open_file(parent, "model-ledger.sqlite3", os.O_RDWR | os.O_CREAT):
            pass
        self.connection = sqlite3.connect(root / "model-ledger.sqlite3", autocommit=True)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.execute("PRAGMA secure_delete=ON")
        self.connection.executescript("""CREATE TABLE IF NOT EXISTS calls (
            id INTEGER PRIMARY KEY, day TEXT NOT NULL, operation_id TEXT NOT NULL,
            kind TEXT NOT NULL, state TEXT NOT NULL, model TEXT NOT NULL,
            input_tokens INTEGER, output_tokens INTEGER, error_code TEXT,
            started_at TEXT NOT NULL, finished_at TEXT);
            CREATE INDEX IF NOT EXISTS calls_day_kind ON calls(day,kind);""")
        # 未收到终态的请求仍已发出；重开只标记未知，不重新赠送额度。
        self.connection.execute("UPDATE calls SET state='unknown',error_code='process_interrupted' WHERE state='started'")

    def reserve(self, operation_id: str, kind: str, model: str) -> int:
        """一个真实 HTTP 请求对应一个预留，重试必须重新计量。"""
        if kind not in self.limits:
            raise HarnessError("invalid_graph_call", "未知图模型调用类型")
        now = datetime.now(timezone.utc).isoformat()
        day = now[:10]
        con = self.connection
        con.execute("BEGIN IMMEDIATE")
        try:
            count = con.execute("SELECT count(*) FROM calls WHERE day=? AND kind=?", (day, kind)).fetchone()[0]
            if count >= self.limits[kind]:
                raise HarnessError("graph_daily_budget", "图维护当日调用额度已用尽")
            row = con.execute("INSERT INTO calls(day,operation_id,kind,state,model,started_at) VALUES (?,?,?,'started',?,?)",
                              (day, operation_id, kind, model, now))
            con.execute("COMMIT")
            return row.lastrowid
        except BaseException:
            con.execute("ROLLBACK")
            raise

    def settle(self, call_id: int, *, input_tokens=None, output_tokens=None, error_code=None, response=False):
        """服务端未返回用量时保留 NULL；响应不合业务 schema 也不是免费请求。"""
        for value in (input_tokens, output_tokens):
            if value is not None and (type(value) is not int or value < 0):
                raise HarnessError("invalid_graph_usage", "图模型用量必须为非负整数或未知")
        self.connection.execute("""UPDATE calls SET state=?,input_tokens=?,output_tokens=?,error_code=?,finished_at=?
            WHERE id=? AND state='started'""", ("settled" if response else "unknown", input_tokens, output_tokens,
            error_code, datetime.now(timezone.utc).isoformat(), call_id))

    def summary(self) -> dict:
        """汇总真实请求与未知覆盖，供回执和验收检查；不把 NULL 计为已知零。"""
        result = {}
        for kind in self.limits:
            row = dict(self.connection.execute("""SELECT count(*) AS calls,
                sum(input_tokens) AS input_tokens,sum(output_tokens) AS output_tokens,
                sum(CASE WHEN input_tokens IS NULL THEN 1 ELSE 0 END) AS unknown_input,
                sum(CASE WHEN state='unknown' THEN 1 ELSE 0 END) AS unknown_calls
                FROM calls WHERE kind=?""", (kind,)).fetchone())
            result[kind] = row
        return result

    def available(self) -> dict:
        """来源调用前核对当天余额；额度在来源之间耗尽时保留检查点，实际请求仍逐次预留。"""
        day = datetime.now(timezone.utc).date().isoformat()
        return {kind: limit - self.connection.execute("SELECT count(*) FROM calls WHERE day=? AND kind=?",
            (day, kind)).fetchone()[0] for kind, limit in self.limits.items()}

    def close(self):
        """关闭账本和私有目录句柄；调用者先停止所有 HTTP 请求。"""
        try:
            self.connection.close()
        finally:
            self.stack.close()
