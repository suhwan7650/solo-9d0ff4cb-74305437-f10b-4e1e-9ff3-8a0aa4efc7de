#!/usr/bin/env python3
"""对运行中的服务做并发“查路 + 更新”压力与不变量校验（仅用标准库）。

用法: python3 scripts/concurrency_check.py [BASE_URL] [SECONDS]

校验内容：
- 4 个读线程持续批查，1 个写线程循环“恢复/删除 core 的 /16 + 切换导入顺序”；
- 所有请求均为 200，无异常；
- 每个批次里 10.10.1.5 始终命中 vrf-office 本地 /24（本地路由从未被改）；
- 8.8.8.8 始终不可达；
- 10.10.2.7 的胜出者只能是两种合法状态之一（core .254 或 peer .2），
  说明并发下没有出现跨配置的撕裂结果；
- 结束后重置种子并复核确定性矩阵。
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
SECONDS = float(sys.argv[2]) if len(sys.argv) > 2 else 6.0

PROBES = ["10.10.1.5", "10.10.2.7", "10.20.0.1", "192.168.100.7", "8.8.8.8"]
KEY = "10.10.2.7"


def call(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def main() -> int:
    status, health = call("GET", "/api/health")
    assert status == 200, f"服务未就绪: {status} {health}"
    print(f"[start] {BASE} health={health}")
    call("POST", "/api/admin/reset")

    stop = threading.Event()
    lock = threading.Lock()
    stats = {
        "reads": 0,
        "writes": 0,
        "errors": [],
        "winner_10_10_2_7": Counter(),
        "versions": set(),
        "invariant_violations": [],
    }

    def reader(worker: int) -> None:
        while not stop.is_set():
            try:
                code, body = call(
                    "POST",
                    "/api/lookup/batch",
                    {"domain": "vrf-office", "destinations": PROBES},
                )
                if code != 200:
                    with lock:
                        stats["errors"].append(f"reader{worker} HTTP {code}: {body}")
                    continue
                by_ip = {item["destination"]: item for item in body["results"]}
                with lock:
                    stats["reads"] += 1
                    stats["versions"].add(body["config_version"])
                    local = by_ip["10.10.1.5"]
                    if not (
                        local["reachable"]
                        and local["source_domain"] == "vrf-office"
                        and local["next_hop"] == "10.10.1.254"
                    ):
                        stats["invariant_violations"].append(
                            f"local route changed: {local}"
                        )
                    if by_ip["8.8.8.8"]["reachable"]:
                        stats["invariant_violations"].append("8.8.8.8 became reachable")
                    winner = by_ip[KEY]
                    label = f"{winner['source_domain']}:{winner['next_hop']}"
                    stats["winner_10_10_2_7"][label] += 1
                    if label not in ("backup-core:10.10.0.254", "backup-peer:10.10.0.2"):
                        stats["invariant_violations"].append(
                            f"unexpected winner for {KEY}: {winner}"
                        )
            except Exception as exc:  # noqa: BLE001
                with lock:
                    stats["errors"].append(f"reader{worker} {type(exc).__name__}: {exc}")

    def writer() -> None:
        cycle = 0
        while not stop.is_set():
            try:
                # 1) 恢复 core 的 /16
                code, _ = call(
                    "PUT",
                    "/api/domains/backup-core/routes",
                    {"prefix": "10.10.0.0/16", "next_hop": "10.10.0.254"},
                )
                assert code == 200
                # 2) core 在前
                code, _ = call(
                    "PUT", "/api/domains/vrf-office/imports",
                    {"sources": ["backup-core", "backup-peer"]},
                )
                assert code == 200
                # 3) 撤回 core 的 /16
                code, _ = call(
                    "DELETE", "/api/domains/backup-core/routes/10.10.0.0/16"
                )
                assert code == 200
                # 4) 切换顺序（peer 在前）
                code, _ = call(
                    "PUT", "/api/domains/vrf-office/imports",
                    {"sources": ["backup-peer", "backup-core"]},
                )
                assert code == 200
                with lock:
                    stats["writes"] += 1
                cycle += 1
            except Exception as exc:  # noqa: BLE001
                with lock:
                    stats["errors"].append(f"writer {type(exc).__name__}: {exc}")
                time.sleep(0.05)

    readers = [threading.Thread(target=reader, args=(i,), daemon=True) for i in range(4)]
    writer_thread = threading.Thread(target=writer, daemon=True)
    for t in readers:
        t.start()
    writer_thread.start()
    time.sleep(SECONDS)
    stop.set()
    for t in readers:
        t.join(timeout=5)
    writer_thread.join(timeout=5)

    print(f"[done] read batches={stats['reads']} write cycles={stats['writes']}")
    print(f"[done] config versions observed: {sorted(stats['versions'])}")
    print(f"[done] winner distribution for {KEY}: {dict(stats['winner_10_10_2_7'])}")
    print(f"[done] errors={len(stats['errors'])} "
          f"invariant_violations={len(stats['invariant_violations'])}")
    for err in stats["errors"][:5]:
        print("  ERROR:", err)
    for viol in stats["invariant_violations"][:5]:
        print("  VIOLATION:", viol)

    # 恢复种子并复核确定性矩阵
    call("POST", "/api/admin/reset")
    code, body = call(
        "POST",
        "/api/lookup/batch",
        {"domain": "vrf-office", "destinations": ["10.10.2.7", "192.168.100.7", "10.10.1.5"]},
    )
    by_ip = {item["destination"]: item for item in body["results"]}
    final_ok = (
        code == 200
        and by_ip["10.10.2.7"]["source_domain"] == "backup-core"
        and by_ip["192.168.100.7"]["source_domain"] == "backup-core"
        and by_ip["10.10.1.5"]["source_domain"] == "vrf-office"
    )
    print(f"[reset-check] seed matrix restored: {final_ok}")

    ok = not stats["errors"] and not stats["invariant_violations"] and final_ok
    print("[result]", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
