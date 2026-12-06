# 园区备份网段共享 · 虚拟路由域导入服务

用 FastAPI 实现的多虚拟路由域（VRF）路由录入与批查服务：园区把**备份网段**共享给指定的虚拟路由域，各域录入自己的 IPv4 本地路由与**有序可导入源域**；查询时按入口域和目的地址批查命中的前缀、来源域与下一跳。

- 只导入源域的**本地路由**，导入项**不得再转供**其他域（无传递导入）；
- 选路：**最长前缀优先**；同前缀时**本地路由优先**，再按**导入顺序**裁决；
- 撤回源路由或导入关系后，新查询自动改走剩余可用路由，无可用路由则返回不可达；
- 更新期间照常查路；**同一批结果取自同一套不可变配置快照**；**错误更新整体保留原配置**；
- 每个域的本地路由表只建**一份**前缀索引，多个入口域共用；单地址查找按掩码长度分桶定位，**不随源表条数线性增长**；
- Docker Compose 一键启动，Swagger 演示页：<http://localhost:8000/docs>。

---

## 1. 需求与实现对照

| 任务要求 | 实现位置 / 接口 |
| --- | --- |
| 录入各域 IPv4 路由 | `PUT /api/domains/{domain}/routes`（单条 upsert）、`POST /api/domains/{domain}/routes/bulk`（批量，支持 `upsert`/`replace`） |
| 录入可导入源域顺序 | `PUT /api/domains/{domain}/imports`（整体设置有序列表，空列表清空）、`POST .../imports`（末尾追加）、`DELETE .../imports/{source}`（撤关系） |
| 按入口域 + 目的地址批查 | `POST /api/lookup/batch`（主接口）；另有 `POST /api/lookup` 别名、`GET /api/domains/{d}/lookup?ip=` 单查 |
| 只导入源域本地路由、禁止二次转供 | `app/core.py` 的 `DomainIndex.compile` 只引用每个源域的 `Domain.index`（源域本地表索引），**不递归**源域的 `sources`；种子中的 `vrf-chain` 专门验证此点 |
| 最长前缀；同前缀本地优先、再按导入顺序 | `Candidate.rank_key = (-prefix_length, tier, source_order)`，本地 `tier=0`，导入 `tier=1` 且 `source_order` 为源域在列表中的下标；在线解析用 `DomainIndex.lookup` 在“最长命中层”内按导入顺序取首个源 |
| 撤源路由 / 撤导入关系后改走剩余或不可达 | `DELETE .../routes/{prefix}`、`DELETE .../imports/{source}`、`DELETE /api/domains/{domain}`（删域并级联清理引用） |
| 更新期间照常查路、同批同一套配置 | 配置为不可变 `Snapshot`；批处理只调用一次 `store.snapshot()` 并复用该快照内的 `DomainIndex`；读路径不加写锁 |
| 错误更新保留原配置 | 所有输入先校验、候选快照在 `Store.update` 锁内基于当前快照构造，**全部成功后才替换引用**；校验/构造抛错则旧快照与旧索引都不动；请求体格式错误由 Pydantic 返回 422 |
| 多入口共用源表、单查不随源表条数线性增长 | 每个 `Domain` 构造时编成按前缀长度分桶的 `PrefixIndex`；入口域 `DomainIndex` 直接引用源域的同一份索引；单查只做 `(ip & mask)` 分桶哈希探测（IPv4 至多 33 层）；见 `scripts/lookup_bench.py` 实测 |
| 仅改导入关系/顺序沿用原索引；换表/撤路出新版本 | `Domain.with_sources` 复用 `index`；`Domain.with_routes` 重建。快照内按需编译的 `DomainIndex` 只属于该版本；在途查询持有旧快照即持有旧索引，最后一个引用释放后回收 |
| Docker Compose 启动、/docs 演示 | `Dockerfile` + `docker-compose.yml`；`/docs`（Swagger UI）、`/redoc`、`/openapi.json`；`/` 302 到 `/docs` |
| 自测撤回与跨域批查 | `tests/` 51 个用例全部通过；`scripts/demo.sh` 真实 HTTP 端到端演示；`scripts/concurrency_check.py` 并发压测；`scripts/lookup_bench.py` 查找工作量对照与换表/批查交错试跑 |

