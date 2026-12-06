"""无向二层拓扑上的纯图算法。

所有函数都不依赖第三方图库，便于离线环境与容器镜像保持精简。
边用 (link_id, u, v) 表示，link_id 唯一，因此同一对交换机之间的
多条并行跳线也能被正确区分（两条并行边构成一个双节点环）。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Iterable

sys.setrecursionlimit(10000)


@dataclass(frozen=True)
class Edge:
    link_id: str
    u: str
    v: str

    def other(self, node: str) -> str:
        return self.v if self.u == node else self.u


def adjacency(edges: Iterable[Edge]) -> dict[str, list[tuple[str, str]]]:
    """返回 node -> [(邻接点, link_id), ...]。"""
    adj: dict[str, list[tuple[str, str]]] = {}
    for e in edges:
        adj.setdefault(e.u, []).append((e.v, e.link_id))
        adj.setdefault(e.v, []).append((e.u, e.link_id))
    return adj


def connected_components(
    nodes: Iterable[str], edges: Iterable[Edge]
) -> list[dict[str, object]]:
    """求连通分量，返回 [{component_id, nodes:[...], links:[...]}]，按最小节点 id 排序。

    ``component_id`` 取分量的最小节点 id（分量互不相交，因此全局唯一），
    失联明细只需引用它，无需为每台失联交换机重复展开整份节点/链路清单。
    """
    adj = adjacency(edges)
    seen: set[str] = set()
    components: list[dict[str, object]] = []
    for start in sorted(set(nodes)):
        if start in seen:
            continue
        stack = [start]
        seen.add(start)
        comp_nodes: list[str] = []
        comp_links: set[str] = set()
        while stack:
            cur = stack.pop()
            comp_nodes.append(cur)
            for nxt, link_id in adj.get(cur, []):
                comp_links.add(link_id)
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        sorted_nodes = sorted(comp_nodes)
        components.append(
            {
                "component_id": sorted_nodes[0],
                "nodes": sorted_nodes,
                "links": sorted(comp_links),
            }
        )
    components.sort(key=lambda c: c["nodes"][0])  # type: ignore[index]
    return components


def reachable_from(start: str, edges: Iterable[Edge]) -> set[str]:
    """从 start 出发沿边可达的全部节点。"""
    adj = adjacency(edges)
    seen = {start}
    stack = [start]
    while stack:
        cur = stack.pop()
        for nxt, _ in adj.get(cur, []):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen


def gateway_components(
    components: Iterable[dict[str, object]], gateway_ids: Iterable[str]
) -> set[str]:
    """返回“能到达任一网关”的分量 id 集合。

    一个分量只要包含任一网关节点，分量内的所有节点都能沿分量内的链路
    到达该网关。因此这里用“按分量整体判定”替代逐台接入交换机做 BFS：
    接入交换机的可达性只需查其所在分量 id 是否在该集合中，无需重扫链路。
    """
    gateways = set(gateway_ids)
    return {
        str(comp["component_id"])
        for comp in components
        if gateways.intersection(comp["nodes"])
    }


def can_reach_any(start: str, targets: Iterable[str], edges: Iterable[Edge]) -> bool:
    targets_set = set(targets)
    return bool(reachable_from(start, edges) & targets_set)


def has_cycle(edges: Iterable[Edge]) -> bool:
    """并查集判定无向边集是否含环（并行边也能正确识别）。"""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for e in edges:
        parent.setdefault(e.u, e.u)
        parent.setdefault(e.v, e.v)
        ru, rv = find(e.u), find(e.v)
        if ru == rv:
            return True
        parent[ru] = rv
    return False


def find_bridge_link_ids(nodes: Iterable[str], edges: Iterable[Edge]) -> set[str]:
    """Tarjan 求无向图中的桥边（按 link_id 区分并行边）。

    桥 = 删除后会让某个连通分量分裂的边；反之，非桥边都位于某个环上，
    可作为“可能的环位置”的边集合。
    """
    adj = adjacency(edges)
    tin: dict[str, int] = {}
    low: dict[str, int] = {}
    bridges: set[str] = set()
    timer = 0

    def dfs(v: str, parent_edge: str | None) -> None:
        nonlocal timer
        tin[v] = low[v] = timer
        timer += 1
        for to, link_id in adj.get(v, []):
            if link_id == parent_edge:
                continue
            if to in tin:
                low[v] = min(low[v], tin[to])
            else:
                dfs(to, link_id)
                low[v] = min(low[v], low[to])
                if low[to] > tin[v]:
                    bridges.add(link_id)

    for node in sorted(set(nodes)):
        if node not in tin:
            dfs(node, None)
    return bridges


def _tree_path(
    tree_adj: dict[str, list[tuple[str, str]]], u: str, v: str
) -> tuple[list[str], list[str]] | None:
    """在一棵生成树（树邻接表）上求 u->v 的唯一路径。"""
    if u == v:
        return [u], []
    prev_node: dict[str, str] = {u: u}
    prev_link: dict[str, str] = {}
    stack = [u]
    while stack:
        cur = stack.pop()
        if cur == v:
            break
        for nxt, link_id in tree_adj.get(cur, []):
            if nxt not in prev_node:
                prev_node[nxt] = cur
                prev_link[nxt] = link_id
                stack.append(nxt)
    if v not in prev_node:
        return None
    nodes_path = [v]
    links_path: list[str] = []
    cur = v
    while cur != u:
        links_path.append(prev_link[cur])
        cur = prev_node[cur]
        nodes_path.append(cur)
    nodes_path.reverse()
    links_path.reverse()
    return nodes_path, links_path


def find_cycles(
    nodes: Iterable[str],
    edges: Iterable[Edge],
    max_cycles: int = 6,
) -> list[dict[str, object]]:
    """提取具体的环。

    做法：用 DFS 顺序构造一棵生成树，每条非树边对应一个“基本环”
    （非树边 + 树路径）。结果按环包含的 link_id 集合去重，最多返回
    max_cycles 个，足以定位可能的成环位置；图很小时即全部基本环。

    返回 [{nodes: [...], links: [...]}]，nodes 为环上有序节点
    （首尾不重复），links 为环上有序链路。
    """
    edge_list = list(edges)
    node_set = set(nodes)
    for e in edge_list:
        node_set.add(e.u)
        node_set.add(e.v)

    edge_by_id = {e.link_id: e for e in edge_list}
    adj = adjacency(edge_list)

    # 构造 BFS 生成树：每个节点首次被发现时所用的边为树边，其余为非树边
    visited: set[str] = set()
    tree_adj: dict[str, list[tuple[str, str]]] = {n: [] for n in node_set}
    tree_link_ids: set[str] = set()

    for root in sorted(node_set):
        if root in visited:
            continue
        visited.add(root)
        queue = [root]
        head = 0
        while head < len(queue):
            cur = queue[head]
            head += 1
            for nxt, link_id in adj.get(cur, []):
                if nxt not in visited:
                    visited.add(nxt)
                    tree_link_ids.add(link_id)
                    tree_adj.setdefault(cur, []).append((nxt, link_id))
                    tree_adj.setdefault(nxt, []).append((cur, link_id))
                    queue.append(nxt)

    non_tree_edges = [e for e in edge_list if e.link_id not in tree_link_ids]

    cycles: list[dict[str, object]] = []
    seen_sets: set[frozenset[str]] = set()
    for e in sorted(non_tree_edges, key=lambda x: x.link_id):
        path = _tree_path(tree_adj, e.u, e.v)
        if path is None:
            continue
        path_nodes, path_links = path
        cycle_links = path_links + [e.link_id]
        key = frozenset(cycle_links)
        if key in seen_sets:
            continue
        seen_sets.add(key)
        # 环上节点顺序：树路径 u -> ... -> v，再由非树边 v 回到 u
        cycles.append(
            {
                "nodes": path_nodes,
                "links": cycle_links,
            }
        )
        if len(cycles) >= max_cycles:
            break
    return cycles


def cyclic_link_ids(nodes: Iterable[str], edges: Iterable[Edge]) -> list[str]:
    """返回所有位于某个环上的链路 id（即非桥边），按 id 排序。"""
    bridges = find_bridge_link_ids(nodes, edges)
    return sorted(e.link_id for e in edges if e.link_id not in bridges)
