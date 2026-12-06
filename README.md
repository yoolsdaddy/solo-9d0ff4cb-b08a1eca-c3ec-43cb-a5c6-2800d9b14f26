# 交换机成环离线核对服务（FastAPI + Docker Compose）

接入交换机疑似成环时，网管需要判断“先拔哪根跳线”。本服务把盘点（交换机、
链路、可拔位置、各 VLAN 的接入交换机与网关位置、每条链路在各 VLAN 的
**转发 / 阻塞 / 未知** 状态）录入后，对每根候选跳线逐一做拔除推演，
按下面的双极端规则给出可拔建议，并对不推荐的候选列出**可能的环位置**或
**失联位置**。全部计算为本地图算法，不依赖外部网络或设备。

## 1. 判定规则（核心语义）

对每根候选跳线 `C`（等价于从拓扑中删除其对应链路 `Lc`），在**每个 VLAN**
上分别做两种极端推演：

| 推演 | 未知链路的处理 | 保留的边 | 必须满足 |
|---|---|---|---|
| 环压力测试 | 全部按**转发** | 已知转发 + 未知（已知阻塞仍阻塞），再删除候选链路 | 图中**无环** |
| 连通压力测试 | 全部按**阻塞** | 仅已知转发，再删除候选链路 | 该 VLAN 每个接入交换机都能到达至少一个网关节点 |

**只有所有 VLAN 的两个条件同时成立，该候选才标记为 `recommended=true`**，
即“未知链路全转发也无环、全阻塞时接入交换机仍能到达各自网关，才推荐拔除”。

- 环检测用并查集 + Tarjan 桥/基本环提取，输出具体环路径、环上链路与
  “位于环上的链路”集合（并行跳线也能区分）。
- 连通性用 BFS 可达性 + 连通分量，输出不可达接入交换机及其所在分量。
- 其余候选在响应的 `loop_risks` / `disconnect_risks` 中给出可定位的
  VLAN、链路 id/名称、节点 id/名称与中文描述。

## 2. 版本化盘点与补报一致性

- 每次 `POST /api/inventories` 生成一个**不可变快照版本**（v1、v2…，
  带 SHA-256 `snapshot_hash`）。
- 整批推演 `POST /api/analyze`（或 `GET /api/recommendations`）只读取
  **一个快照对象**，响应回带 `inventory_version` 与 `snapshot_hash`；
  因此“每批建议依据同一版盘点”，可复现、可审计。
- `POST /api/state-reports` 补报链路状态时：
  - 校验通过后基于**最新版深拷贝**打补丁，原子追加为**新版本**；
  - 补报进行期间查询照常服务，读到的仍是已固化的旧版本，不会出现
    “半批更新”的混合拓扑；
  - 补报成功后，不带 `version` 的新查询自动按最新版本复核；
  - 可选 `base_version` 做乐观锁：与最新版不一致返回 `409`。
- 可随时 `GET /api/versions`、`GET /api/versions/{v}` 回看任一版盘点。

> 存储为进程内线程安全结构（`threading.RLock` + 不可变快照），容器重启
> 数据清空；这符合“离线核对、现场录入”的定位。需要持久化时见文末待办。

## 3. 目录结构

```
.
├── app/
│   ├── main.py        # FastAPI 路由（盘点 / 版本 / 补报 / 推演）
│   ├── schemas.py     # Pydantic 模型、状态枚举与中文别名归一化
│   ├── topology.py    # 环检测、桥/环边、可达性、连通分量（纯函数）
│   ├── engine.py      # 候选拔除双极端推演与风险定位
│   └── store.py      # 版本化快照存储 + 原子补报
├── examples/
│   ├── sample_inventory.json   # 样例盘点（6 交换机 / 7 链路 / 4 候选 / 3 VLAN / 21 条状态）
│   └── state_report_v2.json    # 样例补报（5 条状态修正，生成 v2）
├── scripts/
│   └── trial.py       # 零依赖端到端试跑 + 自检（含并发补报一致性）
├── tests/              # pytest：图算法 / 样例判定 / API 与并发
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── requirements-dev.txt
```

## 4. 用 Docker Compose 启动（交付方式）

前提：本机装有 Docker Engine 与 Docker Compose v2。

```bash
cd /workspace
docker compose up --build
```

服务启动后：

- Swagger 文档（在浏览器提交样例盘点的地方）：<http://localhost:8000/docs>
- ReDoc：<http://localhost:8000/redoc>
- 健康检查：<http://localhost:8000/health>

容器内置 `HEALTHCHECK`；端口映射 `8000:8000`。