---

## 2. 目录结构

```
/workspace
├── app/
│   ├── __init__.py
│   ├── main.py          # FastAPI 工厂、异常处理、/ -> /docs、uvicorn 入口
│   ├── api.py           # 全部 HTTP 路由
│   ├── schemas.py       # Pydantic 请求/响应模型与边界校验
│   ├── core.py          # 不可变快照、线程安全 Store、LPM 裁决引擎
│   └── seed.py          # 园区备份共享演示拓扑与预期查询矩阵
├── tests/               # pytest 套件（51 用例）
│   ├── conftest.py
│   ├── test_engine.py          # 选路规则（LPM/本地优先/顺序/禁止级联）
│   ├── test_api_batch.py       # 批查 HTTP 契约、/docs、错误码
│   ├── test_config_api.py      # 录入/校验/原子性/级联
│   ├── test_withdrawal.py      # 撤回专项（路由/关系/域/失败更新保配置）
│   ├── test_consistency.py     # 快照一致性 + 多线程读写压测
│   └── test_shared_index.py    # 共享前缀索引：多入口共用、索引复用、版本隔离与回收
├── scripts/
│   ├── demo.sh               # 端到端 curl 演示（输出见 docs/demo-transcript.md）
│   ├── concurrency_check.py  # 对运行中服务的并发查路/更新不变量校验
│   └── lookup_bench.py       # 查找工作量对照（索引 vs 线性）与换表/批查交错试跑
├── docs/
│   └── demo-transcript.md    # 端到端演示记录与并发结果
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── requirements.txt          # 运行依赖（已按实测版本固定）
├── requirements-dev.txt      # 加 pytest / httpx 以便自测
├── pyproject.toml            # pytest 配置
└── README.md
```

---

## 3. 快速开始

### 3.1 Docker Compose（交付的推荐方式）

```bash
# 在仓库根目录
docker compose up --build          # 前台启动；或加 -d 后台
# 打开交互式文档：
open http://localhost:8000/docs
# 健康检查：
curl -s http://localhost:8000/api/health
# 跑一遍完整撤回/跨域演示（另开终端）：
BASE_URL=http://localhost:8000 bash scripts/demo.sh
# 停止：
docker compose down
```

容器以非 root 用户 `appuser` 运行，带 `HEALTHCHECK`（访问 `/api/health`），Compose 也声明了同名健康检查；启动命令与本地实测入口一致：

```
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> 本沙箱内没有 docker/podman 可执行文件与 `/var/run/docker.sock`，因此**镜像构建未能在该沙箱内实际执行**；已用同一 Python 3.11、同一依赖版本在虚拟环境中按相同入口启动验证，并模拟容器的 `WORKDIR /app` 布局验证了 `uvicorn` console 脚本的导入路径。详见第 7 节与“余项”。

### 3.2 本地运行（本次实测方式）

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
# 自测：
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q
```

本次环境系统 Python 为 3.11.2 且无 pip/venv 模块，实际使用独立 `uv` 建在 `/tmp/venv` 的环境，安装版本：`fastapi 0.165.2`、`pydantic 2.14.4`、`starlette 1.10.0`、`uvicorn 0.55.0`、`httpx 0.29.0`、`pytest 9.2.0`。

---

## 4. API 一览

所有接口前缀 `/api`，请求/响应均为 JSON；错误统一为：

