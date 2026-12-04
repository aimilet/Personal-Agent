"""SQLite 生命周期、进程互斥、显式版本升级与事务；连接只在专用单线程内创建和访问。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import fcntl
from importlib.resources import files
import os
from pathlib import Path
import sqlite3
from typing import Callable, TypeVar

from p_ai.app.storage import directory, open_file
from p_ai.common.validation import HarnessError

T = TypeVar("T")
SCHEMA_VERSION = 8


def script(name: str) -> str:
    """读取随包发布的 SQL；版本脚本是宿主固定内容，不拼接任何外部输入。"""
    return files("personal_assistant.store").joinpath(name).read_text(encoding="utf-8")


def revision(connection: sqlite3.Connection) -> int:
    """全局业务版本用于拒绝模型等待期间已经过时的提案。"""
    return int(connection.execute("SELECT value FROM metadata WHERE key='revision'").fetchone()[0])


def advance_revision(connection: sqlite3.Connection) -> int:
    """与业务修改在同一事务提交；输入事件入库和展示观察不伪造事实变化。"""
    result = revision(connection) + 1
    connection.execute("UPDATE metadata SET value=? WHERE key='revision'", (str(result),))
    return result


def rows(connection: sqlite3.Connection, sql: str, parameters: tuple = ()) -> list[dict]:
    """把行转换为独立字典，避免连接对象或游标逃离存储线程。"""
    return [dict(row) for row in connection.execute(sql, parameters)]


class Database:
    """一个运行应用独占数据目录；第二进程明确拒绝，不抢占正在推理的事件。"""

    def __init__(self, root: Path, *, maintenance: bool = False):
        """仅保存路径；在线程打开前不创建数据库连接。"""
        self.root = root
        self.maintenance = maintenance
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="assistant-sqlite")
        self._stack = ExitStack()
        self._connection: sqlite3.Connection | None = None
        self.on_commit = None

    async def open(self):
        """启动专用线程并读取明确 schema 版本，损坏或未知版本直接停止。"""
        try:
            await self.call(lambda _: None, opening=True)
        except BaseException:
            await self.close()
            raise
        return self

    def _open(self):
        """数据库、锁和目录均私有；SQLite 只执行显式事务且保持完整同步。"""
        state = self.root / "state"
        self._stack.enter_context(directory(self.root, private=True))
        parent = self._stack.enter_context(directory(state, private=True))
        lock_fd = self._stack.enter_context(open_file(parent, "application.lock", os.O_CREAT | os.O_RDWR))
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise HarnessError("assistant_in_use", "助理数据正由另一个进程使用，请回到已运行的终端") from None
        with open_file(parent, "assistant.sqlite3", os.O_RDWR | (0 if self.maintenance else os.O_CREAT)):
            pass
        # 不接管链接形式的遗留辅助文件；本批次没有可访问 state 的模型工具。
        for suffix in ("-journal", "-wal", "-shm"):
            name = "assistant.sqlite3" + suffix
            if os.path.lexists(state / name):
                with open_file(parent, name, os.O_RDONLY):
                    pass
        connection = sqlite3.connect(str(state / "assistant.sqlite3"), autocommit=True, timeout=5)
        self._connection = connection
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA secure_delete=ON")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == 0 and not self.maintenance:
            if connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchone():
                raise HarnessError("unsupported_database", "数据库没有可识别的版本，未修改现有表")
            # 新库与显式升级使用同一 SQL 链；已有用户库只允许 migrate 命令升级。
            for name in ("schema.sql", *(f"schema_v{number}.sql" for number in range(2, SCHEMA_VERSION + 1))):
                connection.executescript(script(name))
            version = SCHEMA_VERSION
        if version not in range(1, SCHEMA_VERSION + 1):
            raise HarnessError("unsupported_database", "数据库版本不受当前应用支持")
        if version != SCHEMA_VERSION and not self.maintenance:
            raise HarnessError("database_upgrade_required", "请先停止宿主并运行 personal-assistant migrate 查看及显式升级旧数据")
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise HarnessError("database_corrupt", "业务数据库完整性检查失败")

    async def call(self, operation: Callable[[sqlite3.Connection], T], *, write: bool = False,
                   opening: bool = False) -> T:
        """串行执行短读或短事务；操作内禁止网络调用及异步等待。"""
        def execute():
            """显式 SQL 提交和回滚，避免 autocommit=True 下 commit() 不生效。"""
            if opening:
                self._open()
            if self._connection is None:
                raise HarnessError("database_closed", "业务数据库尚未打开或已经关闭")
            connection = self._connection
            if not write:
                return operation(connection)
            connection.execute("BEGIN IMMEDIATE")
            try:
                result = operation(connection)
                connection.execute("COMMIT")
                return result
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

        result = await asyncio.get_running_loop().run_in_executor(self._executor, execute)
        if write and self.on_commit is not None:
            self.on_commit()  # 只在事务成功后通知宿主视图，不把 UI 回调放进数据库线程。
        return result

    async def close(self):
        """等此前已排队事务退出后再关闭连接和进程锁，不中断正在提交的事务。"""
        def finish():
            """连接和持久锁均在所属线程释放，失败仍继续释放文件描述符。"""
            try:
                if self._connection is not None:
                    self._connection.close()
                    self._connection = None
            finally:
                self._stack.close()

        await asyncio.get_running_loop().run_in_executor(self._executor, finish)
        self._executor.shutdown(wait=True)
