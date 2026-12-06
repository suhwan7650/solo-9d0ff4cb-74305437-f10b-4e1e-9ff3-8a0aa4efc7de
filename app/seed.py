"""园区备份网段共享演示种子数据。

场景拓扑（全部为文档示例地址）::

    backup-core  园区备份主源域（本地持有聚合 /8、备份楼 /16、更细 /24 等）
    backup-peer  第二备份源域（与 core 存在同前缀重叠，用于导入顺序裁决）
    vrf-office   办公虚拟路由域：本地有一条 /24，导入顺序 [core, peer]
    vrf-dmz      DMZ 虚拟路由域：无本地路由，导入顺序 [peer, core]（顺序相反）
    vrf-chain    链式域：只导入 vrf-office 的*本地*路由，验证导入不二次转供
"""

from __future__ import annotations

from .core import Domain, Route, Snapshot, make_snapshot


def _route(prefix: str, next_hop: str) -> Route:
    return Route.create(prefix, next_hop)


def build_seed_domains() -> dict[str, Domain]:
    backup_core = Domain(
        name="backup-core",
        description="园区备份网段主源域：持有共享备份路由的本地表",
        routes=(
            _route("10.0.0.0/8", "10.255.255.1"),
            _route("10.10.0.0/16", "10.10.0.254"),
            _route("10.10.1.0/24", "10.10.1.1"),
            _route("172.16.0.0/12", "172.16.0.1"),
            _route("192.168.100.0/24", "192.168.100.1"),
        ),
        sources=(),
    )

    backup_peer = Domain(
        name="backup-peer",
        description="园区备份第二源域：与主源域存在同前缀重叠",
        routes=(
            _route("10.10.0.0/16", "10.10.0.2"),
            _route("172.31.0.0/16", "172.31.0.1"),
            _route("192.168.100.0/24", "192.168.100.2"),
        ),
        sources=(),
    )

    vrf_office = Domain(
        name="vrf-office",
        description="办公虚拟路由域：本地优先，其次按 core -> peer 顺序导入备份域",
        routes=(_route("10.10.1.0/24", "10.10.1.254"),),
        sources=("backup-core", "backup-peer"),
    )

    vrf_dmz = Domain(
        name="vrf-dmz",
        description="DMZ 虚拟路由域：无本地路由，按 peer -> core 的相反顺序导入",
        routes=(),
        sources=("backup-peer", "backup-core"),
    )

    vrf_chain = Domain(
        name="vrf-chain",
        description="链式虚拟路由域：仅导入 vrf-office 的本地路由（不接收其转供项）",
        routes=(_route("192.0.2.0/24", "192.0.2.1"),),
        sources=("vrf-office",),
    )

    return {
        d.name: d
        for d in (backup_core, backup_peer, vrf_office, vrf_dmz, vrf_chain)
    }


def build_seed_snapshot(version: int = 1) -> Snapshot:
    return make_snapshot(version, build_seed_domains())


# 演示批查用的目的地址矩阵（与 README 中的预期结果一致）
DEMO_BATCH_OFFICE = [
    "10.10.1.5",      # 同 /24：本地 vrf-office 胜过 core 导入
    "10.10.2.7",      # 同 /16 重叠：core 顺序在前 -> core
    "10.10.9.9",      # 同上
    "10.20.0.1",      # 仅 core 的 10/8 聚合命中
    "172.20.1.1",     # core 的 172.16/12 命中
    "172.31.5.5",     # peer 的 /16 比 core 的 /12 更长 -> peer
    "192.168.100.7",  # 同 /24 重叠：core 顺序在前 -> core
    "192.168.5.5",    # 无匹配 -> 不可达
    "8.8.8.8",        # 无匹配 -> 不可达
]

DEMO_BATCH_DMZ = [
    "10.10.2.7",      # 顺序相反：peer 的同 /16 胜出
    "192.168.100.7",  # peer 的同 /24 胜出
    "10.10.1.5",      # core 独有的 /24 最长匹配
    "172.31.5.5",     # peer /16
    "10.20.0.1",      # core /8（core 虽是第二源，但是唯一候选）
]

DEMO_BATCH_CHAIN = [
    "10.10.1.5",      # vrf-office 本地 /24 -> 来源域 vrf-office
    "10.10.2.7",      # office 自 core/peer 导入的 /16 不转供 -> 不可达
    "10.20.0.1",      # 同上：core /8 不转供 -> 不可达
    "192.0.2.5",      # chain 自身本地 /24
]