```json
{ "error": { "code": "invalid_prefix", "message": "非法 IPv4 前缀: ...", "details": null } }
```

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康状态与当前 `config_version` |
| POST | `/api/admin/reset` | 原子恢复内置演示配置 |
| POST | `/api/domains` | 创建路由域（重名 409） |
| GET | `/api/domains` | 域列表（路由数、导入顺序、配置版本） |
| GET | `/api/domains/{domain}` | 域详情：本地路由 + 有序源列表 |
| DELETE | `/api/domains/{domain}` | 删域并**级联**摘除其他域对它的导入引用 |
| GET | `/api/domains/{domain}/effective-routes` | 每前缀裁决胜出表 |
| GET | `/api/domains/{domain}/routes` | 本地路由列表 |
| PUT | `/api/domains/{domain}/routes` | 录入/更新一条本地路由 `{prefix, next_hop}`（域不存在自动创建；同前缀覆盖） |
| POST | `/api/domains/{domain}/routes/bulk` | 批量录入 `{routes:[...], mode:"upsert\|replace"}`，整批校验原子生效 |
| DELETE | `/api/domains/{domain}/routes/{prefix}` | 撤回一条路由；`prefix` 是 CIDR，路径中可直接含 `/`（如 `/routes/10.10.0.0/16`） |
| PUT | `/api/domains/{domain}/imports` | **整体设置**有序源域 `{sources:[...]}`；源域必须已存在、不能是自身、不能重复；`[]` 清空 |
| POST | `/api/domains/{domain}/imports` | 末尾追加一个源域 `{source}`（重复 409） |
| DELETE | `/api/domains/{domain}/imports/{source}` | 撤掉一条导入关系 |
| POST | `/api/lookup/batch` | **批查主接口** `{domain, destinations:[...]}` |
| POST | `/api/lookup` | 同上的隐藏别名 |
| GET | `/api/domains/{domain}/lookup?ip=...` | 单地址查路 |

### 批查示例

```bash
curl -s http://localhost:8000/api/lookup/batch \
  -H 'Content-Type: application/json' \
  -d '{"domain":"vrf-office","destinations":["10.10.2.7","192.168.100.7","8.8.8.8"]}'
```

```json
{
  "domain": "vrf-office",
  "config_version": 2,
  "count": 3,
  "results": [
    {"destination": "10.10.2.7", "reachable": true, "prefix": "10.10.0.0/16",
     "prefix_length": 16, "source_domain": "backup-core", "origin": "imported",
     "next_hop": "10.10.0.254", "reason": null},
    {"destination": "192.168.100.7", "reachable": true, "prefix": "192.168.100.0/24",
     "prefix_length": 24, "source_domain": "backup-core", "origin": "imported",
     "next_hop": "192.168.100.1", "reason": null},
    {"destination": "8.8.8.8", "reachable": false, "prefix": null,
     "prefix_length": null, "source_domain": null, "origin": null,
     "next_hop": null,
     "reason": "no matching prefix in local or imported source routes"}
  ]
}
```

`config_version` 是本批结果所取自的快照版本；同一响应内所有结果必然来自同一版本配置。

---

## 5. 内置演示拓扑与预期矩阵

启动即播种（也可 `POST /api/admin/reset` 恢复），完整对应题目场景：

| 域 | 角色 | 本地路由（前缀 → 下一跳） | 导入顺序 |
| --- | --- | --- | --- |
| `backup-core` | 园区备份主源域 | `10.0.0.0/8→10.255.255.1`；`10.10.0.0/16→10.10.0.254`；`10.10.1.0/24→10.10.1.1`；`172.16.0.0/12→172.16.0.1`；`192.168.100.0/24→192.168.100.1` | — |
| `backup-peer` | 第二备份源域（同前缀重叠） | `10.10.0.0/16→10.10.0.2`；`172.31.0.0/16→172.31.0.1`；`192.168.100.0/24→192.168.100.2` | — |
| `vrf-office` | 办公域 | `10.10.1.0/24→10.10.1.254`（本地） | `[backup-core, backup-peer]` |
| `vrf-dmz` | DMZ 域（顺序相反） | 无 | `[backup-peer, backup-core]` |
| `vrf-chain` | 链式域（验证不级联） | `192.0.2.0/24→192.0.2.1` | `[vrf-office]` |

关键查询预期（已被测试与演示双重核对）：

