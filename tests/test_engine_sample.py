"""用 examples/sample_inventory.json 验证完整推演规则与补报后重判。"""

import json
from pathlib import Path

import pytest

from app.engine import analyze_inventory
from app.schemas import InventoryIn, StateReportIn
from app.store import InventoryStore

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE = REPO_ROOT / "examples" / "sample_inventory.json"
REPORT = REPO_ROOT / "examples" / "state_report_v2.json"

C1 = "C-P01-12"   # 拔 L1（ACC1 主用上行）
C2 = "C-P01-13"   # 拔 L2（ACC1 备用上行，已知阻塞）
C3 = "C-P02-05"   # 拔 L7（AGG1-AGG2 互联，未知 -> 样例中唯一推荐）
C4 = "C-CORE-U20-01"  # 拔 L5（AGG1 上联）


@pytest.fixture(scope="module")
def sample_inv() -> InventoryIn:
    return InventoryIn.model_validate(json.loads(SAMPLE.read_text(encoding="utf-8")))


def _verdict(result: dict, cid: str) -> dict:
    return next(r for r in result["recommendations"] if r["candidate_id"] == cid)


def test_sample_v1_only_c3_recommended(sample_inv):
    result = analyze_inventory(sample_inv, version=1, snapshot_hash="h-v1")
    assert result["recommended_candidate_ids"] == [C3]

    c3 = _verdict(result, C3)
    assert c3["recommended"] is True
    assert c3["failed_checks"] == []
    assert c3["loop_risks"] == []
    assert c3["disconnect_risks"] == []
    # 三个 VLAN 在两种极端下都通过
    assert all(v["worst_forward_acyclic"] for v in c3["per_vlan"])
    assert all(v["worst_block_reachable"] for v in c3["per_vlan"])


def test_c1_has_loop_and_disconnect_risks(sample_inv):
    result = analyze_inventory(sample_inv, version=1, snapshot_hash="h-v1")
    c1 = _verdict(result, C1)
    assert c1["recommended"] is False

    # 未知全转发时 VLAN10/VLAN20 的核心三角 L5-L6-L7 成环
    loop_vlans = {r["vlan_id"]: r for r in c1["loop_risks"]}
    assert set(loop_vlans) == {10, 20}
    assert set(loop_vlans[10]["cyclic_link_ids"]) == {"L5", "L6", "L7"}

    # 未知全阻塞时 ACC1 失去唯一已知转发上行 L1（被拔）且 L2 已知阻塞
    loss_vlans = {r["vlan_id"]: r for r in c1["disconnect_risks"]}
    assert 10 in loss_vlans
    unreachable = {u["node_id"] for u in loss_vlans[10]["unreachable_access"]}
    assert unreachable == {"ACC1"}


def test_c2_v1_fails_on_possible_triangle_loop(sample_inv):
    result = analyze_inventory(sample_inv, version=1, snapshot_hash="h-v1")
    c2 = _verdict(result, C2)
    assert c2["recommended"] is False
    loop_vlans = {r["vlan_id"]: r for r in c2["loop_risks"]}
    assert {10, 20} <= set(loop_vlans)
    assert set(loop_vlans[10]["cyclic_link_ids"]) == {"L5", "L6", "L7"}
    # 连通性在 v1 仍满足（ACC1 经 L1 上行）
    assert c2["disconnect_risks"] == []


def test_c4_fails_with_access_isolation(sample_inv):
    result = analyze_inventory(sample_inv, version=1, snapshot_hash="h-v1")
    c4 = _verdict(result, C4)
    assert c4["recommended"] is False
    loss = {r["vlan_id"]: r for r in c4["disconnect_risks"]}
    # VLAN10: ACC1/ACC2 被隔离在 AGG1 侧；VLAN30: ACC2 被隔离
    assert {u["node_id"] for u in loss[10]["unreachable_access"]} == {"ACC1", "ACC2"}
    assert {u["node_id"] for u in loss[30]["unreachable_access"]} == {"ACC2"}
    # 拔 L5 本身在两种极端下都不产生环
    assert c4["loop_risks"] == []


def test_state_report_creates_v2_and_changes_recommendation(sample_inv):
    store = InventoryStore()
    snap1 = store.create_baseline(sample_inv)
    assert snap1.version == 1

    report = StateReportIn.model_validate(
        json.loads(REPORT.read_text(encoding="utf-8"))
    )
    snap2 = store.apply_state_report(report)
    assert snap2.version == 2
    assert snap2.parent_version == 1
    assert len(snap2.changes) == 5
    assert snap2.snapshot_hash != snap1.snapshot_hash

    v1 = analyze_inventory(snap1.inventory, version=1, snapshot_hash=snap1.snapshot_hash)
    v2 = analyze_inventory(snap2.inventory, version=2, snapshot_hash=snap2.snapshot_hash)

    # 旧版本快照结论不变（同一版盘点）
    assert v1["recommended_candidate_ids"] == [C3]
    # 补报后未知全部落定：C2（已知阻塞的备用上行）也变为安全可拔
    assert v2["recommended_candidate_ids"] == [C2, C3]

    c2_v2 = _verdict(v2, C2)
    assert c2_v2["recommended"] is True
    c1_v2 = _verdict(v2, C1)
    assert c1_v2["recommended"] is False
    assert any("ACC1" in u["node_id"] for r in c1_v2["disconnect_risks"]
               for u in r["unreachable_access"])


def test_stale_base_version_rejected(sample_inv):
    store = InventoryStore()
    store.create_baseline(sample_inv)
    store.apply_state_report(
        StateReportIn(updates=[{"link_id": "L7", "vlan_id": 10, "state": "blocking"}])
    )
    stale = StateReportIn(
        base_version=1,
        updates=[{"link_id": "L7", "vlan_id": 20, "state": "blocking"}],
    )
    from app.store import StoreError

    with pytest.raises(StoreError) as exc:
        store.apply_state_report(stale)
    assert exc.value.status_code == 409
    # 失败的补报没有产生新版本
    assert len(store.list_meta()) == 2
