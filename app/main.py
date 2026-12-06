"""FastAPI 入口：交换机成环离线核对服务。

启动（本地）：
    pip install -r requirements.txt
    uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

容器：
    docker compose up --build
    打开 http://localhost:8000/docs 提交 examples/sample_inventory.json
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import __version__
from .engine import analyze_inventory
from .schemas import AnalyzeRequest, InventoryIn, StateReportIn
from .store import StoreError, state_coverage, store

app = FastAPI(
    title="交换机成环离线核对 API",
    description=(
        "录入交换机间链路、可拔候选跳线、各 VLAN 接入交换机与网关位置，"
        "以及每条链路在各 VLAN 的 转发/阻塞/未知 状态；逐根推演拔除候选跳线，"
        "按“未知全转发也无环、未知全阻塞时接入仍可达网关”的双极端规则给出建议，"
        "并对不可推荐候选列出可能的环/失联位置。盘点按版本固化，补报生成新版本，"
        "每批建议绑定同一版快照。"
    ),
    version=__version__,
)


@app.exception_handler(StoreError)
async def _store_error_handler(_request: Request, exc: StoreError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.get("/", tags=["meta"])
def root() -> dict:
    return {
        "service": "switch-loop-check",
        "version": __version__,
        "docs": "/docs",
        "health": "/health",
        "endpoints": {
            "submit_inventory": "POST /api/inventories",
            "list_versions": "GET /api/versions",
            "get_version": "GET /api/versions/{version}",
            "state_report": "POST /api/state-reports",
            "analyze": "POST /api/analyze",
            "recommendations_get": "GET /api/recommendations",
        },
    }


@app.get("/health", tags=["meta"])
def health() -> dict:
    versions = store.list_meta()
    latest = versions[-1] if versions else None
    return {
        "status": "ok",
        "service": "switch-loop-check",
        "version": __version__,
        "inventory_versions": len(versions),
        "latest_version": latest["version"] if latest else None,
        "latest_hash": latest["snapshot_hash"] if latest else None,
    }


@app.post("/api/inventories", tags=["inventory"], status_code=201)
def submit_inventory(payload: InventoryIn) -> dict:
    """提交一份完整盘点，生成 v1 基线版本（或追加一个新的基线版本）。"""
    snap = store.create_baseline(payload)
    return {
        "version": snap.version,
        "inventory_id": snap.inventory_id,
        "created_at": snap.created_at,
        "kind": snap.kind,
        "snapshot_hash": snap.snapshot_hash,
        "coverage": state_coverage(snap.inventory),
        "counts": {
            "nodes": len(snap.inventory.nodes),
            "links": len(snap.inventory.links),
            "candidates": len(snap.inventory.candidates),
            "vlans": len(snap.inventory.vlans),
            "state_entries": len(snap.inventory.states),
        },
        "next_steps": [
            "POST /api/analyze 查看逐候选推演建议",
            "POST /api/state-reports 补报链路状态（生成新版本）",
        ],
    }


@app.get("/api/versions", tags=["inventory"])
def list_versions() -> dict:
    return {"versions": store.list_meta()}


@app.get("/api/versions/{version}", tags=["inventory"])
def get_version(version: int) -> dict:
    """取回某一版盘点的完整内容（含状态矩阵）与版本元数据。"""
    snap = store.get(version)
    return {
        "version": snap.version,
        "inventory_id": snap.inventory_id,
        "created_at": snap.created_at,
        "kind": snap.kind,
        "parent_version": snap.parent_version,
        "snapshot_hash": snap.snapshot_hash,
        "report_id": snap.report_id,
        "note": snap.note,
        "changes": list(snap.changes),
        "coverage": state_coverage(snap.inventory),
        "inventory": snap.inventory.model_dump(mode="json"),
    }


@app.post("/api/state-reports", tags=["report"])
def submit_state_report(report: StateReportIn) -> dict:
    """补报链路在各 VLAN 上的状态；原子地生成下一版盘点。

    补报处理期间查询不受影响（查询读取已固化的快照版本）；
    成功后默认查询即按新版本复核。
    """
    snap = store.apply_state_report(report)
    return {
        "version": snap.version,
        "parent_version": snap.parent_version,
        "inventory_id": snap.inventory_id,
        "created_at": snap.created_at,
        "snapshot_hash": snap.snapshot_hash,
        "report_id": snap.report_id,
        "applied_changes": list(snap.changes),
        "applied_change_count": len(snap.changes),
        "unchanged_updates": len(report.updates) - len(snap.changes),
        "coverage": state_coverage(snap.inventory),
        "next_step": "POST /api/analyze（不带 version 即按本版重新判断）",
    }


def _run_analyze(version: int | None, candidate_ids: list[str] | None) -> dict:
    snap = store.get(version)
    try:
        return analyze_inventory(
            snap.inventory,
            version=snap.version,
            snapshot_hash=snap.snapshot_hash,
            candidate_ids=candidate_ids,
        )
    except ValueError as exc:
        raise StoreError(422, str(exc)) from exc


@app.post("/api/analyze", tags=["analysis"])
def analyze(payload: AnalyzeRequest) -> dict:
    """对指定版本（缺省最新版）的全部/指定候选跳线做整批推演。

    响应中的 inventory_version + snapshot_hash 标识本批建议所依据的
    同一版盘点；多次请求同一版本结果一致。
    """
    return _run_analyze(payload.version, payload.candidate_ids)


@app.get("/api/recommendations", tags=["analysis"])
def recommendations(
    version: int | None = None,
    candidate_ids: str | None = None,
) -> dict:
    """GET 形式的推演入口，方便浏览器/curl 快速核对。

    candidate_ids 为逗号分隔的候选 id，如 ``C1,C2``；缺省推演全部。
    """
    ids = None
    if candidate_ids:
        ids = [part.strip() for part in candidate_ids.split(",") if part.strip()]
    return _run_analyze(version, ids)