| 入口域 | 目的 | 命中前缀 | 来源域 | 下一跳 | 说明 |
| --- | --- | --- | --- | --- | --- |
| vrf-office | `10.10.1.5` | `10.10.1.0/24` | **vrf-office（本地）** | `10.10.1.254` | 同前缀本地胜过 core 导入 |
| vrf-office | `10.10.2.7` | `10.10.0.0/16` | backup-core | `10.10.0.254` | 同前缀按导入顺序 core 在前 |
| vrf-office | `172.31.5.5` | `172.31.0.0/16` | backup-peer | `172.31.0.1` | /16 长于 core 的 /12 |
| vrf-office | `10.20.0.1` | `10.0.0.0/8` | backup-core | `10.255.255.1` | 仅聚合路由命中 |
| vrf-office | `192.168.100.7` | `192.168.100.0/24` | backup-core | `192.168.100.1` | 同 /24 顺序裁决 |
| vrf-office | `8.8.8.8` / `192.168.5.5` | — | — | — | 不可达 |
| vrf-dmz | `10.10.2.7` | `10.10.0.0/16` | **backup-peer** | `10.10.0.2` | 顺序相反，结果随之改变 |
| vrf-dmz | `10.10.1.5` | `10.10.1.0/24` | backup-core | `10.10.1.1` | 最长前缀压过顺序 |
| vrf-chain | `10.10.1.5` | `10.10.1.0/24` | **vrf-office** | `10.10.1.254` | 只拿到 office 的本地路由 |
| vrf-chain | `10.10.2.7` / `10.20.0.1` | — | — | — | office 转供的 core/peer 路由**不可见** |

撤回链路（`scripts/demo.sh` 第 6–7 步实测）：

1. 删除 `backup-core` 的 `10.10.0.0/16` → office 查 `10.10.2.7` 立即改走 `backup-peer / 10.10.0.2`；core 的 `10/8` 等其他路由仍有效。
2. 删除关系 `vrf-office → backup-core` → office 查 `10.20.0.1`（依赖 core 的 `10/8`）变为**不可达**；`192.168.100.7`、`10.10.2.7` 改走 peer；本地 `10.10.1.5` 不受影响。
3. （测试覆盖）删除整个 `backup-peer` 域 → 级联从 office/dmz 的导入顺序中摘除，dmz 的同前缀查询改走 core。

---

## 6. 一致性与并发设计

- **不可变快照**：`Snapshot` 为 frozen dataclass，`domains` 包成 `MappingProxyType`；`Domain`/`Route` 同样 frozen，路由元组不可变。每次成功写操作产生 `version+1` 的新快照，旧快照可被在途查询无限期安全持有。
- **共享前缀索引**：每个 `Domain` 在构造时把本地路由表编成按掩码长度分桶的 `PrefixIndex`（`{mask: {network: Route}}`，掩码降序）。入口域的 `DomainIndex` 只是对“本地索引 + 各导入源索引”的引用加导入顺序；多个入口域导入同一源域时引用**同一份** `PrefixIndex`，增设入口域不会复制整张源表。批处理只在一个快照内编译一次入口索引并复用。
- **单查工作量**：一次解析先查本地索引得到本地最长命中下界，再按掩码由长到短探测导入源的分桶表；每条表只做一次 `(ip & mask) → network` 哈希查找，命中即停。因此工作量取决于目的地址实际命中的前缀长度层数（IPv4 至多 33 层）与导入源数，**不随源表条数线性增长**。
- **索引生命周期**：仅改导入关系/顺序时 `Domain.with_sources` 沿用原索引，按新配置裁决；换表/撤路由 `Domain.with_routes` 重建并发布新版本。`DomainIndex` 缓存在所属 `Snapshot` 内，不进入任何全局缓存；被替换的旧索引由仍在用旧快照的在途查询持有，最后一个查询结束、引用释放后即被回收。
- **写串行、读无锁**：`Store.update` 在一把 `threading.Lock` 内基于当前快照构造下一版并替换引用；`snapshot()` 不加锁直接返回引用（CPython 引用赋值原子，且对象不可变）。
- **批内一致**：`POST /lookup/batch` 处理器只取一次 `store.snapshot()`，`resolve_batch` 在该快照内复用同一份入口索引并解析全部目的地址；响应带 `config_version`。在途批次即使期间发生换表/撤路，也按开查版本查完。
- **原子失败**：路由/导入的全部输入校验与“源域是否存在/是否重复/是否自引”等检查都在构造新快照期间完成；任何 `ConfigError` 在赋值前抛出，`self._snapshot` 保持原对象，版本号不递增，旧索引也继续有效。Pydantic 层的格式错误在进处理器前即返回 422。
- **并发实测**：`tests/test_consistency.py` 用 4 读线程 + 2 写线程压测 2 秒并断言同快照重复解析完全一致；`tests/test_shared_index.py` 断言索引共享、复用、版本隔离与可回收；`scripts/concurrency_check.py` 与 `scripts/lookup_bench.py` 对真实/进程内服务做并发与交错试跑，结果见下节。

