"""撤回场景专项自测：撤源路由、撤导入关系、撤源域级联，以及失败更新保配置。"""

from __future__ import annotations

from conftest import batch_post, index_results


OFFICE_PROBE = ["10.10.1.5", "10.10.2.7", "10.10.9.9", "10.20.0.1", "192.168.100.7", "8.8.8.8"]


def test_withdraw_source_route_traffic_falls_to_remaining_route(client):
    # 撤回 backup-core 的 10.10.0.0/16（与 backup-peer 同前缀重叠）
    resp = client.delete("/api/domains/backup-core/routes/10.10.0.0/16")
    assert resp.status_code == 200, resp.text

    body = batch_post(client, "vrf-office", OFFICE_PROBE)
    by_ip = index_results(body)

    # 同 /16 仅剩 backup-peer -> 改走 peer 的下一跳
    assert by_ip["10.10.2.7"]["reachable"] is True
    assert by_ip["10.10.2.7"]["prefix"] == "10.10.0.0/16"
    assert by_ip["10.10.2.7"]["source_domain"] == "backup-peer"
    assert by_ip["10.10.2.7"]["next_hop"] == "10.10.0.2"
    assert by_ip["10.10.9.9"]["source_domain"] == "backup-peer"

    # core 的其他本地路由不受影响：10/8 仍命中 core
    assert by_ip["10.20.0.1"]["source_domain"] == "backup-core"
    assert by_ip["10.20.0.1"]["prefix"] == "10.0.0.0/8"

    # 本地 /24 依旧本地优先
    assert by_ip["10.10.1.5"]["source_domain"] == "vrf-office"
    assert by_ip["10.10.1.5"]["next_hop"] == "10.10.1.254"

    # 无关目的仍不可达
    assert by_ip["8.8.8.8"]["reachable"] is False


def test_withdraw_import_relation_uses_remaining_or_unreachable(client):
    # 撤掉 vrf-office -> backup-core 的导入关系
    resp = client.delete("/api/domains/vrf-office/imports/backup-core")
    assert resp.status_code == 200, resp.text
    assert resp.json()["import_sources"] == ["backup-peer"]

    body = batch_post(client, "vrf-office", OFFICE_PROBE)
    by_ip = index_results(body)

    # core 的 10/8 随导入关系消失，peer 没有 /8 -> 不可达
    assert by_ip["10.20.0.1"]["reachable"] is False
    assert by_ip["10.20.0.1"]["prefix"] is None

    # 同 /24 重叠只剩 peer -> 改走 peer
    assert by_ip["192.168.100.7"]["source_domain"] == "backup-peer"
    assert by_ip["192.168.100.7"]["next_hop"] == "192.168.100.2"

    # /16 重叠也只剩 peer
    assert by_ip["10.10.2.7"]["source_domain"] == "backup-peer"
    assert by_ip["10.10.2.7"]["next_hop"] == "10.10.0.2"

    # 本地路由不受导入关系影响
    assert by_ip["10.10.1.5"]["source_domain"] == "vrf-office"


def test_withdraw_source_domain_cascades_and_reorders(client):
    resp = client.delete("/api/domains/backup-peer")
    assert resp.status_code == 200
    refs = {(r["domain"], r["source"]) for r in resp.json()["removed_import_references"]}
    assert ("vrf-office", "backup-peer") in refs
    assert ("vrf-dmz", "backup-peer") in refs

    # 两个入口域的顺序中都只剩 core
    assert client.get("/api/domains/vrf-office").json()["import_sources"] == ["backup-core"]
    assert client.get("/api/domains/vrf-dmz").json()["import_sources"] == ["backup-core"]

    # dmz 原先靠 peer 胜出的同前缀，现在改走 core
    dmz = index_results(batch_post(client, "vrf-dmz", ["10.10.2.7", "192.168.100.7"]))
    assert dmz["10.10.2.7"]["source_domain"] == "backup-core"
    assert dmz["10.10.2.7"]["next_hop"] == "10.10.0.254"
    assert dmz["192.168.100.7"]["source_domain"] == "backup-core"
    assert dmz["192.168.100.7"]["next_hop"] == "192.168.100.1"

    # office 同样只剩 core 可选
    office = index_results(batch_post(client, "vrf-office", ["192.168.100.7"]))
    assert office["192.168.100.7"]["next_hop"] == "192.168.100.1"


def test_withdraw_all_imports_returns_unreachable_except_local(client):
    client.delete("/api/domains/vrf-office/imports/backup-core")
    client.delete("/api/domains/vrf-office/imports/backup-peer")
    assert client.get("/api/domains/vrf-office").json()["import_sources"] == []

    body = batch_post(
        client, "vrf-office", ["10.10.1.5", "10.10.2.7", "10.20.0.1", "192.168.100.7"]
    )
    by_ip = index_results(body)
    # 只剩本地 /24
    assert by_ip["10.10.1.5"]["reachable"] is True
    assert by_ip["10.10.1.5"]["source_domain"] == "vrf-office"
    for ip in ("10.10.2.7", "10.20.0.1", "192.168.100.7"):
        assert by_ip[ip]["reachable"] is False, ip


def test_failed_update_keeps_original_config_and_version(client):
    version_before = client.get("/api/health").json()["config_version"]
    office_before = client.get("/api/domains/vrf-office").json()
    core_routes_before = client.get("/api/domains/backup-core/routes").json()

    # 错误的导入顺序（含不存在源域）
    bad_imports = client.put(
        "/api/domains/vrf-office/imports",
        json={"sources": ["backup-core", "typo-source"]},
    )
    assert bad_imports.status_code == 400

    # 错误的路由更新（非法前缀）
    bad_route = client.put(
        "/api/domains/backup-core/routes",
        json={"prefix": "200.1.1.0/99", "next_hop": "10.0.0.1"},
    )
    assert bad_route.status_code == 400

    # 错误的批量更新（第二条非法）
    bad_bulk = client.post(
        "/api/domains/backup-core/routes/bulk",
        json={
            "routes": [
                {"prefix": "10.99.0.0/16", "next_hop": "10.99.0.1"},
                {"prefix": "bad", "next_hop": "10.0.0.1"},
            ]
        },
    )
    assert bad_bulk.status_code == 400

    version_after = client.get("/api/health").json()["config_version"]
    assert version_after == version_before

    office_after = client.get("/api/domains/vrf-office").json()
    assert office_after["import_sources"] == office_before["import_sources"]
    assert office_after["routes"] == office_before["routes"]

    core_routes_after = client.get("/api/domains/backup-core/routes").json()
    assert core_routes_after == core_routes_before
    assert not any(r["prefix"] == "10.99.0.0/16" for r in core_routes_after)

    # 原有查路结果不受影响
    body = batch_post(client, "vrf-office", ["10.10.2.7", "192.168.100.7"])
    by_ip = index_results(body)
    assert by_ip["10.10.2.7"]["next_hop"] == "10.10.0.254"
    assert by_ip["192.168.100.7"]["next_hop"] == "192.168.100.1"
