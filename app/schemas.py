"""盘点数据的 Pydantic 模型与校验。

链路在每个 VLAN 上的状态只有三种：
- forwarding 转发（该 VLAN 内参与二层转发）
- blocking   阻塞（STP/手工阻塞，该 VLAN 内不转发）
- unknown    未知（尚未补报，推演时分别按“全转发 / 全阻塞”做两端压力测试）

为方便在 /docs 中直接粘贴中文盘点，状态字段同时接受中文与常见缩写别名，
落库/推演时统一归一化为英文规范值。
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator

STATE_FORWARDING = "forwarding"
STATE_BLOCKING = "blocking"
STATE_UNKNOWN = "unknown"
VALID_STATES = (STATE_FORWARDING, STATE_BLOCKING, STATE_UNKNOWN)

_STATE_ALIASES = {
    # 规范值自身
    "forwarding": STATE_FORWARDING,
    "forward": STATE_FORWARDING,
    "fwd": STATE_FORWARDING,
    "f": STATE_FORWARDING,
    "转发": STATE_FORWARDING,
    "通": STATE_FORWARDING,
    "放行": STATE_FORWARDING,
    "blocking": STATE_BLOCKING,
    "blocked": STATE_BLOCKING,
    "block": STATE_BLOCKING,
    "blk": STATE_BLOCKING,
    "b": STATE_BLOCKING,
    "阻塞": STATE_BLOCKING,
    "阻断": STATE_BLOCKING,
    "discarding": STATE_BLOCKING,
    "unknown": STATE_UNKNOWN,
    "unverified": STATE_UNKNOWN,
    "unknown_state": STATE_UNKNOWN,
    "u": STATE_UNKNOWN,
    "?": STATE_UNKNOWN,
    "未知": STATE_UNKNOWN,
    "未明": STATE_UNKNOWN,
    "待核实": STATE_UNKNOWN,
    "待补报": STATE_UNKNOWN,
}


def normalize_state(value: object) -> str:
    """把各种写法的链路/VLAN 状态归一化为规范枚举字符串。"""
    if value is None:
        raise ValueError("链路状态不能为空")
    key = str(value).strip().lower()
    if key not in _STATE_ALIASES:
        # 中文不受 lower() 影响，再用原始去空格形式查一次
        raw = str(value).strip()
        if raw in _STATE_ALIASES:
            return _STATE_ALIASES[raw]
        raise ValueError(
            f"非法链路状态 {value!r}，允许：forwarding/blocking/unknown "
            "（或 转发/阻塞/未知）"
        )
    return _STATE_ALIASES[key]


class NodeIn(BaseModel):
    """一台交换机（节点）。"""

    id: str = Field(min_length=1, max_length=64, description="交换机唯一标识，如 ACC1")
    name: Optional[str] = Field(default=None, description="交换机名称/角色描述")
    location: Optional[str] = Field(default=None, description="物理位置，如 1F 弱电间")
    role: Optional[str] = Field(default=None, description="角色：access/aggregation/core")


class LinkIn(BaseModel):
    """交换机之间的一条物理链路（跳线/光纤/网线）。"""

    id: str = Field(min_length=1, max_length=64, description="链路唯一标识，如 L1")
    name: Optional[str] = Field(default=None, description="链路名称")
    a: str = Field(min_length=1, description="一端交换机 id")
    b: str = Field(min_length=1, description="另一端交换机 id")
    location: Optional[str] = Field(default=None, description="配线架/机柜位置")
    media: Optional[str] = Field(default=None, description="介质，如 fiber/copper")


class CandidateIn(BaseModel):
    """一个可拔位置（候选跳线），必须对应一条已录入链路。

    推演“拔掉该候选跳线”等价于在该 VLAN 的推演图中删除其对应链路。
    """

    id: str = Field(min_length=1, max_length=64, description="可拔位置/候选编号，如 C1")
    link_id: str = Field(min_length=1, description="对应的链路 id")
    label: Optional[str] = Field(default=None, description="跳线说明，如 P01-12 口")
    location: Optional[str] = Field(default=None, description="可拔位置")
    port_a: Optional[str] = Field(default=None, description="A 端端口")
    port_b: Optional[str] = Field(default=None, description="B 端端口")


class VlanIn(BaseModel):
    """一个 VLAN 的接入交换机与网关位置。"""

    id: int = Field(ge=1, le=4094, description="VLAN 号")
    name: Optional[str] = Field(default=None, description="VLAN 名称，如 OFFICE")
    access_nodes: list[str] = Field(min_length=1, description="该 VLAN 的接入交换机 id 列表")
    gateway_nodes: list[str] = Field(min_length=1, description="该 VLAN 的网关所在交换机 id 列表")


class StateEntryIn(BaseModel):
    """某条链路在某个 VLAN 上的状态。"""

    link_id: str
    vlan_id: int = Field(ge=1, le=4094)
    state: str

    @field_validator("state")
    @classmethod
    def _normalize_state(cls, v: str) -> str:
        return normalize_state(v)


class InventoryIn(BaseModel):
    """一份完整盘点：节点、链路、可拔位置、VLAN 与链路×VLAN 状态矩阵。"""

    inventory_id: Optional[str] = Field(default=None, description="盘点单号；缺省由服务生成")
    title: Optional[str] = Field(default=None, description="盘点标题")
    note: Optional[str] = Field(default=None)
    nodes: list[NodeIn]
    links: list[LinkIn]
    candidates: list[CandidateIn] = Field(default_factory=list)
    vlans: list[VlanIn]
    states: list[StateEntryIn] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_references_and_uniqueness(self) -> "InventoryIn":
        node_ids = [n.id for n in self.nodes]
        if len(set(node_ids)) != len(node_ids):
            raise ValueError("nodes 中存在重复的交换机 id")
        node_set = set(node_ids)
        if not node_set:
            raise ValueError("nodes 至少需要一台交换机")

        link_ids = [l.id for l in self.links]
        if len(set(link_ids)) != len(link_ids):
            raise ValueError("links 中存在重复的链路 id")
        link_set = set(link_ids)
        for link in self.links:
            if link.a == link.b:
                raise ValueError(f"链路 {link.id} 的两端不能是同一台交换机")
            if link.a not in node_set or link.b not in node_set:
                raise ValueError(f"链路 {link.id} 引用了不存在的交换机（{link.a}/{link.b}）")

        cand_ids = [c.id for c in self.candidates]
        if len(set(cand_ids)) != len(cand_ids):
            raise ValueError("candidates 中存在重复的候选 id")
        for cand in self.candidates:
            if cand.link_id not in link_set:
                raise ValueError(
                    f"候选 {cand.id} 引用了不存在的链路 {cand.link_id}"
                )

        vlan_ids = [v.id for v in self.vlans]
        if len(set(vlan_ids)) != len(vlan_ids):
            raise ValueError("vlans 中存在重复的 VLAN id")
        for vlan in self.vlans:
            for nid in vlan.access_nodes:
                if nid not in node_set:
                    raise ValueError(f"VLAN {vlan.id} 的接入交换机 {nid} 不存在")
            for nid in vlan.gateway_nodes:
                if nid not in node_set:
                    raise ValueError(f"VLAN {vlan.id} 的网关交换机 {nid} 不存在")
            if set(vlan.access_nodes) & set(vlan.gateway_nodes):
                raise ValueError(
                    f"VLAN {vlan.id} 的接入交换机与网关位置不能是同一节点"
                )

        seen: set[tuple[str, int]] = set()
        for entry in self.states:
            key = (entry.link_id, entry.vlan_id)
            if key in seen:
                raise ValueError(
                    f"链路 {entry.link_id} 在 VLAN {entry.vlan_id} 上的状态重复录入"
                )
            seen.add(key)
            if entry.link_id not in link_set:
                raise ValueError(
                    f"状态条目引用了不存在的链路 {entry.link_id}"
                )
            if entry.vlan_id not in set(vlan_ids):
                raise ValueError(
                    f"状态条目引用了盘点中不存在的 VLAN {entry.vlan_id}"
                )
        return self


class StateUpdateIn(BaseModel):
    """一条补报：修正某链路在某 VLAN 上的状态。"""

    link_id: str
    vlan_id: int = Field(ge=1, le=4094)
    state: str

    @field_validator("state")
    @classmethod
    def _normalize_state(cls, v: str) -> str:
        return normalize_state(v)


class StateReportIn(BaseModel):
    """补报批次。一批更新原子地落到最新版盘点，生成一个新版本。"""

    report_id: Optional[str] = None
    base_version: Optional[int] = Field(
        default=None,
        description="可选：提交时所基于的盘点版本；与最新版不一致时返回 409",
    )
    note: Optional[str] = None
    updates: list[StateUpdateIn] = Field(min_length=1)


class AnalyzeRequest(BaseModel):
    """推演请求：默认对最新版盘点的全部候选跳线做逐一推演。"""

    version: Optional[int] = Field(
        default=None, description="指定盘点版本；缺省使用最新版"
    )
    candidate_ids: Optional[list[str]] = Field(
        default=None, description="只推演指定候选；缺省推演全部候选"
    )
