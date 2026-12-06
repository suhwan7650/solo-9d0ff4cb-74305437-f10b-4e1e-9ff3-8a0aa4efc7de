# 实测记录：端到端演示与并发一致性压测

本文件存档对**真实运行的 uvicorn 服务**执行的命令输出，最近一次为共享前缀索引改动后
于 2026-12-06 重跑（除时间戳外响应体与改动前存档逐字一致）。
服务以 Dockerfile 同款入口启动：`python -m uvicorn app.main:app --host 0.0.0.0 --port 8000`
（Python 3.11.2 + FastAPI 0.165.2 + Pydantic 2.14.4 + uvicorn 0.55.0）。
响应内容为程序真实输出，仅对并发压测中一行超长版本号列表做了摘要。

> 查找工作量对照（索引 vs 线性基线、多入口共用源表、换表/批查交错）由
> `scripts/lookup_bench.py` 产出，结果汇总于 README 第 7.4 节。

## 1. 端到端演示：`BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh`

- 退出码：`0`
- 15 个 HTTP 请求状态：健康检查/重置/列表/3 个跨域批查/撤路由/撤后批查/撤关系/撤后批查/健康/2 个错误更新/域核对/单查，全部符合预期（业务请求 200，两个故意错误更新 400）。

```text
园区备份网段共享 · 虚拟路由域导入服务 —— 端到端演示
目标服务: http://127.0.0.1:8000
UTC 2026-12-06 00:53:15

======================================================================
== 0. 等待 /api/health 就绪
======================================================================
[HTTP 200] GET /api/health
{
  "status": "ok",
  "service": "vrf-backup-segment-sharing",
  "version": "1.0.0",
  "config_version": 1
}

======================================================================
== 1. 重置为内置演示配置（保证每次演示起点一致）
======================================================================
[HTTP 200] POST /api/admin/reset
{
  "reset": true,
  "config_version": 2,
  "domains": [
    "backup-core",
    "backup-peer",
    "vrf-chain",
    "vrf-dmz",
    "vrf-office"
  ]
}

======================================================================
== 2. 录入结果总览：5 个虚拟路由域、各自本地路由数与导入顺序
======================================================================
[HTTP 200] GET /api/domains
{
  "count": 5,
  "config_version": 2,
  "domains": [
    {
      "name": "backup-core",
      "description": "园区备份网段主源域：持有共享备份路由的本地表",
      "route_count": 5,
      "import_sources": []
    },
    {
      "name": "backup-peer",
      "description": "园区备份第二源域：与主源域存在同前缀重叠",
      "route_count": 3,
      "import_sources": []
    },
    {
      "name": "vrf-chain",
      "description": "链式虚拟路由域：仅导入 vrf-office 的本地路由（不接收其转供项）",
      "route_count": 1,
      "import_sources": [
        "vrf-office"
      ]
    },
    {
      "name": "vrf-dmz",
      "description": "DMZ 虚拟路由域：无本地路由，按 peer -> core 的相反顺序导入",
      "route_count": 0,
      "import_sources": [
        "backup-peer",
        "backup-core"
      ]
    },
    {
      "name": "vrf-office",
      "description": "办公虚拟路由域：本地优先，其次按 core -> peer 顺序导入备份域",
      "route_count": 1,
      "import_sources": [
        "backup-core",
        "backup-peer"
      ]
    }
  ]
}

======================================================================
== 3. 跨域批查 vrf-office（9 个目的地址，整批同一配置快照）
======================================================================
[HTTP 200] POST /api/lookup/batch
{
  "domain": "vrf-office",
  "config_version": 2,
  "count": 9,
  "results": [
    {
      "destination": "10.10.1.5",
      "reachable": true,
      "prefix": "10.10.1.0/24",
      "prefix_length": 24,
      "source_domain": "vrf-office",
      "origin": "local",
      "next_hop": "10.10.1.254",
      "reason": null
    },
    {
      "destination": "10.10.2.7",
      "reachable": true,
      "prefix": "10.10.0.0/16",
      "prefix_length": 16,
      "source_domain": "backup-core",
      "origin": "imported",
      "next_hop": "10.10.0.254",
      "reason": null
    },
    {
      "destination": "10.10.9.9",
      "reachable": true,
      "prefix": "10.10.0.0/16",
      "prefix_length": 16,
      "source_domain": "backup-core",
      "origin": "imported",
      "next_hop": "10.10.0.254",
      "reason": null
    },
    {
      "destination": "10.20.0.1",
      "reachable": true,
      "prefix": "10.0.0.0/8",
      "prefix_length": 8,
      "source_domain": "backup-core",
      "origin": "imported",
      "next_hop": "10.255.255.1",
      "reason": null
    },
    {
      "destination": "172.20.1.1",
      "reachable": true,
      "prefix": "172.16.0.0/12",
      "prefix_length": 12,
      "source_domain": "backup-core",
      "origin": "imported",
      "next_hop": "172.16.0.1",
      "reason": null
    },
    {
      "destination": "172.31.5.5",
      "reachable": true,
      "prefix": "172.31.0.0/16",
      "prefix_length": 16,
      "source_domain": "backup-peer",
      "origin": "imported",
      "next_hop": "172.31.0.1",
      "reason": null
    },
    {
      "destination": "192.168.100.7",
      "reachable": true,
      "prefix": "192.168.100.0/24",
      "prefix_length": 24,
      "source_domain": "backup-core",
      "origin": "imported",
      "next_hop": "192.168.100.1",
      "reason": null
    },
    {
      "destination": "192.168.5.5",
      "reachable": false,
      "prefix": null,
      "prefix_length": null,
      "source_domain": null,
      "origin": null,
      "next_hop": null,
      "reason": "no matching prefix in local or imported source routes"
    },
    {
      "destination": "8.8.8.8",
      "reachable": false,
      "prefix": null,
      "prefix_length": null,
      "source_domain": null,
      "origin": null,
      "next_hop": null,
      "reason": "no matching prefix in local or imported source routes"
    }
  ]
}

======================================================================
== 4. 跨域批查 vrf-dmz（导入顺序与 office 相反：peer 在前）
======================================================================
[HTTP 200] POST /api/lookup/batch
{
  "domain": "vrf-dmz",
  "config_version": 2,
  "count": 5,
  "results": [
    {
      "destination": "10.10.2.7",
      "reachable": true,
      "prefix": "10.10.0.0/16",
      "prefix_length": 16,
      "source_domain": "backup-peer",
      "origin": "imported",
      "next_hop": "10.10.0.2",
      "reason": null
    },
    {
      "destination": "192.168.100.7",
      "reachable": true,
      "prefix": "192.168.100.0/24",
      "prefix_length": 24,
      "source_domain": "backup-peer",
      "origin": "imported",
      "next_hop": "192.168.100.2",
      "reason": null
    },
    {
      "destination": "10.10.1.5",
      "reachable": true,
      "prefix": "10.10.1.0/24",
      "prefix_length": 24,
      "source_domain": "backup-core",
      "origin": "imported",
      "next_hop": "10.10.1.1",
      "reason": null
    },
    {
      "destination": "172.31.5.5",
      "reachable": true,
      "prefix": "172.31.0.0/16",
      "prefix_length": 16,
      "source_domain": "backup-peer",
      "origin": "imported",
      "next_hop": "172.31.0.1",
      "reason": null
    },
    {
      "destination": "10.20.0.1",
      "reachable": true,
      "prefix": "10.0.0.0/8",
      "prefix_length": 8,
      "source_domain": "backup-core",
      "origin": "imported",
      "next_hop": "10.255.255.1",
      "reason": null
    }
  ]
}

======================================================================
== 5. 跨域批查 vrf-chain（只导入 vrf-office 的本地路由，禁止级联转供）
======================================================================
[HTTP 200] POST /api/lookup/batch
{
  "domain": "vrf-chain",
  "config_version": 2,
  "count": 4,
  "results": [
    {
      "destination": "10.10.1.5",
      "reachable": true,
      "prefix": "10.10.1.0/24",
      "prefix_length": 24,
      "source_domain": "vrf-office",
      "origin": "imported",
      "next_hop": "10.10.1.254",
      "reason": null
    },
    {
      "destination": "10.10.2.7",
      "reachable": false,
      "prefix": null,
      "prefix_length": null,
      "source_domain": null,
      "origin": null,
      "next_hop": null,
      "reason": "no matching prefix in local or imported source routes"
    },
    {
      "destination": "10.20.0.1",
      "reachable": false,
      "prefix": null,
      "prefix_length": null,
      "source_domain": null,
      "origin": null,
      "next_hop": null,
      "reason": "no matching prefix in local or imported source routes"
    },
    {
      "destination": "192.0.2.5",
      "reachable": true,
      "prefix": "192.0.2.0/24",
      "prefix_length": 24,
      "source_domain": "vrf-chain",
      "origin": "local",
      "next_hop": "192.0.2.1",
      "reason": null
    }
  ]
}

======================================================================
== 6. 撤回源路由：删除 backup-core 的 10.10.0.0/16
======================================================================
[HTTP 200] DELETE /api/domains/backup-core/routes/10.10.0.0/16
{
  "deleted": {
    "prefix": "10.10.0.0/16",
    "prefix_length": 16,
    "next_hop": "10.10.0.254"
  },
  "domain": "backup-core",
  "config_version": 3
}

-- 撤回后重新批查 vrf-office（同 /16 改走 backup-peer）--
[HTTP 200] POST /api/lookup/batch
{
  "domain": "vrf-office",
  "config_version": 3,
  "count": 4,
  "results": [
    {
      "destination": "10.10.2.7",
      "reachable": true,
      "prefix": "10.10.0.0/16",
      "prefix_length": 16,
      "source_domain": "backup-peer",
      "origin": "imported",
      "next_hop": "10.10.0.2",
      "reason": null
    },
    {
      "destination": "10.10.9.9",
      "reachable": true,
      "prefix": "10.10.0.0/16",
      "prefix_length": 16,
      "source_domain": "backup-peer",
      "origin": "imported",
      "next_hop": "10.10.0.2",
      "reason": null
    },
    {
      "destination": "10.20.0.1",
      "reachable": true,
      "prefix": "10.0.0.0/8",
      "prefix_length": 8,
      "source_domain": "backup-core",
      "origin": "imported",
      "next_hop": "10.255.255.1",
      "reason": null
    },
    {
      "destination": "10.10.1.5",
      "reachable": true,
      "prefix": "10.10.1.0/24",
      "prefix_length": 24,
      "source_domain": "vrf-office",
      "origin": "local",
      "next_hop": "10.10.1.254",
      "reason": null
    }
  ]
}

======================================================================
== 7. 撤回导入关系：删除 vrf-office -> backup-core
======================================================================
[HTTP 200] DELETE /api/domains/vrf-office/imports/backup-core
{
  "domain": "vrf-office",
  "removed_source": "backup-core",
  "config_version": 4,
  "import_sources": [
    "backup-peer"
  ]
}

-- 撤回后重新批查 vrf-office（core 的 /8 消失=>不可达；重叠 /24 改走 peer）--
[HTTP 200] POST /api/lookup/batch
{
  "domain": "vrf-office",
  "config_version": 4,
  "count": 5,
  "results": [
    {
      "destination": "10.20.0.1",
      "reachable": false,
      "prefix": null,
      "prefix_length": null,
      "source_domain": null,
      "origin": null,
      "next_hop": null,
      "reason": "no matching prefix in local or imported source routes"
    },
    {
      "destination": "192.168.100.7",
      "reachable": true,
      "prefix": "192.168.100.0/24",
      "prefix_length": 24,
      "source_domain": "backup-peer",
      "origin": "imported",
      "next_hop": "192.168.100.2",
      "reason": null
    },
    {
      "destination": "10.10.2.7",
      "reachable": true,
      "prefix": "10.10.0.0/16",
      "prefix_length": 16,
      "source_domain": "backup-peer",
      "origin": "imported",
      "next_hop": "10.10.0.2",
      "reason": null
    },
    {
      "destination": "10.10.1.5",
      "reachable": true,
      "prefix": "10.10.1.0/24",
      "prefix_length": 24,
      "source_domain": "vrf-office",
      "origin": "local",
      "next_hop": "10.10.1.254",
      "reason": null
    },
    {
      "destination": "8.8.8.8",
      "reachable": false,
      "prefix": null,
      "prefix_length": null,
      "source_domain": null,
      "origin": null,
      "next_hop": null,
      "reason": "no matching prefix in local or imported source routes"
    }
  ]
}

======================================================================
== 8. 错误更新被拒绝，原配置保留（版本号不变）
======================================================================
[HTTP 200] GET /api/health
{
  "status": "ok",
  "service": "vrf-backup-segment-sharing",
  "version": "1.0.0",
  "config_version": 4
}

-- 8a. 非法前缀更新（应 400，路由表不变）--
[HTTP 400] PUT /api/domains/backup-core/routes
{
  "error": {
    "code": "invalid_prefix",
    "message": "非法 IPv4 前缀: '10.9.9.9/33'（应为 CIDR，例如 10.0.0.0/16）",
    "details": null
  }
}

-- 8b. 导入顺序引用不存在的源域（应 400，导入顺序不变）--
[HTTP 400] PUT /api/domains/vrf-office/imports
{
  "error": {
    "code": "unknown_import_source",
    "message": "以下导入源域尚未录入（请先创建该域及其本地路由）: typo-source",
    "details": {
      "missing": [
        "typo-source"
      ]
    }
  }
}

-- 8c. 核对 vrf-office 当前导入顺序仍为 [backup-peer]（第 7 步后的状态）--
[HTTP 200] GET /api/domains/vrf-office
{
  "name": "vrf-office",
  "description": "办公虚拟路由域：本地优先，其次按 core -> peer 顺序导入备份域",
  "route_count": 1,
  "import_sources": [
    "backup-peer"
  ],
  "routes": [
    {
      "prefix": "10.10.1.0/24",
      "prefix_length": 24,
      "next_hop": "10.10.1.254"
    }
  ]
}

======================================================================
== 9. 单地址查路（/docs 里也可直接 Try it out）
======================================================================
[HTTP 200] GET /api/domains/vrf-dmz/lookup?ip=10.10.2.7
{
  "destination": "10.10.2.7",
  "reachable": true,
  "prefix": "10.10.0.0/16",
  "prefix_length": 16,
  "source_domain": "backup-peer",
  "origin": "imported",
  "next_hop": "10.10.0.2",
  "reason": null
}

演示完成。可在浏览器打开 http://127.0.0.1:8000/docs 交互操作。
```

