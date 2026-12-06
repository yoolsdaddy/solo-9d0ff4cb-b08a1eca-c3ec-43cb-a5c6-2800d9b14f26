"""HTTP 层端到端测试（FastAPI TestClient）。"""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.schemas import InventoryIn, StateReportIn
from app.store import InventoryStore

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE = json.loads((REPO_ROOT / "examples" / "sample_inventory.json").read_text("utf-8"))
REPORT = json.loads((REPO_ROOT / "examples" / "state_report_v2.json").read_text("utf-8"))

C3 = "C-P02-05"
C2 = "C-P01-13"


@pytest.fixture()
def client():
    main.store = InventoryStore()
    with TestClient(main.app) as c:
        yield c


def test_health_empty(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert r.json()["latest_version"] is None


def test_full_flow_submit_analyze_report_reanalyze(client):
    r = client.post("/api/inventories", json=SAMPLE)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["version"] == 1
    assert body["coverage"]["complete"] is True
    assert body["counts"]["candidates"] == 4

    r = client.post("/api/analyze", json={})
    assert r.status_code == 200, r.text
    analysis_v1 = r.json()
    assert analysis_v1["inventory_version"] == 1
    assert analysis_v1["recommended_candidate_ids"] == [C3]
    hash_v1 = analysis_v1["snapshot_hash"]

    # GET 形式 + 版本钉住，结果与 POST 一致
    r = client.get("/api/recommendations", params={"version": 1})
    assert r.status_code == 200
    assert r.json()["snapshot_hash"] == hash_v1
    assert r.json()["recommended_candidate_ids"] == [C3]

    # 补报
    r = client.post("/api/state-reports", json=REPORT)
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["version"] == 2
    assert rep["applied_change_count"] == 5

    # 旧版本仍可查、结论不变（同一版盘点）
    r = client.post("/api/analyze", json={"version": 1})
    assert r.status_code == 200
    old = r.json()
    assert old["snapshot_hash"] == hash_v1
    assert old["recommended_candidate_ids"] == [C3]

    # 版本 1 的原始状态仍保留 unknown
    r = client.get("/api/versions/1")
    states = {(s["link_id"], s["vlan_id"]): s["state"] for s in r.json()["inventory"]["states"]}
    assert states[("L7", 10)] == "unknown"

    # 新版本按新状态复核：C2、C3 推荐
    r = client.post("/api/analyze", json={})
    assert r.status_code == 200
    analysis_v2 = r.json()
    assert analysis_v2["inventory_version"] == 2
    assert analysis_v2["recommended_candidate_ids"] == [C2, C3]
    assert analysis_v2["snapshot_hash"] != hash_v1

    # 版本列表
    r = client.get("/api/versions")
    assert [v["version"] for v in r.json()["versions"]] == [1, 2]


def test_chinese_state_aliases_accepted(client):
    payload = json.loads(json.dumps(SAMPLE))
    payload["states"] = [
        {"link_id": "L7", "vlan_id": 10, "state": "未知"},
    ]
    # 其余矩阵条目去掉，缺省按 unknown 也合法；这里只验证中文归一化与引用校验
    r = client.post("/api/inventories", json=payload)
    assert r.status_code == 201, r.text
    r = client.get("/api/versions/1")
    states = {(s["link_id"], s["vlan_id"]): s["state"] for s in r.json()["inventory"]["states"]}
    assert states[("L7", 10)] == "unknown"


def test_duplicate_state_rejected(client):
    payload = json.loads(json.dumps(SAMPLE))
    payload["states"].append({"link_id": "L1", "vlan_id": 10, "state": "blocking"})
    r = client.post("/api/inventories", json=payload)
    assert r.status_code == 422


def test_analyze_missing_version_404(client):
    r = client.post("/api/analyze", json={"version": 99})
    assert r.status_code == 404


def test_report_without_inventory_conflict(client):
    r = client.post("/api/state-reports", json=REPORT)
    assert r.status_code == 409


def test_stale_base_version_conflict(client):
    client.post("/api/inventories", json=SAMPLE)
    client.post("/api/state-reports", json=REPORT)
    r = client.post(
        "/api/state-reports",
        json={"base_version": 1, "updates": [{"link_id": "L7", "vlan_id": 30, "state": "blocking"}]},
    )
    assert r.status_code == 409
    assert client.get("/api/versions").json()["versions"] and len(
        client.get("/api/versions").json()["versions"]
    ) == 2


def test_candidate_filter(client):
    client.post("/api/inventories", json=SAMPLE)
    r = client.post("/api/analyze", json={"candidate_ids": [C3]})
    assert r.status_code == 200
    data = r.json()
    assert len(data["recommendations"]) == 1
    assert data["recommendations"][0]["candidate_id"] == C3


def test_store_concurrent_reports_keep_versions_consistent():
    store = InventoryStore()
    store.create_baseline(InventoryIn.model_validate(SAMPLE))

    import threading

    errors = []

    def worker(i: int):
        try:
            report = {
                "updates": [
                    {"link_id": f"L{(i % 7) + 1}", "vlan_id": 10 + (i % 3) * 10,
                     "state": ["forwarding", "blocking", "unknown"][i % 3]}
                ]
            }
            store.apply_state_report(StateReportIn.model_validate(report))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    metas = store.list_meta()
    assert [m["version"] for m in metas] == list(range(1, 14))
    # 每个快照都能取到且 hash 为 64 位十六进制
    for m in metas:
        snap = store.get(m["version"])
        assert len(snap.snapshot_hash) == 64


def _large_inventory(n: int = 300) -> dict:
    nodes = [{"id": "CORE1"}, {"id": "AGG1"}, {"id": "AGG2"}]
    nodes += [{"id": f"ACC{i}"} for i in range(n)]
    links = [
        {"id": "L-AGG1-AGG2", "a": "AGG1", "b": "AGG2"},
        {"id": "L-AGG2-CORE", "a": "AGG2", "b": "CORE1"},
    ]
    links += [{"id": f"L-ACC{i}", "a": f"ACC{i}", "b": "AGG1"} for i in range(n)]
    return {
        "inventory_id": "BIG-API",
        "nodes": nodes,
        "links": links,
        "candidates": [
            {"id": "C-AGG2-CORE", "link_id": "L-AGG2-CORE"},
            {"id": "C-ACC0", "link_id": "L-ACC0"},
        ],
        "vlans": [{
            "id": 10,
            "access_nodes": [f"ACC{i}" for i in range(n)],
            "gateway_nodes": ["CORE1"],
        }],
        "states": [{"link_id": l["id"], "vlan_id": 10, "state": "forwarding"}
                   for l in links],
    }


def test_large_disconnect_analyze_returns_resolvable_components(client):
    n = 300
    r = client.post("/api/inventories", json=_large_inventory(n))
    assert r.status_code == 201, r.text
    r = client.post("/api/analyze", json={})
    assert r.status_code == 200, r.text
    analysis = r.json()
    rec = next(x for x in analysis["recommendations"]
               if x["candidate_id"] == "C-AGG2-CORE")
    assert rec["recommended"] is False
    risk = rec["disconnect_risks"][0]
    assert len(risk["unreachable_access"]) == n
    # 每台失联交换机 -> 分量 id -> 该分量完整节点与链路
    by_id = {c["component_id"]: c for c in risk["components"]}
    assert risk["affected_component_ids"] == ["ACC0"]
    for u in risk["unreachable_access"]:
        comp = by_id[u["component_id"]]
        assert len(comp["nodes"]) == n + 2
        assert len(comp["links"]) == n + 1
    # 组织随实际节点/链路/失联记录线性增长（旧实现此处约 4 MB+）
    body = json.dumps(analysis, ensure_ascii=False)
    assert len(body.encode("utf-8")) < 1_000_000


def test_recommendations_get_honours_version_and_candidates(client):
    client.post("/api/inventories", json=SAMPLE)
    client.post("/api/state-reports", json=REPORT)
    # v1 与 v2 分别按所选版本复核
    r = client.get("/api/recommendations", params={"version": 1})
    assert r.json()["recommended_candidate_ids"] == [C3]
    r = client.get("/api/recommendations", params={"version": 2})
    assert r.json()["recommended_candidate_ids"] == [C2, C3]
    # 候选过滤与不存在候选的报错
    r = client.get("/api/recommendations",
                   params={"version": 2, "candidate_ids": f"{C2},{C3}"})
    assert [x["candidate_id"] for x in r.json()["recommendations"]] == [C2, C3]
    r = client.get("/api/recommendations", params={"candidate_ids": "NOPE"})
    assert r.status_code == 422
