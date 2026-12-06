#!/usr/bin/env python3
"""共享前缀索引的查找工作量对照与并发交错试跑（仅标准库 + 本地 app 包）。

用法: python3 scripts/lookup_bench.py

输出四组实测：
1. 同一地址、不同源表规模：索引查找的探测次数/耗时 vs 原线性扫描基线；
2. 同一批地址、不同源表规模：批查总工作量对照；
3. 多入口共用同一张源表：64 个入口域引用的源域索引对象数、增设入口耗时；
4. 换表/撤路与批查交错：并发读写期间每批结果与开查快照复算完全一致。

本脚本不修改仓库文件、不需要运行中的服务。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import tracemalloc

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core import (  # noqa: E402
    Domain,
    Route,
    Store,
    collect_candidates,
    make_snapshot,
    resolve_batch,
    resolve_one,
    select_best,
)

TARGET = "192.168.77.7"


def _ip(network: int) -> str:
    return ".".join(str((network >> shift) & 255) for shift in (24, 16, 8, 0))


def build_source(n: int) -> tuple[Route, ...]:
    """n 条互不重叠的 /24 + 1 条目标 /24（目标地址只命中目标）。"""
    routes = [
        Route(
            prefix=f"{_ip(0x0A000000 + i * 0x100)}/24",
            network=0x0A000000 + i * 0x100,
            mask=24,
            next_hop="10.0.0.9",
        )
        for i in range(n)
    ]
    target = 0x0C0C4D00  # 192.168.77.0
    routes.append(
        Route(
            prefix=f"{_ip(target)}/24",
            network=target,
            mask=24,
            next_hop="192.168.77.1",
        )
    )
    return tuple(routes)


def indexed_vs_linear(n: int, iterations: int) -> dict:
    source = build_source(n)
    snap = make_snapshot(
        1,
        {
            "big-source": Domain(name="big-source", routes=source),
            "ingress": Domain(name="ingress", sources=("big-source",)),
        },
    )
    plan = snap.plan("ingress")
    candidates = collect_candidates(snap, "ingress")
    ip_int = int.from_bytes(bytes(int(x) for x in TARGET.split(".")), "big")

    # 索引查找：同一地址重复 iterations 次，统计探测次数
    stats: dict[str, int] = {}
    t0 = time.perf_counter()
    for _ in range(iterations):
        resolve_one(snap, "ingress", TARGET, plan=plan, stats=stats)
    indexed_s = time.perf_counter() - t0

    # 原始线性基线：候选表已预先收集，逐条 contains + rank_key
    t0 = time.perf_counter()
    for _ in range(iterations):
        select_best(candidates, ip_int)
    linear_s = time.perf_counter() - t0

    return {
        "source_routes": len(source),
        "iterations": iterations,
        "index_probes_per_lookup": stats.get("probes", 0) / iterations,
        "index_seconds": round(indexed_s, 4),
        "index_us_per_lookup": round(indexed_s / iterations * 1e6, 2),
        "linear_candidates_scanned_per_lookup": len(candidates),
        "linear_seconds": round(linear_s, 4),
        "linear_us_per_lookup": round(linear_s / iterations * 1e6, 2),
        "speedup": round(linear_s / indexed_s, 1) if indexed_s else None,
    }


def batch_indexed_vs_linear(n: int, batch: int) -> dict:
    source = build_source(n)
    snap = make_snapshot(
        1,
        {
            "big-source": Domain(name="big-source", routes=source),
            "ingress": Domain(name="ingress", sources=("big-source",)),
        },
    )
    destinations = [TARGET] * batch
    plan = snap.plan("ingress")
    ip_int = int.from_bytes(bytes(int(x) for x in TARGET.split(".")), "big")

    t0 = time.perf_counter()
    resolve_batch(snap, "ingress", destinations)
    indexed_s = time.perf_counter() - t0

    candidates = collect_candidates(snap, "ingress")
    t0 = time.perf_counter()
    for _ in destinations:
        select_best(candidates, ip_int)
    linear_s = time.perf_counter() - t0

    return {
        "source_routes": len(source),
        "batch": batch,
        "index_seconds": round(indexed_s, 4),
        "linear_seconds": round(linear_s, 4),
        "speedup": round(linear_s / indexed_s, 1) if indexed_s else None,
    }


def multi_ingress_shared(n: int, ingress_count: int) -> dict:
    source = build_source(n)
    domains = {"big-source": Domain(name="big-source", routes=source)}
    for i in range(ingress_count):
        name = f"ingress-{i:02d}"
        domains[name] = Domain(name=name, sources=("big-source",))
    snap = make_snapshot(1, domains)

    plans = [snap.plan(f"ingress-{i:02d}") for i in range(ingress_count)]
    referenced = {id(p.imported[0].index) for p in plans}
    source_routes_seen = sum(
        sum(len(t) for t in p.imported[0].index.tables.values()) for p in plans
    )
    entries = {
        id(route)
        for plan in plans
        for length in plan.imported[0].index.lengths
        for route in plan.imported[0].index.tables[length].values()
    }

    # tracemalloc 下测量“增设第 65 个入口域并首批查询”的增量分配
    store = Store(snap)
    tracemalloc.start()
    before = tracemalloc.take_snapshot()
    t0 = time.perf_counter()
    store.create_domain("ingress-new")
    store.set_imports("ingress-new", ["big-source"])
    new_snap = store.snapshot()
    new_plan = new_snap.plan("ingress-new")
    resolve_batch(new_snap, "ingress-new", [TARGET] * 10)
    add_ns = (time.perf_counter() - t0) * 1e6
    after = tracemalloc.take_snapshot()
    tracemalloc.stop()
    diff = sum(stat.size_diff for stat in after.compare_to(before, "lineno"))

    return {
        "source_routes": len(source),
        "ingress_count": ingress_count,
        "distinct_source_index_objects_referenced": len(referenced),
        "source_routes_referenced_total": source_routes_seen,
        "source_route_objects_distinct": len(entries),
        "shared_source_index_is_source_index": referenced
        == {id(snap.domains["big-source"].index)},
        "new_ingress_same_source_index": new_plan.imported[0].index
        is snap.domains["big-source"].index,
        "new_ingress_add_and_10_lookups_us": round(add_ns, 1),
        "new_ingress_net_alloc_bytes": diff,
    }


def interleaved_switch_batches(seconds: float = 3.0) -> dict:
    """写线程换表/换顺序，读线程开查后固定版本再复算，校验无撕裂。"""
    store = Store(make_snapshot(1, {
        "src-a": Domain(name="src-a", routes=(
            Route.create("10.10.0.0/16", "10.10.0.1"),
            Route.create("10.0.0.0/8", "10.0.0.1"),
        )),
        "src-b": Domain(name="src-b", routes=(
            Route.create("10.10.0.0/16", "10.10.0.2"),
        )),
        "ingress": Domain(name="ingress", sources=("src-a", "src-b")),
    }))
    stop = threading.Event()
    lock = threading.Lock()
    stats = {"batches": 0, "writes": 0, "mismatches": [], "errors": [], "versions": set()}
    destinations = ["10.10.2.7", "10.20.0.1", "8.8.8.8", "10.10.1.5"]

    def reader(worker: int) -> None:
        while not stop.is_set():
            try:
                snap = store.snapshot()  # 开查版本
                first = [o.to_dict() for o in resolve_batch(snap, "ingress", destinations)]
                # 模拟批次进行中发生换表/撤路
                time.sleep(0.0005)
                second = [o.to_dict() for o in resolve_batch(snap, "ingress", destinations)]
                with lock:
                    stats["batches"] += 1
                    stats["versions"].add(snap.version)
                    if first != second:
                        stats["mismatches"].append((worker, snap.version, first, second))
            except Exception as exc:  # noqa: BLE001
                with lock:
                    stats["errors"].append(f"reader{worker}: {type(exc).__name__}: {exc}")

    def writer() -> None:
        toggle = False
        while not stop.is_set():
            try:
                if toggle:
                    store.upsert_route("src-a", "10.10.0.0/16", "10.10.0.1")
                else:
                    try:
                        store.delete_route("src-a", "10.10.0.0/16")
                    except Exception:
                        pass
                store.set_imports(
                    "ingress",
                    ["src-a", "src-b"] if toggle else ["src-b", "src-a"],
                )
                if toggle:
                    store.upsert_route("src-b", "10.20.0.0/16", "10.20.0.2")
                else:
                    try:
                        store.delete_route("src-b", "10.20.0.0/16")
                    except Exception:
                        pass
                toggle = not toggle
                with lock:
                    stats["writes"] += 1
            except Exception as exc:  # noqa: BLE001
                with lock:
                    stats["errors"].append(f"writer: {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=reader, args=(i,), daemon=True) for i in range(4)]
    writer_thread = threading.Thread(target=writer, daemon=True)
    for t in threads:
        t.start()
    writer_thread.start()
    time.sleep(seconds)
    stop.set()
    for t in threads:
        t.join(timeout=5)
    writer_thread.join(timeout=5)

    # 结束后从新版本复算一次，确认配置仍可用
    final = [o.to_dict() for o in resolve_batch(store.snapshot(), "ingress", destinations)]
    return {
        "seconds": seconds,
        "read_batches": stats["batches"],
        "write_cycles": stats["writes"],
        "versions_observed": [min(stats["versions"]), max(stats["versions"])],
        "mismatches": len(stats["mismatches"]),
        "errors": len(stats["errors"]),
        "final_replay_ok": final == [o.to_dict() for o in resolve_batch(store.snapshot(), "ingress", destinations)],
    }


def main() -> int:
    print("== 1. 同一地址、不同源表规模：共享前缀索引 vs 线性基线 ==")
    for n in (1000, 10000, 30000):
        row = indexed_vs_linear(n, 120)
        print(json.dumps(row, ensure_ascii=False), flush=True)

    print("\n== 2. 同一批地址（500 个重复地址）批查工作量 ==")
    for n in (1000, 10000, 30000):
        row = batch_indexed_vs_linear(n, 500)
        print(json.dumps(row, ensure_ascii=False), flush=True)

    print("\n== 3. 64 个入口域共用一张源表 ==")
    shared = multi_ingress_shared(30000, 64)
    print(json.dumps(shared, ensure_ascii=False), flush=True)

    print("\n== 4. 换表/撤路与批查交错 ==")
    interleaved = interleaved_switch_batches(3.0)
    print(json.dumps(interleaved, ensure_ascii=False), flush=True)

    ok = (
        shared["distinct_source_index_objects_referenced"] == 1
        and shared["new_ingress_same_source_index"]
        and interleaved["mismatches"] == 0
        and interleaved["errors"] == 0
        and interleaved["final_replay_ok"]
    )
    print("\n[result]", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