## 2. 并发查路 + 更新压测：`python scripts/concurrency_check.py http://127.0.0.1:8000 6`

> 共享前缀索引改动后的重跑（5 秒）：`read batches=2030 write cycles=127`，
> 胜出分布 `{'backup-core:10.10.0.254': 516, 'backup-peer:10.10.0.2': 1514}`，
> `errors=0 invariant_violations=0`、`seed matrix restored: True`、`PASS`。
> 下面是改动前同脚本 6 秒的结果，结论相同。

4 个读线程持续批查 `vrf-office`，1 个写线程循环“恢复/删除 `backup-core` 的 10.10.0.0/16 + 切换导入顺序”，持续 6 秒。

```text
[start] http://127.0.0.1:8000 health={'status': 'ok', 'service': 'vrf-backup-segment-sharing', 'version': '1.0.0', 'config_version': 4}
[done] read batches=2433 write cycles=156
[done] config versions observed: 5 .. 627（读请求跨越数百个连续配置版本；原始列表含 300+ 版本号）
[done] winner distribution for 10.10.2.7: {'backup-core:10.10.0.254': 618, 'backup-peer:10.10.0.2': 1815}
[done] errors=0 invariant_violations=0
[reset-check] seed matrix restored: True
[result] PASS
```

结论：`errors=0`、`invariant_violations=0`、最终重置后种子矩阵复核 `PASS`。
被并发改写的争议前缀 `10.10.2.7` 的胜出者只有两种合法状态：
`backup-core:10.10.0.254`（618 次）与 `backup-peer:10.10.0.2`（1815 次），
未出现任何跨配置的撕裂结果；本地路由 `10.10.1.5 -> vrf-office/10.10.1.254` 在 2433 个批次中恒定。

## 3. 自动化测试

`python -m pytest -q` → **51 passed**（改动前 41 项 + 共享前缀索引 10 项；详见仓库 `tests/` 与 README 第 7 节）。

## 4. 在 Docker Compose 环境复现

```bash
docker compose up --build
# 另开终端：
BASE_URL=http://localhost:8000 bash scripts/demo.sh
python scripts/concurrency_check.py http://localhost:8000 6
python scripts/lookup_bench.py      # 查找工作量对照 + 换表/批查交错
# 浏览器打开 http://localhost:8000/docs
```