### 在 /docs 提交样例盘点

1. 打开 <http://localhost:8000/docs>；
2. 展开 **`POST /api/inventories`** → 点 **Try it out**；
3. 把 [`examples/sample_inventory.json`](examples/sample_inventory.json)
   的完整内容粘贴到请求体（默认示例也是同构结构），点 **Execute**；
4. 看到 `201` 且 `version: 1`、`coverage.complete: true`（21 条状态）；
5. 展开 **`POST /api/analyze`** → Execute（请求体留 `{}`），即可看到
   v1 整批建议：**仅 `C-P02-05`（P02 配线架 05 口，AGG1–AGG2 互联跳线 L7）
   推荐拔除**；其余候选分别列出核心三角环 `L5/L6/L7` 或接入失联位置。

也可以用命令行完成同样的提交：

```bash
curl -s -X POST http://localhost:8000/api/inventories \
  -H 'Content-Type: application/json' \
  --data @examples/sample_inventory.json | python3 -m json.tool

curl -s -X POST http://localhost:8000/api/analyze \
  -H 'Content-Type: application/json' -d '{}' | python3 -m json.tool
```

### 试跑“补报后重新判断”

```bash
# 补报 5 条现场核实状态（L7 三 VLAN 均阻塞、L6@V10 转发、L5@V20 转发）
curl -s -X POST http://localhost:8000/api/state-reports \
  -H 'Content-Type: application/json' \
  --data @examples/state_report_v2.json | python3 -m json.tool

# 新查询按 v2 复核：推荐变为 C-P01-13 与 C-P02-05
curl -s -X POST http://localhost:8000/api/analyze \
  -H 'Content-Type: application/json' -d '{}' | python3 -m json.tool

# 钉住旧版复核：v1 结论仍只有 C-P02-05，hash 不变
curl -s -X POST http://localhost:8000/api/analyze \
  -H 'Content-Type: application/json' \
  -d '{"version": 1}' | python3 -m json.tool
```

一键端到端自检（会自动完成上述全部步骤，并在补报瞬间发起 6 路并发查询）：

```bash
python3 scripts/trial.py http://localhost:8000
# 末尾输出 “试跑自检：21 通过 / 0 失败”，并写 trial-result.json
```

## 5. 样例盘点的推演结论（设计好的可复现剧情）

拓扑：`CORE1` 为三个 VLAN 的网关；`AGG1/AGG2` 双上联 `CORE1` 并有互联
`L7`；`ACC1` 双上行（`L1` 主用转发、`L2` 备用阻塞）；`ACC2` 单上行 `L3`；
`ACC3` 经 `L4` 上 `AGG2`。初始矩阵中 `L7` 三个 VLAN 全为 unknown，
`L6@V10`、`L5@V20` 为 unknown。

**v1（补报前）逐候选结果：**

| 候选 | 拔除链路 | 结论 | 依据（风险位置） |
|---|---|---|---|
| `C-P01-12` | L1（ACC1 主用上行） | 不推荐 | 未知全转发时 VLAN10/20 核心三角 **L5–L6–L7 成环**；未知全阻塞时 **ACC1 失联**（L2 已知阻塞） |
| `C-P01-13` | L2（ACC1 备用上行，已知阻塞） | 不推荐 | 连通性仍满足，但未知全转发时 VLAN10/20 仍存在 **L5–L6–L7 环** |
| `C-P02-05` | L7（AGG1–AGG2 互联） | **推荐** | 拔除后两极端下所有 VLAN 均无环且接入均可达网关 |
| `C-CORE-U20-01` | L5（AGG1–CORE1） | 不推荐 | 无环风险，但未知全阻塞时 VLAN10 的 **ACC1/ACC2**、VLAN30 的 **ACC2** 被隔离在 AGG1 侧 |

**v2（补报 5 条状态后）：** `L7` 确认三 VLAN 均阻塞、`L6@V10` 与
`L5@V20` 确认转发，未知项清零。重判结果：

- `C-P02-05` 仍推荐（拔一条已阻塞互联跳线，无副作用）；
- `C-P01-13` **新转为推荐**（其原环风险完全依赖“未知链路可能全转发”，
  状态落定后剩余图为树，ACC1 经 L1 仍可达网关）；
- `C-P01-12` 仍不推荐：拔掉主用 L1 后 ACC1 只剩已知阻塞的 L2，必然失联；
- `C-CORE-U20-01` 仍不推荐：拔掉 AGG1 上联会隔离 ACC1/ACC2。

这正体现“补报成功后新查询按新状态复核”，而钉住 v1 的历史批次结论保持不变。

