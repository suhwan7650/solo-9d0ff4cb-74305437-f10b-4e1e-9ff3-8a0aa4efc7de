"""选路引擎规则单测：最长前缀、同前缀本地优先、导入顺序、禁止级联。"""

from __future__ import annotations

from app.core import ConfigError, Store, resolve_batch, resolve_one
from app.seed import (
    DEMO_BATCH_CHAIN,
    DEMO_BATCH_DMZ,
    DEMO_BATCH_OFFICE,
    build_seed_snapshot,
)


def test_seed_office_full_matrix():
    snap = build_seed_snapshot()
    body = {
        o.destination: o
        for o in resolve_batch(snap, "vrf-office", DEMO_BATCH_OFFICE)
    }

    cases = {
        "10.10.1.5": ("10.10.1.0/24", "vrf-office", "local", "10.10.1.254"),
        "10.10.2.7": ("10.10.0.0/16", "backup-core", "imported", "10.10.0.254"),
        "10.10.9.9": ("10.10.0.0/16", "backup-core", "imported", "10.10.0.254"),
        "10.20.0.1": ("10.0.0.0/8", "backup-core", "imported", "10.255.255.1"),
        "172.20.1.1": ("172.16.0.0/12", "backup-core", "imported", "172.16.0.1"),
        "172.31.5.5": ("172.31.0.0/16", "backup-peer", "imported", "172.31.0.1"),
        "192.168.100.7": (
            "192.168.100.0/24",
            "backup-core",
            "imported",
            "192.168.100.1",
        ),
    }
    for ip, (prefix, source, origin, nh) in cases.items():
        outcome = body[ip]
        assert outcome.reachable is True, ip
        assert outcome.prefix == prefix, (ip, outcome.prefix)
        assert outcome.source_domain == source, (ip, outcome.source_domain)
        assert outcome.origin == origin, (ip, outcome.origin)
        assert outcome.next_hop == nh, (ip, outcome.next_hop)

    for unreachable_ip in ("192.168.5.5", "8.8.8.8"):
        outcome = body[unreachable_ip]
        assert outcome.reachable is False
        assert outcome.prefix is None and outcome.next_hop is None
        assert outcome.reason


def test_seed_dmz_reversed_import_order():
    snap = build_seed_snapshot()
    body = {o.destination: o for o in resolve_batch(snap, "vrf-dmz", DEMO_BATCH_DMZ)}

    assert body["10.10.2.7"].source_domain == "backup-peer"
    assert body["10.10.2.7"].next_hop == "10.10.0.2"
    assert body["192.168.100.7"].source_domain == "backup-peer"
    assert body["192.168.100.7"].next_hop == "192.168.100.2"
    # 最长前缀优先于导入顺序：core 独有的 /24 胜过两个 /16
    assert body["10.10.1.5"].prefix == "10.10.1.0/24"
    assert body["10.10.1.5"].source_domain == "backup-core"
    assert body["172.31.5.5"].source_domain == "backup-peer"
    assert body["10.20.0.1"].source_domain == "backup-core"


def test_seed_chain_has_no_transitive_import():
    snap = build_seed_snapshot()
    body = {o.destination: o for o in resolve_batch(snap, "vrf-chain", DEMO_BATCH_CHAIN)}

    # vrf-office 的本地 /24 可以被 chain 导入
    assert body["10.10.1.5"].reachable is True
    assert body["10.10.1.5"].source_domain == "vrf-office"
    assert body["10.10.1.5"].origin == "imported"
    assert body["10.10.1.5"].next_hop == "10.10.1.254"
    # office 从 core/peer 导入的路由不得再转供
    assert body["10.10.2.7"].reachable is False
    assert body["10.20.0.1"].reachable is False
    # chain 自己的本地路由正常
    assert body["192.0.2.5"].prefix == "192.0.2.0/24"
    assert body["192.0.2.5"].source_domain == "vrf-chain"
    assert body["192.0.2.5"].origin == "local"


def test_same_prefix_local_then_import_order_then_reorder():
    store = Store()
    store.create_domain("src-a")
    store.upsert_route("src-a", "10.0.0.0/16", "10.0.0.1")
    store.create_domain("src-b")
    store.upsert_route("src-b", "10.0.0.0/16", "10.0.0.2")
    store.create_domain("ingress")
    store.upsert_route("ingress", "10.0.0.0/16", "10.0.0.9")
    store.set_imports("ingress", ["src-a", "src-b"])

    outcome = resolve_one(store.snapshot(), "ingress", "10.0.0.5")
    assert outcome.origin == "local"
    assert outcome.source_domain == "ingress"
    assert outcome.next_hop == "10.0.0.9"

    store.delete_route("ingress", "10.0.0.0/16")
    outcome = resolve_one(store.snapshot(), "ingress", "10.0.0.5")
    assert outcome.source_domain == "src-a"
    assert outcome.next_hop == "10.0.0.1"

    store.set_imports("ingress", ["src-b", "src-a"])
    outcome = resolve_one(store.snapshot(), "ingress", "10.0.0.5")
    assert outcome.source_domain == "src-b"
    assert outcome.next_hop == "10.0.0.2"


def test_longest_prefix_beats_tie_order():
    store = Store()
    store.create_domain("core")
    store.upsert_route("core", "172.16.0.0/12", "172.16.0.1")
    store.upsert_route("core", "172.31.0.0/16", "172.31.0.1")
    store.create_domain("peer")
    store.upsert_route("peer", "172.31.0.0/16", "172.31.0.2")
    store.create_domain("vrf")
    store.set_imports("vrf", ["core", "peer"])

    # 同 /16：core 顺序在前 -> core 的 /16（而非 peer）
    outcome = resolve_one(store.snapshot(), "vrf", "172.31.9.9")
    assert outcome.prefix == "172.31.0.0/16"
    assert outcome.source_domain == "core"
    # 落到 /12 覆盖但无 /16 的地址 -> core /12
    outcome = resolve_one(store.snapshot(), "vrf", "172.30.0.1")
    assert outcome.prefix == "172.16.0.0/12"
    assert outcome.source_domain == "core"


def test_custom_chain_blocks_transitive_redistribution():
    store = Store()
    for name in ("c", "b", "a"):
        store.create_domain(name)
    store.upsert_route("c", "10.1.0.0/16", "10.1.0.1")
    store.set_imports("b", ["c"])
    store.set_imports("a", ["b"])

    assert resolve_one(store.snapshot(), "b", "10.1.2.3").source_domain == "c"
    outcome_a = resolve_one(store.snapshot(), "a", "10.1.2.3")
    assert outcome_a.reachable is False


def test_unknown_ingress_domain_raises_404():
    try:
        resolve_one(build_seed_snapshot(), "ghost", "10.0.0.1")
    except ConfigError as exc:
        assert exc.status_code == 404
        assert exc.code == "domain_not_found"
    else:  # pragma: no cover
        raise AssertionError("expected ConfigError")


def test_invalid_destination_raises():
    try:
        resolve_one(build_seed_snapshot(), "vrf-office", "not-an-ip")
    except ConfigError as exc:
        assert exc.code == "invalid_ipv4"
    else:  # pragma: no cover
        raise AssertionError("expected ConfigError")


def test_prefix_host_bits_are_canonicalized():
    store = Store()
    _, route, replaced = store.upsert_route("d", "10.1.2.5/24", "10.1.2.1")
    assert route.prefix == "10.1.2.0/24"
    assert replaced is False
