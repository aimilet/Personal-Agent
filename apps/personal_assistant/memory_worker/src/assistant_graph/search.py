"""限定 Graphiti 的关系展开量；复用其候选解析和 RRF，只替换缺少逐节点边界的 Neo4j BFS。"""

from graphiti_core.driver.driver import GraphProvider
from graphiti_core.driver.neo4j.operations.search_ops import Neo4jSearchOperations
from graphiti_core.driver.record_parsers import entity_edge_from_record, entity_node_from_record
from graphiti_core.models.edges.edge_db_queries import get_entity_edge_return_query
from graphiti_core.models.nodes.node_db_queries import get_entity_node_return_query
from graphiti_core.search.search_filters import edge_search_filter_query_constructor, node_search_filter_query_constructor


class BoundedSearchOperations(Neo4jSearchOperations):
    """最多两层、64 个起点、每点 16 个相邻项；从 Entity.uuid 索引进入，避免反向全图展开。"""

    async def _expand(self, executor, origins, max_depth, filters, groups, limit, *, edges):
        """每层在数据库中先限制相邻项，再解析返回值；总结果和下一层起点也有独立上限。"""
        frontier, found = list(dict.fromkeys(origins or []))[:64], {}
        visited = set(frontier)
        constructor = edge_search_filter_query_constructor if edges else node_search_filter_query_constructor
        conditions, params = constructor(filters, GraphProvider.NEO4J)
        conditions.append("m.group_id = n.group_id" if edges else "n.group_id = origin.group_id")
        if groups is not None:
            conditions.append("n.group_id IN $groups")
            params["groups"] = groups
        root = "n" if edges else "origin"
        target = "m" if edges else "n"
        projection = get_entity_edge_return_query(GraphProvider.NEO4J) if edges else get_entity_node_return_query(GraphProvider.NEO4J)
        query = (f"UNWIND $origins AS origin_uuid MATCH ({root}:Entity {{uuid:origin_uuid}}) "
                 f"USING INDEX {root}:Entity(uuid) CALL ({root}) {{ "
                 f"MATCH ({root})-[e:RELATES_TO]->({target}:Entity) WHERE " + " AND ".join(conditions)
                 + f" RETURN e,{target} LIMIT 16 }} RETURN " + projection + " LIMIT $limit")
        for _ in range(min(max_depth, 2)):
            if not frontier or len(found) >= min(limit, 512):
                break
            records, _, _ = await executor.execute_query(query, origins=frontier, limit=min(limit, 512) - len(found),
                                                         routing_="r", **params)
            following = []
            for record in records:
                value = entity_edge_from_record(record) if edges else entity_node_from_record(record)
                found[value.uuid] = value
                endpoint = value.target_node_uuid if edges else value.uuid
                if endpoint not in visited:
                    visited.add(endpoint)
                    following.append(endpoint)
            frontier = following[:64]
        return list(found.values())

    async def node_bfs_search(self, executor, origin_uuids, search_filter, max_depth, group_ids=None, limit=10):
        """无关系边的实体仍由 Graphiti 的向量或关键词路径召回。"""
        return await self._expand(executor, origin_uuids, max_depth, search_filter, group_ids, limit, edges=False)

    async def edge_bfs_search(self, executor, origin_uuids, max_depth, search_filter, group_ids=None, limit=10):
        """保留实际边及来源 episode，不把图路径推断当作新增事实。"""
        return await self._expand(executor, origin_uuids, max_depth, search_filter, group_ids, limit, edges=True)