## 6. API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/` | 服务信息与端点索引 |
| `GET` | `/health` | 健康检查与最新版本 |
| `POST` | `/api/inventories` | 提交完整盘点 → 新版本（首份为 v1） |
| `GET` | `/api/versions` | 全部版本元数据 |
| `GET` | `/api/versions/{v}` | 某版完整盘点与补报变更 |
| `POST` | `/api/state-reports` | 补报状态批次 → 下一版本（可选 `base_version`） |
| `POST` | `/api/analyze` | 整批推演，体：`{"version": 1, "candidate_ids": ["C1"]}` 均可选 |
| `GET` | `/api/recommendations?version=1&candidate_ids=C1,C2` | 同上的 GET 形式 |

状态字段接受 `forwarding/blocking/unknown`，也接受中文及别名
（`转发/阻塞/未知`、`F/B/U`、`blocked`、`待补报` 等），归一化后入库。
引用完整性、重复状态、重复 id、非法 VLAN 等返回 `422`；版本不存在 `404`；
过期补报/空存储补报 `409`。

## 7. 本地开发与测试（无 Docker 时）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

pytest tests/ -q          # 20 个用例：图算法 / 样例 v1·v2 判定 / API / 并发
python3 scripts/trial.py  # 需先启动服务
```

## 8. 本次交付的试跑结果（2026-12-06，构建沙箱内）

构建沙箱**没有 Docker 守护进程且无 root/sudo**，因此 Docker Compose 未能
在本机实际起容器；已用与 `requirements.txt` 完全相同的依赖版本
（fastapi 0.115.6 / uvicorn 0.34.0 / pydantic 2.10.4）以
`uvicorn app.main:app` 等价启动并完成全流程试跑：

- `pytest tests/ -q`：**20 passed**（含样例 v1 仅 `C-P02-05` 推荐、
  补报后 v2 推荐 `C-P01-13 + C-P02-05`、过期 base_version 409、
  12 线程并发补报版本连续一致）。
- `scripts/trial.py` 对实时服务自检：**21 通过 / 0 失败**；
  `/docs` Swagger UI、`/openapi.json`（8 个路径）均正常。
- 补报瞬间 6 路并发查询共采集 **181 个推演批次**（读到 v1 66 次、v2 115 次），
  **每个批次的 `inventory_version`/`snapshot_hash`/推荐集合都与所绑版本一致**，
  无混合版本批次；服务日志 194 次请求无任何 `5xx`/Traceback。
- 关键结论与第 5 节表格完全一致；`docker-compose.yml` 已通过 YAML 解析校验。

在装有 Docker 的机器上执行 `docker compose up --build` 后，按第 4 节在
`/docs` 提交 `examples/sample_inventory.json` 即可复现上述结果。

## 9. 已完成功能 / 待完成工作

### 已完成

- [x] FastAPI 离线服务，完整盘点录入模型（节点/链路/可拔位置/VLAN 接入与网关/链路×VLAN 状态矩阵），含引用与重复校验、中文状态别名。
- [x] 逐候选拔除推演；双极端规则（未知全转发无环 + 未知全阻塞可达网关）逐 VLAN 判定并聚合推荐。
- [x] 不可推荐候选的风险定位：具体环路径/环上链路/环边集合；不可达接入交换机、所在连通分量与中文描述。
- [x] 版本化快照 + SHA-256；整批建议绑定同一版；补报原子生成新版本；`base_version` 乐观锁 409；历史版本可查可复算。
- [x] `/docs` 可直接提交样例盘点；提供样例盘点与补报样例、一键试跑脚本、20 个测试。
- [x] Dockerfile + docker-compose.yml（含健康检查）。
- [x] 交付前核对改动并实跑“补报 → 重新判断”全流程（见第 8 节）。

### 待完成 / 建议后续

- [ ] 在具备 Docker Engine 的环境实跑 `docker compose up --build` 并在
      `/docs` 手工提交一次样例（本沙箱无容器运行时，仅做了等价 uvicorn 试跑与 YAML 校验）。
- [ ] 进程内存储重启丢失；若要用于真实值班，建议把版本快照持久化到挂载卷的
      JSON/SQLite，并加盘点导入/导出与操作审计。
- [ ] 可增加：多盘点单（inventory 谱系）管理、候选批量对比图可视化、
      简单前端页面（当前以 Swagger/JSON 为主）、鉴权与内网访问控制。
- [ ] 环枚举目前每 VLAN 最多返回 6 条基本环用于定位；超大拓扑可换
      全量环/最小环集与更丰富的报告导出（Markdown/PDF）。
