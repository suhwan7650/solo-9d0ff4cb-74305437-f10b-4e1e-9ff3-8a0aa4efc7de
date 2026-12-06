"""共享前缀索引：多入口共用源表、只改导入关系/顺序沿用索引、版本隔离与回收。

覆盖需求中的性能与生命周期要点：
- 多个入口域导入同一源表时只共享一份源域前缀索引，不复制整张源表；
- 新增入口域只为它编译入口索引，沿用已有源表索引；
- 仅改导入关系/顺序不重建索引，按新配置裁决；
- 换表/撤路产生新版本，新查询用新版本，在途批次按开查版本，失败更新按原版本；
- 被替换的索引由在途查询持有，最后一笔查询结束即可回收。
"""

from __future__ import annotations

import gc
import random
import weakref

from app.core import (
    ConfigError,
    Domain,
    Route,
    Store,
    collect_candidates,
    make_snapshot,
    resolve_batch,
    resolve_one,
    select_best,
)
from app.seed import DEMO_BATCH_OFFICE, build_seed_snapshot


def test_ingress_domains_share_one_source_index():
    snap = build_seed_snapshot()
    office = snap.plan("vrf-office")
    dmz = snap.plan("vrf-dmz")

    office_by_name = {s.name: s.index for s in office.imported}
    dmz_by_name = {s.name: s.index for s in dmz.imported}

    # 同一源域索引对象被多个入口域复用（office 与 dmz 导入顺序相反）
    assert office_by_name["backup-core"] is dmz_by_name["backup-core"]
    assert office_by_name["backup-peer"] is dmz_by_name["backup-peer"]
    assert [s.name for s in office.imported] == ["backup-core", "backup-peer"]
    assert [s.name for s in dmz.imported] == ["backup-peer", "backup-core"]
    # 它就是源域自己的本地索引，入口域没有复制整张源表
    assert office_by_name["backup-core"] is snap.domains["backup-core"].index

    # 新增入口域：只为它编译入口索引，沿用已有源表索引
    store = Store(snap)
    store.create_domain("vrf-extra")
    store.set_imports("vrf-extra", ["backup-core", "backup-peer"])
    extra = store.snapshot().plan("vrf-extra")
    assert extra.imported[0].index is snap.domains["backup-core"].index
    assert extra.imported[1].index is snap.domains["backup-peer"].index


def test_reorder_imports_reuses_index_and_new_config_decides():
    store = Store(build_seed_snapshot())
    core_idx = store.snapshot().domains["backup-core"].index
    office_idx = store.snapshot().domains["vrf-office"].index

    store.set_imports("vrf-office", ["backup-peer", "backup-core"])
    snap2 = store.snapshot()
    # 只改导入顺序：源表与入口本地表都没有重建索引
    assert snap2.domains["backup-core"].index is core_idx
    assert snap2.domains["vrf-office"].index is office_idx
    # 按新顺序裁决
    assert resolve_one(snap2, "vrf-office", "10.10.2.7").source_domain == "backup-peer"

    store.remove_import("vrf-office", "backup-peer")
    snap3 = store.snapshot()
    assert snap3.domains["backup-core"].index is core_idx
    assert resolve_one(snap3, "vrf-office", "10.10.2.7").source_domain == "backup-core"


def test_route_table_change_produces_new_version_index():
    store = Store(build_seed_snapshot())
    old_snap = store.snapshot()
    old_core_idx = old_snap.domains["backup-core"].index

    store.upsert_route("backup-core", "10.10.0.0/16", "10.10.0.99")
    new_snap = store.snapshot()
    new_core_idx = new_snap.domains["backup-core"].index
    assert new_core_idx is not old_core_idx

    # 旧版本仍按旧索引查询，新版本用新索引
    assert resolve_batch(old_snap, "vrf-office", ["10.10.2.7"])[0].next_hop == "10.10.0.254"
    assert resolve_batch(new_snap, "vrf-office", ["10.10.2.7"])[0].next_hop == "10.10.0.99"


def test_in_flight_batch_uses_version_it_started_with():
    store = Store(build_seed_snapshot())
    started = store.snapshot()

    # 开查后发生撤路与换表
    store.delete_route("backup-core", "10.10.0.0/16")
    store.upsert_route("backup-peer", "10.10.0.0/16", "10.10.0.77")

    # 在途批次仍按开查版本：core 的 /16 仍存在
    in_flight = {
        o.destination: o
        for o in resolve_batch(started, "vrf-office", DEMO_BATCH_OFFICE)
    }
    assert in_flight["10.10.2.7"].source_domain == "backup-core"
    assert in_flight["10.10.2.7"].next_hop == "10.10.0.254"

    # 新查询用新版本：core /16 已撤，走 peer 的新下一跳
    fresh = resolve_batch(store.snapshot(), "vrf-office", ["10.10.2.7"])[0]
    assert fresh.source_domain == "backup-peer"
    assert fresh.next_hop == "10.10.0.77"


