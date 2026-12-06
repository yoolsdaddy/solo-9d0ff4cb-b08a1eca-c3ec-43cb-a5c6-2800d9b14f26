"""版本化盘点存储（进程内、线程安全、离线可用）。

设计要点：
- 每次提交盘点生成一个不可变快照（version 单调递增），整批推演只读取
  同一个快照对象，因此“每批建议依据同一版盘点”。
- 补报链路状态不是原地修改，而是基于最新版深拷贝后生成新版本；
  补报的“校验 + 落版”在同一把锁内完成，期间查询仍可读取旧最新版，
  不会看到半批更新。补报成功后，新查询默认读到新版本。
- 可选 base_version 做乐观并发控制：补报方基于的版本不是最新版时返回 409。

容器重启后数据清空（离线核对工具，盘点数据来自录入/样例提交）；
如需持久化可后续把快照落到挂载卷的 JSON/SQLite（见 README 待办）。
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .schemas import InventoryIn, StateEntryIn, StateReportIn


class StoreError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class Snapshot:
    version: int
    inventory_id: str
    created_at: str
    kind: str  # "baseline" | "state_report"
    parent_version: int | None
    snapshot_hash: str
    inventory: InventoryIn
    report_id: str | None = None
    note: str | None = None
    changes: tuple[dict, ...] = field(default_factory=tuple)


def canonical_hash(inv: InventoryIn) -> str:
    """对盘点内容做规范化 JSON 后取 SHA-256，用于校验“同一版”。"""
    payload = inv.model_dump(mode="json")
    blob = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def state_coverage(inv: InventoryIn) -> dict:
    expected = {(link.id, vlan.id) for link in inv.links for vlan in inv.vlans}
    provided = {(e.link_id, e.vlan_id) for e in inv.states}
    missing = sorted(expected - provided)
    return {
        "expected_matrix": len(expected),
        "provided_entries": len(inv.states),
        "complete": not missing,
        "missing": [
            {"link_id": lid, "vlan_id": vid} for lid, vid in missing
        ],
    }


class InventoryStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._snapshots: list[Snapshot] = []

    def create_baseline(self, inv: InventoryIn) -> Snapshot:
        with self._lock:
            version = len(self._snapshots) + 1
            inventory_id = inv.inventory_id or (
                f"INV-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-v{version}"
            )
            inv = inv.model_copy(update={"inventory_id": inventory_id})
            snap = Snapshot(
                version=version,
                inventory_id=inventory_id,
                created_at=datetime.now(timezone.utc).isoformat(),
                kind="baseline",
                parent_version=None,
                snapshot_hash=canonical_hash(inv),
                inventory=inv,
                note=inv.note,
            )
            self._snapshots.append(snap)
            return snap

    def apply_state_report(self, report: StateReportIn) -> Snapshot:
        with self._lock:
            if not self._snapshots:
                raise StoreError(
                    409, "当前没有任何盘点版本，请先 POST /api/inventories 提交盘点"
                )
            latest = self._snapshots[-1]
            if (
                report.base_version is not None
                and report.base_version != latest.version
            ):
                raise StoreError(
                    409,
                    f"补报基于版本 v{report.base_version}，但最新盘点为 "
                    f"v{latest.version}；请先 GET /api/versions 或重新推演后再补报",
                )

            inv = latest.inventory.model_copy(deep=True)
            link_ids = {link.id for link in inv.links}
            vlan_ids = {v.id for v in inv.vlans}
            index = {(e.link_id, e.vlan_id): i for i, e in enumerate(inv.states)}

            changes: list[dict] = []
            for upd in report.updates:
                if upd.link_id not in link_ids:
                    raise StoreError(
                        422,
                        f"补报条目引用了不存在的链路 {upd.link_id}",
                    )
                if upd.vlan_id not in vlan_ids:
                    raise StoreError(
                        422,
                        f"补报条目引用了盘点中不存在的 VLAN {upd.vlan_id}",
                    )
                key = (upd.link_id, upd.vlan_id)
                new_entry = StateEntryIn(
                    link_id=upd.link_id,
                    vlan_id=upd.vlan_id,
                    state=upd.state,
                )
                if key in index:
                    old_state = inv.states[index[key]].state
                    if old_state != upd.state:
                        inv.states[index[key]] = new_entry
                        changes.append(
                            {
                                "link_id": upd.link_id,
                                "vlan_id": upd.vlan_id,
                                "old_state": old_state,
                                "new_state": upd.state,
                            }
                        )
                else:
                    inv.states.append(new_entry)
                    changes.append(
                        {
                            "link_id": upd.link_id,
                            "vlan_id": upd.vlan_id,
                            "old_state": None,
                            "new_state": upd.state,
                        }
                    )

            version = latest.version + 1
            snap = Snapshot(
                version=version,
                inventory_id=latest.inventory_id,
                created_at=datetime.now(timezone.utc).isoformat(),
                kind="state_report",
                parent_version=latest.version,
                snapshot_hash=canonical_hash(inv),
                inventory=inv,
                report_id=report.report_id,
                note=report.note,
                changes=tuple(changes),
            )
            self._snapshots.append(snap)
            return snap

    def get(self, version: Optional[int] = None) -> Snapshot:
        with self._lock:
            if not self._snapshots:
                raise StoreError(404, "盘点存储为空：请先提交样例盘点")
            if version is None:
                return self._snapshots[-1]
            for snap in self._snapshots:
                if snap.version == version:
                    return snap
            raise StoreError(
                404,
                f"盘点版本 v{version} 不存在；当前共有 v1..v{self._snapshots[-1].version}",
            )

    def list_meta(self) -> list[dict]:
        with self._lock:
            return [
                {
                    "version": s.version,
                    "inventory_id": s.inventory_id,
                    "created_at": s.created_at,
                    "kind": s.kind,
                    "parent_version": s.parent_version,
                    "snapshot_hash": s.snapshot_hash,
                    "report_id": s.report_id,
                    "note": s.note,
                    "change_count": len(s.changes),
                    "candidate_count": len(s.inventory.candidates),
                    "vlan_count": len(s.inventory.vlans),
                    "link_count": len(s.inventory.links),
                }
                for s in self._snapshots
            ]

    def reset(self) -> None:
        """测试辅助：清空所有版本。"""
        with self._lock:
            self._snapshots.clear()


# 进程内单例；测试可替换 app.main.store
store = InventoryStore()