---

## 7. 实测记录（本次环境真实执行）

### 7.1 自动化测试

命令：`/tmp/venv/bin/python -m pytest -q`（Python 3.11.2 + 上述固定版本）

结果：**51 passed**（覆盖选路规则 9 项、HTTP 批查/文档 12 项、配置管理与原子性 11 项、撤回专项 5 项、一致性/并发 4 项、共享前缀索引 10 项）。

### 7.2 端到端演示（真实 uvicorn + curl）

以 Dockerfile 同款命令启动 `uvicorn app.main:app --host 0.0.0.0 --port 8000`，执行 `bash scripts/demo.sh`，502 行输出存档于 [`docs/demo-transcript.md`](docs/demo-transcript.md)。本次改动后重跑同一脚本，除时间戳外的响应体与存档逐字一致。关键实测：

- 9 地址 office 批查、5 地址 dmz 批查、4 地址 chain 批查的命中/来源/下一跳与第 5 节矩阵逐字一致；
- `DELETE .../routes/10.10.0.0/16` → HTTP 200，`config_version 3`；随后批查 `10.10.2.7` 变为 `backup-peer / 10.10.0.2`；
- `DELETE .../imports/backup-core` → HTTP 200，`config_version 4`，`import_sources: ["backup-peer"]`；随后 `10.20.0.1` 返回 `reachable:false`，`192.168.100.7` 改走 `backup-peer / 192.168.100.2`，本地 `10.10.1.5` 仍为 `vrf-office / 10.10.1.254`；
- 非法前缀 `10.9.9.9/33` → `400 invalid_prefix`；引用不存在源域 → `400 unknown_import_source`（含 `details.missing`）；之后 `GET /api/domains/vrf-office` 显示导入顺序与路由均未变，`/api/health` 版本停留在 4（失败更新不产生新版本）；
- `GET /docs` → 200，标题“园区备份网段共享 · 虚拟路由域导入服务 - Swagger UI”；`GET /` → 302 → `/docs`；`/openapi.json` 列出全部 12 个路径。

### 7.3 并发查路/更新压测

命令：`python3 scripts/concurrency_check.py http://127.0.0.1:8000 6`（本次改动后重跑）

```
[done] read batches=2483 write cycles=156
[done] config versions observed: 5 .. 627（更新期间读请求跨越数百个快照版本）
[done] winner distribution for 10.10.2.7: {'backup-core:10.10.0.254': 594, 'backup-peer:10.10.0.2': 1889}
[done] errors=0 invariant_violations=0
[reset-check] seed matrix restored: True
[result] PASS
```

即：约 2.5k 个批查与 600+ 次写操作并发期间零错误；被频繁改写的争议前缀只出现两种“某一已提交配置下的合法结果”，本地 `/24` 在所有批次中始终不变，`8.8.8.8` 始终不可达——没有跨配置撕裂。（上行为改动后的一次重跑；改动前的存档数字为 `read batches=2433 / write cycles=156 / core:peer=618:1815`，结论一致。）

### 7.4 查找工作量对照与换表/批查交错（`scripts/lookup_bench.py`）

命令：`python /tmp/venv/bin/python scripts/lookup_bench.py`（Python 3.11.2，同依赖版本；下列为一次代表性实测，微基准逐次有波动）

**1) 同一地址、不同源表规模：共享前缀索引 vs 原线性扫描基线**

| 源表路由数 | 索引每次探测层数 | 索引 μs/次 | 线性基线扫描条数/次 | 线性 μs/次 | 加速 |
| --- | --- | --- | --- | --- | --- |
| 1,001 | 1.0 | 23.5 | 1,001 | 768.44 | 33× |
| 10,001 | 1.0 | 14.72 | 10,001 | 8,566.60 | 582× |
| 30,001 | 1.0 | 21.03 | 30,001 | 26,511.24 | 1,260× |

索引侧单查耗时基本恒定（源表 x30 仍约 20μs），线性基线随条数同步增长。

