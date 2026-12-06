"""一致性测试：旧快照在更新后仍可完整复算；多线程读写压测无异常、同快照结果稳定。"""

from __future__ import annotations

import threading
import time

from app.core import ConfigError, resolve_batch
from app.seed import DEMO_BATCH_OFFICE, build_seed_snapshot


def test_held_snapshot_keeps_serving_old_config_after_commits(store):
    old_snapshot = store.snapshot()
    assert old_snapshot.version == 1

    # 一系列更新提交
    store.delete_route("backup-core", "10.10.0.0/16")
    store.set_imports("vrf-office", ["backup-peer"])
    store.upsert_route("backup-peer", "192.168.100.0/24", "192.168.100.99")

    new_snapshot = store.snapshot()
    assert new_snapshot.version == old_snapshot.version + 3

    # 被持有的旧快照不可变：仍按种子配置给出 core 优先的结果
    old_results = {
        o.destination: o for o in resolve_batch(old_snapshot, "vrf-office", DEMO_BATCH_OFFICE)
    }
    assert old_results["10.10.2.7"].source_domain == "backup-core"
    assert old_results["10.10.2.7"].next_hop == "10.10.0.254"
    assert old_results["192.168.100.7"].next_hop == "192.168.100.1"
    assert old_snapshot.domains["backup-peer"].routes  # 旧对象不受后续 upsert 影响
    peer_24_old = next(
        r for r in old_snapshot.domains["backup-peer"].routes
        if r.prefix == "192.168.100.0/24"
    )
    assert peer_24_old.next_hop == "192.168.100.2"

    # 新快照反映全部更新
    new_results = {
        o.destination: o for o in resolve_batch(new_snapshot, "vrf-office", DEMO_BATCH_OFFICE)
    }
    assert new_results["10.10.2.7"].source_domain == "backup-peer"
    assert new_results["10.10.2.7"].next_hop == "10.10.0.2"
    assert new_results["192.168.100.7"].next_hop == "192.168.100.99"


def test_batch_resolution_is_deterministic_within_one_snapshot(store):
    snapshot = store.snapshot()
    first = [o.to_dict() for o in resolve_batch(snapshot, "vrf-office", DEMO_BATCH_OFFICE)]
    second = [o.to_dict() for o in resolve_batch(snapshot, "vrf-office", DEMO_BATCH_OFFICE)]
    assert first == second


def test_threaded_readers_and_writers_no_errors(store):
    errors: list[BaseException] = []
    stop = threading.Event()
    iterations = {"read": 0, "write": 0}
    counter_lock = threading.Lock()

    def reader(worker_id: int) -> None:
        try:
            while not stop.is_set():
                snapshot = store.snapshot()  # 每个读批次固定一个快照引用
                outcomes = resolve_batch(snapshot, "vrf-office", DEMO_BATCH_OFFICE)
                assert len(outcomes) == len(DEMO_BATCH_OFFICE)
                again = resolve_batch(snapshot, "vrf-office", DEMO_BATCH_OFFICE)
                assert [o.to_dict() for o in outcomes] == [o.to_dict() for o in again]
                with counter_lock:
                    iterations["read"] += 1
        except BaseException as exc:  # noqa: BLE001 - 压测中收集所有异常
            errors.append(exc)

    def writer(worker_id: int) -> None:
        toggle = False
        try:
            while not stop.is_set():
                if toggle:
                    store.upsert_route("backup-core", "10.10.0.0/16", "10.10.0.254")
                else:
                    try:
                        store.delete_route("backup-core", "10.10.0.0/16")
                    except ConfigError:
                        pass
                order = ["backup-core", "backup-peer"] if toggle else ["backup-peer", "backup-core"]
                store.set_imports("vrf-office", order)
                toggle = not toggle
                with counter_lock:
                    iterations["write"] += 1
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=reader, args=(i,), daemon=True) for i in range(4)]
    threads += [threading.Thread(target=writer, args=(i,), daemon=True) for i in range(2)]
    for thread in threads:
        thread.start()
    time.sleep(2.0)
    stop.set()
    for thread in threads:
        thread.join(timeout=5)

    assert not errors, f"并发压测出现异常: {errors[:3]}"
    assert iterations["read"] > 100
    assert iterations["write"] > 10


def test_http_batch_version_matches_store_snapshot(client, store):
    resp = client.post(
        "/api/lookup/batch",
        json={"domain": "vrf-office", "destinations": ["10.10.2.7", "8.8.8.8"]},
    )
    assert resp.status_code == 200
    assert resp.json()["config_version"] == store.snapshot().version
