"""为图事务登记进程身份并等待旧事务结束；重建前只处理本账本已记录的事务，不触碰其他客户端。"""

import asyncio
from contextlib import asynccontextmanager
import time
from uuid import uuid4

from neo4j import AsyncGraphDatabase, Query, unit_of_work
from graphiti_core.driver.driver import GraphDriverSession, GraphProvider
from graphiti_core.driver.neo4j_driver import Neo4jDriver, _Neo4jTransaction
from p_ai.common.validation import HarnessError
from assistant_graph.search import BoundedSearchOperations


QUERY_TIMEOUT = 30


class TaggedSession(GraphDriverSession):
    """为 Graphiti 的会话与显式事务入口补充相同元数据。"""

    provider = GraphProvider.NEO4J

    def __init__(self, session, metadata):
        """包装原生会话，不改变查询或参数内容。"""
        self.session, self.metadata = session, metadata

    async def __aenter__(self):
        """保留原生连接获取顺序。"""
        await self.session.__aenter__()
        return self

    async def __aexit__(self, *args):
        """原生会话负责提交后的资源清理。"""
        return await self.session.__aexit__(*args)

    async def close(self):
        """批量写入使用显式关闭；与上下文退出一样交回原生会话清理。"""
        await self.session.close()

    async def execute_write(self, function, *args, **kwargs):
        """每次创建独立装饰函数，不修改上游共享回调的元数据。"""
        @unit_of_work(metadata=self.metadata, timeout=QUERY_TIMEOUT)
        async def tagged(transaction, *values, **named):
            """同一事务的所有语句共享进程身份。"""
            return await function(transaction, *values, **named)
        return await self.session.execute_write(tagged, *args, **kwargs)

    async def execute_read(self, function, *args, **kwargs):
        """只读事务同样可在进程退出后识别。"""
        @unit_of_work(metadata=self.metadata, timeout=QUERY_TIMEOUT)
        async def tagged(transaction, *values, **named):
            """直接调用原始读取函数。"""
            return await function(transaction, *values, **named)
        return await self.session.execute_read(tagged, *args, **kwargs)

    async def begin_transaction(self, **kwargs):
        """显式事务也必须携带所属进程标记。"""
        return await self.session.begin_transaction(**{**kwargs, "metadata": self.metadata, "timeout": QUERY_TIMEOUT})

    async def run(self, cypher_query_, parameters=None, **kwargs):
        """自动提交语句用原生 Query 的元数据参数。"""
        return await self.session.run(Query(cypher_query_, metadata=self.metadata, timeout=QUERY_TIMEOUT),
                                      parameters={**(parameters or {}), **kwargs})


class TaggedDriver(Neo4jDriver):
    """固定 Graphiti 0.31.2 的驱动接合，关闭数据库驱动的隐式事务重试。"""

    def __init__(self, uri, user, password, namespace, ledger):
        """连接对象构造不执行网络；上游初始化任务开始前换成显式限制的原生驱动。"""
        self.instance = uuid4().hex
        self.metadata = {"p_ai_namespace": namespace, "p_ai_worker": self.instance}
        self.connection = ledger.connection
        self.connection.execute("CREATE TABLE IF NOT EXISTS graph_workers (id TEXT PRIMARY KEY)")
        self.connection.execute("INSERT INTO graph_workers VALUES (?)", (self.instance,))
        super().__init__(uri, user, password)
        self.unused_client = self.client
        self.client = AsyncGraphDatabase.driver(uri, auth=(user, password), max_transaction_retry_time=0,
                                                connection_timeout=10, max_connection_pool_size=8)
        self._search_ops = BoundedSearchOperations()

    async def execute_query(self, cypher_query_, **kwargs):
        """所有 Graphiti 单语句调用带相同身份，查询文本不被重写。"""
        return await super().execute_query(Query(cypher_query_, metadata=self.metadata, timeout=QUERY_TIMEOUT), **kwargs)

    def session(self, database=None):
        """保留库的会话接口并补充事务元数据。"""
        return TaggedSession(self.client.session(database=database or self._database), self.metadata)

    @asynccontextmanager
    async def transaction(self):
        """复用固定版本的事务包装，确保批量持久化也可对账。"""
        async with self.session() as session:
            transaction = await session.begin_transaction()
            try:
                yield _Neo4jTransaction(transaction)
                await transaction.commit()
            except BaseException:
                await transaction.rollback()
                raise

    async def synchronize(self):
        """关闭未使用连接对象，再等待本账本先前进程的事务消失；无权限确认时拒绝继续。"""
        if self.unused_client is not None:
            await self.unused_client.close()
            self.unused_client = None
        previous = [row[0] for row in self.connection.execute("SELECT id FROM graph_workers WHERE id!=?", (self.instance,))]
        if not previous:
            return
        if len(previous) > 10000:
            raise HarnessError("graph_worker_history_limit", "待对账的图进程身份超过上限")
        deadline = time.monotonic() + 10
        while True:
            # Neo4j 保留已终止事务的可见记录，直到旧连接释放；该状态已禁止后续写入和提交。
            records, _, _ = await self.execute_query("SHOW TRANSACTIONS YIELD transactionId,metaData,status "
                "WHERE metaData.p_ai_namespace=$namespace AND metaData.p_ai_worker IN $workers "
                "AND NOT status STARTS WITH 'Terminated' RETURN transactionId",
                namespace=self.metadata["p_ai_namespace"], workers=previous, routing_="r")
            identifiers = [row["transactionId"] for row in records]
            if not identifiers:
                self.connection.execute("DELETE FROM graph_workers WHERE id!=?", (self.instance,))
                return
            if time.monotonic() >= deadline:
                raise HarnessError("graph_transactions_active", "先前图进程的事务尚未结束，保持隔离")
            await self.execute_query("TERMINATE TRANSACTIONS $transactions", transactions=identifiers)
            await asyncio.sleep(0.05)

    async def close(self):
        """两个连接对象都属于本进程，关闭不清理图或预算数据。"""
        try:
            await super().close()
        finally:
            if self.unused_client is not None:
                await self.unused_client.close()
                self.unused_client = None