**2) 同一批 500 个目的地址、不同源表规模**

| 源表路由数 | 索引整批 | 线性整批 | 加速 |
| --- | --- | --- | --- |
| 1,001 | 0.0159 s | 0.4503 s | 28× |
| 10,001 | 0.0166 s | 4.1932 s | 252× |
| 30,001 | 0.0149 s | 13.3879 s | 898× |

**3) 64 个入口域共用一张 30,001 条路由的源表**

`distinct_source_index_objects_referenced=1`、`shared_source_index_is_source_index=true`、
`source_routes_referenced_total=1,920,064` 但去重后的路由对象仅 `30,001` 个；
再增设第 65 个入口域并完成 10 次查路共耗时约 `1.9 ms`、净分配 `3,848` 字节——没有复制整张源表。

**4) 换表/撤路与批查交错（进程内，3 秒）**

`read_batches=1453`、`write_cycles=19853`、观察到版本 `1..59557`、
`mismatches=0`（每批两次复算结果完全一致，无跨版本撕裂）、`errors=0`、`final_replay_ok=true`。

### 7.5 Docker 相关验证

- `docker-compose.yml` 已用 PyYAML 解析，服务定义与端口/健康检查字段正确；
- Dockerfile 基础镜像 `python:3.11-slim`、依赖 `fastapi==0.165.2` / `uvicorn[standard]==0.55.0` 与本次实测环境一致（均从 PyPI 安装成功）；
- 在 `/tmp/container-layout/` 复制 `app/` 后，用容器同款 console 命令 `/tmp/venv/bin/uvicorn app.main:app --port 8001` 启动并通过 `/api/health`（uvicorn 会把工作目录加入 `sys.path`）；
- 本沙箱无 Docker 引擎，未实际 `docker compose build/up`；在具备 Docker 的环境执行 `docker compose up --build` 即可获得 `/docs` 演示。

---

## 8. 余项与局限

1. **未在本沙箱实际构建 Docker 镜像**（环境无 docker/podman/daemon）；Dockerfile/compose 已通过等价运行验证与 YAML 校验，目标环境首跑需联网拉取 `python:3.11-slim` 与 pip 依赖。
2. **纯内存存储**：重启容器后回到内置种子（或空库）；配置没有持久化卷。题目未要求持久化；如需保留，可加 SQLite/PostgreSQL 与启动加载，快照机制可平滑替换为持久化版本。
3. **单进程模型**：Compose 未开 `--workers`，所有状态在单进程内一致；若横向多 worker/多副本，需要外置共享存储或 sticky 会话，否则各进程快照独立。
4. **无鉴权/审计**：接口面向可信园区内网演示；生产使用应加认证、授权、TLS 与操作审计（uvicorn 仅输出访问日志）。
5. **路由能力边界**：仅静态 IPv4 CIDR + 单下一跳，不支持 IPv6、ECMP 多下一跳、路由属性/度量、BGP/OSPF 等动态协议；目的地址按严格 IPv4 字面量校验。
6. **批量上限**：单批最多 1000 个目的、导入源最多 64 个、单域批量路由最多 500 条（可按需要调整 `schemas.py` 中的边界）。
7. 测试中的并发压测为进程内/本机 HTTP 量级；`lookup_bench.py` 只是单机微基准（对比索引与线性扫描，非服务端 QPS/延迟分位），未做长稳；后续可加 `locust` 或 `pytest-benchmark`。索引常驻内存，其占用约为源表路由数的 1–2 倍指针开销（本基准 30k 路由索引构建 <0.2 s）。

---

## 9. 复现实验的命令清单

```bash
# 1) 测试
python -m pytest -q

# 2) 本地起服务（或 docker compose up --build）
uvicorn app.main:app --host 0.0.0.0 --port 8000

# 3) 端到端演示（输出归档于 docs/demo-transcript.md）
BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh

# 4) 并发一致性压测
python scripts/concurrency_check.py http://127.0.0.1:8000 6

# 5) 查找工作量对照 + 多入口共用源表 + 换表/批查交错
python scripts/lookup_bench.py

# 6) 浏览器交互演示
#    http://localhost:8000/docs
```
