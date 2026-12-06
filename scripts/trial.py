#!/usr/bin/env python3
"""端到端试跑脚本：对已启动的服务执行完整流程并自检。

用法：
    python3 scripts/trial.py [BASE_URL]

默认 BASE_URL=http://127.0.0.1:8000
仅使用 Python 标准库，可直接用系统 Python 运行。

流程对应交付要求：
  1. GET /docs、/health 确认服务与文档可用；
  2. POST /api/inventories 提交 examples/sample_inventory.json（样例盘点）；
  3. POST /api/analyze 得到 v1 同版整批建议（期望仅 C-P02-05 推荐）；
  4. 并发查询期间 POST /api/state-reports 补报（生成 v2），
     校验每批查询都绑定某一完整版本且结论与该版本一致（不出现半版混合）；
  5. 补报后新查询按 v2 复核（期望 C-P01-13、C-P02-05 推荐）；
  6. 钉住 version=1 的查询结论/hash 不变，证明历史批次依据同一版盘点。
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"

EXP_V1 = ["C-P02-05"]
EXP_V2 = ["C-P01-13", "C-P02-05"]

checks: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    checks.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def call(method: str, path: str, base: str, body=None, timeout: float = 15.0):
    url = base.rstrip("/") + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def load_json(name: str):
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


def print_batch(title: str, analysis: dict) -> None:
    print(f"\n=== {title}（inventory v{analysis['inventory_version']} "
          f"hash={analysis['snapshot_hash'][:12]}…）===")
    print(f"  推荐拔除顺序: {analysis['recommended_candidate_ids']}")
    for rec in analysis["recommendations"]:
        flag = "推荐" if rec["recommended"] else "不推荐"
        print(f"  - [{flag}] {rec['candidate_id']}（链路 {rec['link_id']} "
              f"{rec.get('link_name') or ''}）")
        print(f"      位置: {rec.get('location') or '-'}")
        for msg in rec["failed_checks"]:
            print(f"      判定: {msg}")
        for risk in rec["loop_risks"]:
            links = ",".join(risk["cyclic_link_ids"])
            print(f"      可能环 @VLAN{risk['vlan_id']}: 环上链路 {links}")
            for desc in risk["descriptions"][:2]:
                print(f"        · {desc}")
        for risk in rec["disconnect_risks"]:
            acc = "、".join(u["node_name"] for u in risk["unreachable_access"])
            comp = "、".join(risk.get("affected_component_ids", []))
            print(f"      可能失联 @VLAN{risk['vlan_id']}: {acc}"
                  f"（所在分量 {comp}）")


def build_large_disconnect_inventory(n: int = 400) -> dict:
    """构造“拔掉汇聚上联后 n 台接入交换机同时失联”的大盘点。

    拓扑：CORE1—AGG2—AGG1，n 台接入交换机全部挂在 AGG1 上；
    候选拔除 AGG2-CORE（汇聚上联）会让全部接入交换机落入同一个失联分量。
    """
    nodes = [{"id": "CORE1", "role": "core"},
             {"id": "AGG1", "role": "aggregation"},
             {"id": "AGG2", "role": "aggregation"}]
    nodes += [{"id": f"ACC{i}", "role": "access"} for i in range(n)]
    links = [
        {"id": "L-AGG1-AGG2", "a": "AGG1", "b": "AGG2"},
        {"id": "L-AGG2-CORE", "a": "AGG2", "b": "CORE1"},
    ]
    links += [{"id": f"L-ACC{i}", "a": f"ACC{i}", "b": "AGG1"} for i in range(n)]
    states = [{"link_id": lk["id"], "vlan_id": 10, "state": "forwarding"}
              for lk in links]
    return {
        "inventory_id": "INV-LARGE-DISCONNECT",
        "title": f"大批接入同时失联推演（{n} 台接入交换机）",
        "nodes": nodes,
        "links": links,
        "candidates": [
            {"id": "C-AGG2-CORE", "link_id": "L-AGG2-CORE",
             "label": "AGG2-CORE 汇聚上联"},
            {"id": "C-ACC0", "link_id": "L-ACC0", "label": "ACC0 单上行"},
        ],
        "vlans": [{
            "id": 10, "name": "OFFICE",
            "access_nodes": [f"ACC{i}" for i in range(n)],
            "gateway_nodes": ["CORE1"],
        }],
        "states": states,
    }


def check_large_disconnect(base: str, n: int = 400) -> None:
    """大批交换机同时失联：核对结论、内存友好的明细组织与响应体积。"""
    inv = build_large_disconnect_inventory(n)
    status, submitted = call("POST", "/api/inventories", base, inv, timeout=60)
    check(f"大批盘点（{n} 台接入）提交 201", status == 201, f"status={status}")
    if status != 201:
        return
    status, analysis = call("POST", "/api/analyze", base, {}, timeout=60)
    check("大批盘点推演 200", status == 200, f"status={status}")
    if status != 200:
        return
    rec = next(r for r in analysis["recommendations"]
               if r["candidate_id"] == "C-AGG2-CORE")
    check("拔汇聚上联不推荐", rec["recommended"] is False)
    risk = rec["disconnect_risks"][0]
    unreachable = risk["unreachable_access"]
    check(f"失联明细覆盖全部 {n} 台接入", len(unreachable) == n,
          f"{len(unreachable)} 台")
    check("全部失联交换机只归属一个分量",
          risk["affected_component_ids"] == ["ACC0"],
          str(risk["affected_component_ids"]))
    comp = risk["affected_components"][0]
    check("分量节点/链路完整（n+2 节点 / n+1 链路）",
          len(comp["nodes"]) == n + 2 and len(comp["links"]) == n + 1,
          f"{len(comp['nodes'])} 节点 / {len(comp['links'])} 链路")
    # 每台失联交换机都能按 component_id 从本次响应查到分量全部节点和链路
    by_id = {c["component_id"]: c for c in risk["components"]}
    resolvable = all(
        u["component_id"] in by_id
        and by_id[u["component_id"]]["nodes"] == comp["nodes"]
        and by_id[u["component_id"]]["links"] == comp["links"]
        for u in unreachable
    )
    check("每台失联交换机均可从响应查到所在分量全部节点和链路", resolvable)
    body_bytes = len(json.dumps(analysis, ensure_ascii=False).encode("utf-8"))
    # 线性组织：n=400 时实测约 0.14 MB；旧的逐台展开会到 ~10 MB 量级
    check("响应体积不随重复展开增长（< 1 MB）", body_bytes < 1_000_000,
          f"{body_bytes/1e6:.2f} MB")
    per_switch = len(risk["unreachable_access"][0])
    check("失联条目不含内联分量（仅 node/component 引用）", per_switch <= 4,
          f"字段数={per_switch}")


def main(base: str) -> int:
    print(f"试跑目标: {base}")

    # 1. 健康检查与 /docs
    status, health = call("GET", "/health", base)
    check("GET /health 200", status == 200 and health.get("status") == "ok",
          f"status={status} latest={health.get('latest_version') if health else None}")
    try:
        with urllib.request.urlopen(base.rstrip("/") + "/docs", timeout=10) as resp:
            docs_ok = resp.status == 200 and b"swagger" in resp.read(20000).lower()
        check("GET /docs 返回 Swagger UI", docs_ok)
    except Exception as exc:  # noqa: BLE001
        check("GET /docs 返回 Swagger UI", False, repr(exc))
    status, openapi = call("GET", "/openapi.json", base)
    check("GET /openapi.json 200", status == 200 and "paths" in (openapi or {}),
          f"paths={len((openapi or {}).get('paths', {}))}")

    # 2. 提交样例盘点
    sample = load_json("sample_inventory.json")
    status, submitted = call("POST", "/api/inventories", base, sample)
    check("提交样例盘点 201", status == 201, f"status={status}")
    if status != 201:
        print(json.dumps(submitted, ensure_ascii=False, indent=2))
        return _summary(1)
    v1_hash = submitted["snapshot_hash"]
    check("首版版本号为 1", submitted["version"] == 1, f"v{submitted['version']}")
    check("状态矩阵完整覆盖", submitted["coverage"]["complete"] is True,
          f"{submitted['coverage']['provided_entries']} 条状态")

    # 3. v1 整批推演
    status, a1 = call("POST", "/api/analyze", base, {})
    check("v1 推演 200", status == 200, f"status={status}")
    if status != 200:
        print(json.dumps(a1, ensure_ascii=False, indent=2))
        return _summary(1)
    print_batch("补报前 · 最新版 v1 建议", a1)
    check("v1 仅推荐 C-P02-05", a1["recommended_candidate_ids"] == EXP_V1,
          str(a1["recommended_candidate_ids"]))
    check("v1 批次绑定 v1 hash", a1["snapshot_hash"] == v1_hash)

    # 带 query 的 GET 钉版查询
    status, a1_pinned = call("GET", "/api/recommendations?version=1", base)
    check("钉版 v1 查询 hash 一致", status == 200 and a1_pinned["snapshot_hash"] == v1_hash)
    check("钉版 v1 结论一致", a1_pinned["recommended_candidate_ids"] == EXP_V1)

    # 4. 并发查询 + 补报（模拟补报期间照常查询）
    report = load_json("state_report_v2.json")
    observed: list[dict] = []
    obs_lock = threading.Lock()
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            st, data = call("POST", "/api/analyze", base, {})
            if st == 200 and isinstance(data, dict):
                with obs_lock:
                    observed.append({
                        "version": data["inventory_version"],
                        "hash": data["snapshot_hash"],
                        "recs": tuple(data["recommended_candidate_ids"]),
                    })

    threads = [threading.Thread(target=reader, daemon=True) for _ in range(6)]
    for t in threads:
        t.start()
    time.sleep(0.3)  # 让并发查询先跑起来
    status, reported = call("POST", "/api/state-reports", base, report)
    report_ok = status == 200
    check("补报成功生成新版本", report_ok and reported.get("version") == 2,
          f"status={status} body={json.dumps(reported, ensure_ascii=False)[:300]}")
    v2_hash = reported.get("snapshot_hash") if report_ok else None
    time.sleep(0.5)
    stop.set()
    for t in threads:
        t.join(timeout=5)

    by_version: dict[int, int] = {}
    coherent = True
    coherence_detail = []
    for ob in observed:
        by_version[ob["version"]] = by_version.get(ob["version"], 0) + 1
        if ob["version"] == 1:
            ok = ob["hash"] == v1_hash and list(ob["recs"]) == EXP_V1
        elif ob["version"] == 2:
            ok = ob["hash"] == v2_hash and list(ob["recs"]) == EXP_V2
        else:
            ok = False
        if not ok:
            coherent = False
            coherence_detail.append(ob)
    check("补报期间并发查询无错误批次", len(observed) > 0,
          f"共采集 {len(observed)} 个批次")
    check("每个并发批次都与所绑版本一致（无半版混合）", coherent,
          f"版本分布={by_version} 异常={coherence_detail[:2]}")
    print(f"  并发查询版本分布: {by_version}")

    # 5. 补报后新查询按 v2 复核
    status, a2 = call("POST", "/api/analyze", base, {})
    check("补报后最新推演 200", status == 200, f"status={status}")
    print_batch("补报后 · 最新版 v2 建议", a2)
    check("v2 推荐 [C-P01-13, C-P02-05]",
          a2["recommended_candidate_ids"] == EXP_V2,
          str(a2["recommended_candidate_ids"]))
    check("v2 批次绑定 v2 hash", a2["snapshot_hash"] == v2_hash)

    # 6. 历史版本不可变
    status, a1_again = call("POST", "/api/analyze", base, {"version": 1})
    check("补报后钉 v1 结论仍为 [C-P02-05]",
          status == 200 and a1_again["recommended_candidate_ids"] == EXP_V1
          and a1_again["snapshot_hash"] == v1_hash)

    status, versions = call("GET", "/api/versions", base)
    check("版本列表包含 v1/v2",
          status == 200 and [v["version"] for v in versions["versions"]] == [1, 2],
          str([v["version"] for v in (versions or {}).get("versions", [])]))

    # 7. 错误路径抽查
    status, _ = call("POST", "/api/analyze", base, {"version": 999})
    check("不存在版本返回 404", status == 404, f"status={status}")
    status, conflict = call("POST", "/api/state-reports", base,
                           {"base_version": 1,
                            "updates": [{"link_id": "L7", "vlan_id": 10,
                                         "state": "blocking"}]})
    check("过期 base_version 补报返回 409", status == 409,
          conflict.get("detail", "") if isinstance(conflict, dict) else "")

    # 8. 大批接入交换机同时失联（汇聚上联被拔除）的盘点
    check_large_disconnect(base, n=400)

    return _summary(0 if all(ok for _, ok, _ in checks) else 1,
                    extra={"v1_recommended": EXP_V1, "v2_recommended": EXP_V2,
                           "concurrency_versions": by_version})


def _summary(code: int, extra: dict | None = None) -> int:
    passed = sum(1 for _, ok, _ in checks if ok)
    failed = sum(1 for _, ok, _ in checks if not ok)
    print(f"\n===== 试跑自检：{passed} 通过 / {failed} 失败 =====")
    result = {
        "passed": passed,
        "failed": failed,
        "checks": [{"name": n, "ok": ok, "detail": d} for n, ok, d in checks],
    }
    if extra:
        result.update(extra)
    out = ROOT / "trial-result.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"结果已写入 {out}")
    return code


if __name__ == "__main__":
    base_url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
    raise SystemExit(main(base_url))