def test_failed_update_keeps_old_version_and_old_index():
    store = Store(build_seed_snapshot())
    snap = store.snapshot()
    core_idx = snap.domains["backup-core"].index

    try:
        store.upsert_route("backup-core", "10.9.9.9/33", "10.0.0.1")
    except ConfigError:
        pass
    try:
        store.set_imports("vrf-office", ["backup-core", "ghost"])
    except ConfigError:
        pass

    after = store.snapshot()
    assert after.version == snap.version
    assert after is snap
    assert after.domains["backup-core"].index is core_idx
    assert resolve_one(after, "vrf-office", "10.10.2.7").source_domain == "backup-core"


def test_replaced_index_outlives_in_flight_use_then_is_collectable():
    store = Store(build_seed_snapshot())
    held = store.snapshot()
    plan = held.plan("vrf-office")
    idx_ref = weakref.ref(plan.local)
    domain_ref = weakref.ref(held.domains["vrf-office"])

    # 换表：当前快照换掉 vrf-office，但旧快照仍持有旧索引
    store.upsert_route("vrf-office", "10.10.1.0/24", "10.10.1.99")
    assert domain_ref() is held.domains["vrf-office"]  # 在途查询还能用旧版本
    assert resolve_one(held, "vrf-office", "10.10.1.5").next_hop == "10.10.1.254"

    # 最后一笔使用旧版本的查询结束、旧快照释放后，旧索引可被回收
    del held, plan
    gc.collect()
    assert domain_ref() is None
    assert idx_ref() is None


def test_replaced_index_survives_while_an_in_flight_batch_holds_snapshot():
    store = Store(build_seed_snapshot())
    held = store.snapshot()
    plan = held.plan("vrf-office")
    idx_ref = weakref.ref(plan.local)

    store.upsert_route("vrf-office", "10.10.1.0/24", "10.10.1.99")
    gc.collect()
    # 写入方已推进到新版本，但在途批次仍持有旧快照，旧索引不得提前回收
    assert idx_ref() is not None
    assert resolve_one(held, "vrf-office", "10.10.1.5").next_hop == "10.10.1.254"


def test_replaced_index_is_reclaimed_after_last_in_flight_batch():
    store = Store(build_seed_snapshot())
    held = store.snapshot()
    held_plan = held.plan("vrf-office")
    idx_ref = weakref.ref(held_plan.local)

    store.upsert_route("vrf-office", "10.10.1.0/24", "10.10.1.99")
    batch = resolve_batch(held, "vrf-office", DEMO_BATCH_OFFICE)
    assert batch[0].next_hop == "10.10.1.254"  # 旧版本结果
    del batch
    gc.collect()
    assert idx_ref() is not None  # held 仍在

    del held, held_plan
    gc.collect()
    assert idx_ref() is None  # 最后一笔结束，旧索引回收


def _probe_count(table_size: int) -> int:
    """构造含 table_size 条 /24 的源表，统计单地址查找的索引探测次数。"""
    routes = tuple(
        Route.create(f"10.{i // 256}.{i % 256}.0/24", "10.0.0.9")
        for i in range(table_size)
    ) + (Route.create("192.168.77.0/24", "192.168.77.1"),)
    snap = make_snapshot(
        1,
        {
            "big-source": Domain(name="big-source", routes=routes),
            "ingress": Domain(name="ingress", sources=("big-source",)),
        },
    )
    stats: dict[str, int] = {}
    resolve_one(snap, "ingress", "192.168.77.7", stats=stats)
    return stats.get("probes", 0)


def test_single_lookup_work_does_not_grow_with_source_table():
    small = _probe_count(16)
    large = _probe_count(4096)
    assert small == large, (small, large)
    # 只探测实际出现的前缀长度层（此处源表只有 /24，且在最长层直接命中），
    # 不逐条扫描全表，因此探测次数与表大小（16 vs 4096）无关且是个小常数。
    assert small <= 2, small


def test_indexed_lookup_matches_linear_baseline_on_random_tables():
    rng = random.Random(20241206)
    for _ in range(20):
        source_routes = [
            _random_route(rng, "10.9.9.9") for _ in range(rng.randint(1, 200))
        ]
        local_routes = [
            _random_route(rng, "10.8.8.8") for _ in range(rng.randint(0, 50))
        ]
        snap = make_snapshot(
            1,
            {
                "src": Domain(name="src", routes=tuple(source_routes)),
                "ingress": Domain(
                    name="ingress",
                    routes=tuple(local_routes),
                    sources=("src",),
                ),
            },
        )
        baseline = collect_candidates(snap, "ingress")
        plan = snap.plan("ingress")
        for _ in range(200):
            ip_int = rng.getrandbits(32)
            expected = select_best(baseline, ip_int)
            actual = plan.lookup(ip_int)
            assert expected == actual, (ip_int, expected, actual)


def _random_route(rng: random.Random, next_hop: str) -> Route:
    length = rng.choice([8, 12, 16, 20, 24, 28, 32])
    network = rng.getrandbits(32) & (0xFFFFFFFF << (32 - length))
    return Route(
        prefix=(
            f"{network >> 24 & 255}.{network >> 16 & 255}."
            f"{network >> 8 & 255}.{network & 255}/{length}"
        ),
        network=network,
        mask=length,
        next_hop=next_hop,
    )
