"""拓扑算法单元测试。"""

from app.topology import (
    connected_components,
    gateway_components,
    Edge,
    can_reach_any,
    cyclic_link_ids,
    find_cycles,
    has_cycle,
)


def test_triangle_detects_cycle_and_cyclic_links():
    edges = [
        Edge("L5", "AGG1", "CORE1"),
        Edge("L6", "CORE1", "AGG2"),
        Edge("L7", "AGG2", "AGG1"),
    ]
    nodes = ["AGG1", "AGG2", "CORE1"]
    assert has_cycle(edges)
    cycles = find_cycles(nodes, edges)
    assert len(cycles) == 1
    assert set(cycles[0]["links"]) == {"L5", "L6", "L7"}
    assert set(cyclic_link_ids(nodes, edges)) == {"L5", "L6", "L7"}


def test_tree_is_acyclic_and_all_edges_are_bridges():
    edges = [
        Edge("L1", "ACC1", "AGG1"),
        Edge("L3", "ACC2", "AGG1"),
        Edge("L5", "AGG1", "CORE1"),
        Edge("L6", "AGG2", "CORE1"),
    ]
    nodes = ["ACC1", "ACC2", "AGG1", "AGG2", "CORE1"]
    assert not has_cycle(edges)
    assert find_cycles(nodes, edges) == []
    assert cyclic_link_ids(nodes, edges) == []


def test_parallel_links_form_two_node_cycle():
    edges = [Edge("L1", "A", "B"), Edge("L2", "A", "B")]
    assert has_cycle(edges)
    cycles = find_cycles(["A", "B"], edges)
    assert {frozenset(c["links"]) for c in cycles} == {frozenset({"L1", "L2"})}
    assert set(cyclic_link_ids(["A", "B"], edges)) == {"L1", "L2"}


def test_bridge_branch_not_marked_cyclic():
    # 环 A-B-C-A 上挂一条桥 B-D
    edges = [
        Edge("c1", "A", "B"),
        Edge("c2", "B", "C"),
        Edge("c3", "C", "A"),
        Edge("b1", "B", "D"),
    ]
    cyclic = cyclic_link_ids(["A", "B", "C", "D"], edges)
    assert set(cyclic) == {"c1", "c2", "c3"}
    assert "b1" not in cyclic


def test_reachability():
    edges = [Edge("L1", "ACC1", "AGG1"), Edge("L5", "AGG1", "CORE1")]
    assert can_reach_any("ACC1", ["CORE1"], edges)
    assert not can_reach_any("ACC1", ["AGG2"], edges)


def test_components_have_unique_ids_and_partition_nodes():
    edges = [
        Edge("L1", "A", "B"),
        Edge("L2", "B", "C"),
        Edge("L3", "D", "E"),
    ]
    comps = connected_components(["A", "B", "C", "D", "E", "F"], edges)
    ids = [c["component_id"] for c in comps]
    assert ids == ["A", "D", "F"]
    assert [c["nodes"] for c in comps] == [["A", "B", "C"], ["D", "E"], ["F"]]
    # 分量 id 唯一，失联明细可只引用 id 而不必逐台展开
    assert len(set(ids)) == len(ids)


def test_gateway_components_matches_reachability():
    edges = [Edge("L1", "ACC1", "AGG1"), Edge("L5", "AGG1", "CORE1")]
    comps = connected_components(["ACC1", "AGG1", "CORE1"], edges)
    node_comp = {n: c["component_id"] for c in comps for n in c["nodes"]}
    reachable = gateway_components(comps, ["CORE1"])
    for acc in ["ACC1", "AGG1", "CORE1"]:
        assert (node_comp[acc] in reachable) == can_reach_any(acc, ["CORE1"], edges)
