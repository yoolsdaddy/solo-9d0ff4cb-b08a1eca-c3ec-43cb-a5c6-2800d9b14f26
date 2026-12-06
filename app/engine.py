"""候选跳线拔除推演引擎。

判定规则（与需求逐条对应）：

对每根候选跳线（删除其对应链路），在每个 VLAN 上分别做两种极端推演：

1. unknown_all_forward：所有状态为 unknown 的链路都按“转发”处理，
   已知 blocking 的链路仍阻塞。若此时图中仍存在环，则该候选不能推荐，
   并给出可能的环（具体环路径与环上链路）。
2. unknown_all_block：所有 unknown 链路都按“阻塞”处理，图中只剩
   已知 forwarding 的链路。若任一接入交换机无法到达本 VLAN 的任一
   网关，则该候选不能推荐，并给出失联的接入交换机与连通分量位置。

只有“所有 VLAN 的两个条件都成立”时，该候选才被推荐拔除。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from . import topology as topo
from .schemas import (
    STATE_BLOCKING,
    STATE_FORWARDING,
    STATE_UNKNOWN,
    InventoryIn,
    VlanIn,
)

RULE_TEXT = (
    "拔掉候选跳线后逐 VLAN 推演：① 未知链路全部按转发时拓扑无环；"
    "② 未知链路全部按阻塞时，各接入交换机仍能到达本 VLAN 网关。"
    "两个条件在全部 VLAN 上同时成立才推荐拔除。"
)


def _state_map(inv: InventoryIn) -> dict[tuple[str, int], str]:
    return {(e.link_id, e.vlan_id): e.state for e in inv.states}


def _state_of(state_map: dict[tuple[str, int], str], link_id: str, vlan_id: int) -> str:
    # 未显式录入的 (链路, VLAN) 组合按未知处理
    return state_map.get((link_id, vlan_id), STATE_UNKNOWN)


def _edges_for_vlan(
    inv: InventoryIn,
    vlan_id: int,
    *,
    unknown_as_forward: bool,
    removed_link_id: Optional[str] = None,
) -> list[topo.Edge]:
    """构造某 VLAN 在一种假设下的活动边。

    unknown_as_forward=True  -> 已知转发 + 未知（未知按转发）
    unknown_as_forward=False -> 仅已知转发（未知按阻塞）
    已知阻塞在两种推演中都不参与转发；被拔除候选的链路一律删除。
    """
    state_map = _state_map(inv)
    edges: list[topo.Edge] = []
    for link in inv.links:
        if removed_link_id is not None and link.id == removed_link_id:
            continue
        state = _state_of(state_map, link.id, vlan_id)
        if state == STATE_FORWARDING:
            edges.append(topo.Edge(link.id, link.a, link.b))
        elif state == STATE_UNKNOWN and unknown_as_forward:
            edges.append(topo.Edge(link.id, link.a, link.b))
    return edges


def _name_map(inv: InventoryIn) -> dict[str, str]:
    return {n.id: (n.name or n.id) for n in inv.nodes}


def _link_name_map(inv: InventoryIn) -> dict[str, str]:
    return {l.id: (l.name or l.id) for l in inv.links}


def _describe_cycle(
    inv: InventoryIn, vlan: VlanIn, cycle: dict[str, object]
) -> str:
    names = _name_map(inv)
    link_names = _link_name_map(inv)
    node_path = " → ".join(str(names.get(str(n), str(n))) for n in cycle["nodes"])
    links = "、".join(
        f"{lid}({link_names.get(str(lid), str(lid))})" for lid in cycle["links"]
    )
    return (
        f"VLAN {vlan.id}"
        + (f" {vlan.name}" if vlan.name else "")
        + f" 在“未知全转发”推演下存在环：{node_path} 闭合；环上链路 {links}。"
    )


def _evaluate_vlan(
    inv: InventoryIn,
    vlan: VlanIn,
    removed_link_id: Optional[str],
    name_map: dict[str, str],
) -> dict:
    state_map = _state_map(inv)

    # ---- 推演一：未知全部转发，检查是否无环 ----
    f_edges = _edges_for_vlan(
        inv, vlan.id, unknown_as_forward=True, removed_link_id=removed_link_id
    )
    f_cycles = topo.find_cycles([n.id for n in inv.nodes], f_edges)
    f_cyclic_links = topo.cyclic_link_ids([n.id for n in inv.nodes], f_edges)
    f_acyclic = not topo.has_cycle(f_edges)

    forward_scenario = {
        "assumption": "所有 unknown 链路按 forwarding；已知 blocking 保持阻塞",
        "active_links": [e.link_id for e in f_edges],
        "acyclic": f_acyclic,
        "cycles": f_cycles,
        "cyclic_link_ids": f_cyclic_links,
        "cycle_descriptions": [_describe_cycle(inv, vlan, c) for c in f_cycles],
    }

    # ---- 推演二：未知全部阻塞，检查接入到网关的可达性 ----
    b_edges = _edges_for_vlan(
        inv, vlan.id, unknown_as_forward=False, removed_link_id=removed_link_id
    )
    components = topo.connected_components([n.id for n in inv.nodes], b_edges)
    unreachable: list[dict] = []
    for acc_id in vlan.access_nodes:
        if not topo.can_reach_any(acc_id, vlan.gateway_nodes, b_edges):
            comp = next(
                (c for c in components if acc_id in c["nodes"]),
                {"nodes": [acc_id], "links": []},
            )
            unreachable.append(
                {
                    "node_id": acc_id,
                    "node_name": name_map.get(acc_id, acc_id),
                    "component_nodes": comp["nodes"],
                    "component_links": comp["links"],
                }
            )
    block_reachable = not unreachable

    unknown_links = sorted(
        link.id
        for link in inv.links
        if _state_of(state_map, link.id, vlan.id) == STATE_UNKNOWN
        and link.id != removed_link_id
    )

    block_scenario = {
        "assumption": "所有 unknown 链路按 blocking；仅已知 forwarding 链路可用",
        "active_links": [e.link_id for e in b_edges],
        "components": components,
        "unreachable_access": unreachable,
        "reachable": block_reachable,
    }

    return {
        "vlan_id": vlan.id,
        "vlan_name": vlan.name,
        "access_nodes": vlan.access_nodes,
        "gateway_nodes": vlan.gateway_nodes,
        "unknown_links": unknown_links,
        "worst_forward_acyclic": f_acyclic,
        "worst_block_reachable": block_reachable,
        "forward_scenario": forward_scenario,
        "block_scenario": block_scenario,
    }


def _baseline(inv: InventoryIn) -> list[dict]:
    """不拔任何候选时的现状压力视图，帮助定位“疑似成环”的来源。"""
    result = []
    name_map = _name_map(inv)
    for vlan in inv.vlans:
        f_edges = _edges_for_vlan(inv, vlan.id, unknown_as_forward=True)
        cycles = topo.find_cycles([n.id for n in inv.nodes], f_edges)
        b_edges = _edges_for_vlan(inv, vlan.id, unknown_as_forward=False)
        unreachable = [
            {
                "node_id": acc,
                "node_name": name_map.get(acc, acc),
            }
            for acc in vlan.access_nodes
            if not topo.can_reach_any(acc, vlan.gateway_nodes, b_edges)
        ]
        result.append(
            {
                "vlan_id": vlan.id,
                "vlan_name": vlan.name,
                "worst_forward_has_loop": bool(cycles),
                "worst_forward_cycles": cycles,
                "worst_forward_cyclic_links": topo.cyclic_link_ids(
                    [n.id for n in inv.nodes], f_edges
                ),
                "known_forward_unreachable_access": unreachable,
            }
        )
    return result


def analyze_inventory(
    inv: InventoryIn,
    *,
    version: int,
    snapshot_hash: str,
    candidate_ids: Optional[list[str]] = None,
) -> dict:
    """对一个不可变盘点版本执行全部候选推演，返回整批建议（同一版本）。"""
    name_map = _name_map(inv)
    link_name_map = _link_name_map(inv)

    candidates = inv.candidates
    if candidate_ids is not None:
        wanted = list(dict.fromkeys(candidate_ids))
        by_id = {c.id: c for c in inv.candidates}
        missing = [cid for cid in wanted if cid not in by_id]
        if missing:
            raise ValueError(f"候选不存在：{', '.join(missing)}")
        candidates = [by_id[cid] for cid in wanted]

    recommendations: list[dict] = []
    recommended_ids: list[str] = []
    vlan_by_id = {v.id: v for v in inv.vlans}

    for cand in candidates:
        per_vlan = [
            _evaluate_vlan(inv, vlan, cand.link_id, name_map) for vlan in inv.vlans
        ]

        failed_checks: list[str] = []
        loop_risks: list[dict] = []
        disconnect_risks: list[dict] = []

        for check in per_vlan:
            vid = check["vlan_id"]
            vlabel = f"VLAN {vid}" + (
                f"（{check['vlan_name']}）" if check["vlan_name"] else ""
            )
            if not check["worst_forward_acyclic"]:
                failed_checks.append(
                    f"{vlabel}: 未知全转发后仍存在环"
                )
                fs = check["forward_scenario"]
                loop_risks.append(
                    {
                        "vlan_id": vid,
                        "vlan_name": check["vlan_name"],
                        "location_type": "possible_loop",
                        "cyclic_link_ids": fs["cyclic_link_ids"],
                        "cyclic_link_names": [
                            {"link_id": lid, "link_name": link_name_map.get(lid, lid)}
                            for lid in fs["cyclic_link_ids"]
                        ],
                        "cycles": fs["cycles"],
                        "descriptions": fs["cycle_descriptions"],
                    }
                )
            if not check["worst_block_reachable"]:
                failed_checks.append(
                    f"{vlabel}: 未知全阻塞后存在接入交换机无法到达网关"
                )
                bs = check["block_scenario"]
                unreachable = bs["unreachable_access"]
                vlan_obj = vlan_by_id[vid]
                disconnect_risks.append(
                    {
                        "vlan_id": vid,
                        "vlan_name": check["vlan_name"],
                        "location_type": "possible_loss",
                        "unreachable_access": unreachable,
                        "gateway_nodes": [
                            {
                                "node_id": gid,
                                "node_name": name_map.get(gid, gid),
                            }
                            for gid in vlan_obj.gateway_nodes
                        ],
                        "components": bs["components"],
                        "description": (
                            f"{vlabel} 在“未知全阻塞”推演下，"
                            + "、".join(u["node_name"] for u in unreachable)
                            + " 无法到达网关；请检查上述连通分量之间缺失/被阻塞的链路。"
                        ),
                    }
                )

        recommended = not failed_checks
        if recommended:
            recommended_ids.append(cand.id)

        recommendations.append(
            {
                "candidate_id": cand.id,
                "link_id": cand.link_id,
                "label": cand.label,
                "location": cand.location,
                "port_a": cand.port_a,
                "port_b": cand.port_b,
                "link_name": link_name_map.get(cand.link_id, cand.link_id),
                "recommended": recommended,
                "failed_checks": failed_checks,
                "loop_risks": loop_risks,
                "disconnect_risks": disconnect_risks,
                "per_vlan": per_vlan,
            }
        )

    expected_matrix = len(inv.links) * len(inv.vlans)
    provided = {(e.link_id, e.vlan_id) for e in inv.states}
    missing_matrix = sorted(
        (l.id, v.id) for l in inv.links for v in inv.vlans if (l.id, v.id) not in provided
    )
    warnings: list[str] = []
    if missing_matrix:
        preview = ", ".join(f"{lid}@VLAN{vid}" for lid, vid in missing_matrix[:10])
        more = f" 等 {len(missing_matrix)} 项" if len(missing_matrix) > 10 else ""
        warnings.append(
            f"状态矩阵未全覆盖：{len(missing_matrix)}/{expected_matrix} 个"
            f"链路×VLAN 组合未录入，已按 unknown 处理（{preview}{more}）。"
        )
    if not inv.candidates:
        warnings.append("盘点中没有可拔位置（candidates），没有可推演的候选跳线。")

    return {
        "inventory_version": version,
        "snapshot_hash": snapshot_hash,
        "inventory_id": inv.inventory_id,
        "title": inv.title,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "rule": RULE_TEXT,
        "state_legend": {
            STATE_FORWARDING: "转发：该 VLAN 内参与二层转发",
            STATE_BLOCKING: "阻塞：该 VLAN 内被 STP/策略阻塞，不转发",
            STATE_UNKNOWN: "未知：补报前分别按全转发/全阻塞做两端推演",
        },
        "node_names": name_map,
        "link_names": link_name_map,
        "candidate_count": len(candidates),
        "recommended_candidate_ids": recommended_ids,
        "recommendations": recommendations,
        "baseline": _baseline(inv),
        "warnings": warnings,
    }
