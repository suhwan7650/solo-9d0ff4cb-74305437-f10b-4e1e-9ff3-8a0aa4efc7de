"""批查 HTTP 接口测试：响应契约、矩阵、参数错误、/docs 与重定向。"""

from __future__ import annotations

from conftest import batch_post, index_results


def test_health_reports_seed_version(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["service"] == "vrf-backup-segment-sharing"
    assert body["config_version"] == 1


def test_docs_openapi_and_root_redirect(client):
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    assert "/api/lookup/batch" in spec["paths"]
    assert "/api/domains/{domain}/routes/{prefix}" in spec["paths"] or any(
        p.startswith("/api/domains/{domain}/routes/") for p in spec["paths"]
    )
    root = client.get("/", follow_redirects=False)
    assert root.status_code in (302, 307)
    assert root.headers["location"] == "/docs"


def test_batch_office_matrix_via_http(client):
    destinations = [
        "10.10.1.5", "10.10.2.7", "10.10.9.9", "10.20.0.1",
        "172.20.1.1", "172.31.5.5", "192.168.100.7",
        "192.168.5.5", "8.8.8.8",
    ]
    body = batch_post(client, "vrf-office", destinations)
    assert body["domain"] == "vrf-office"
    assert body["config_version"] == 1
    assert body["count"] == len(destinations)
    # 顺序与入参一致
    assert [r["destination"] for r in body["results"]] == destinations

    by_ip = index_results(body)
    assert by_ip["10.10.1.5"] == {
        "destination": "10.10.1.5",
        "reachable": True,
        "prefix": "10.10.1.0/24",
        "prefix_length": 24,
        "source_domain": "vrf-office",
        "origin": "local",
        "next_hop": "10.10.1.254",
        "reason": None,
    }
    assert by_ip["10.10.2.7"]["source_domain"] == "backup-core"
    assert by_ip["10.10.2.7"]["next_hop"] == "10.10.0.254"
    assert by_ip["172.31.5.5"]["source_domain"] == "backup-peer"
    assert by_ip["192.168.100.7"]["next_hop"] == "192.168.100.1"
    assert by_ip["8.8.8.8"]["reachable"] is False
    assert by_ip["8.8.8.8"]["prefix"] is None


def test_batch_dmz_order_reversal_via_http(client):
    body = batch_post(
        client,
        "vrf-dmz",
        ["10.10.2.7", "192.168.100.7", "10.10.1.5"],
    )
    by_ip = index_results(body)
    assert by_ip["10.10.2.7"]["source_domain"] == "backup-peer"
    assert by_ip["192.168.100.7"]["source_domain"] == "backup-peer"
    assert by_ip["10.10.1.5"]["source_domain"] == "backup-core"


def test_batch_chain_no_transitive_via_http(client):
    body = batch_post(client, "vrf-chain", ["10.10.1.5", "10.10.2.7", "192.0.2.5"])
    by_ip = index_results(body)
    assert by_ip["10.10.1.5"]["source_domain"] == "vrf-office"
    assert by_ip["10.10.2.7"]["reachable"] is False
    assert by_ip["192.0.2.5"]["source_domain"] == "vrf-chain"


def test_batch_accepts_duplicate_destinations(client):
    body = batch_post(client, "vrf-office", ["8.8.8.8", "8.8.8.8", "10.10.2.7"])
    assert body["count"] == 3
    assert body["results"][0]["reachable"] is False
    assert body["results"][1]["reachable"] is False
    assert body["results"][2]["source_domain"] == "backup-core"


def test_batch_unknown_domain_404(client):
    resp = client.post(
        "/api/lookup/batch", json={"domain": "nope", "destinations": ["1.1.1.1"]}
    )
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "domain_not_found"


def test_batch_invalid_destination_400(client):
    resp = client.post(
        "/api/lookup/batch",
        json={"domain": "vrf-office", "destinations": ["10.0.0.999"]},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_ipv4"


def test_batch_empty_destinations_422(client):
    resp = client.post(
        "/api/lookup/batch", json={"domain": "vrf-office", "destinations": []}
    )
    assert resp.status_code == 422


def test_batch_missing_domain_field_422(client):
    resp = client.post("/api/lookup/batch", json={"destinations": ["1.1.1.1"]})
    assert resp.status_code == 422


def test_lookup_alias_and_single_get(client):
    alias = client.post(
        "/api/lookup", json={"domain": "vrf-office", "destinations": ["10.10.2.7"]}
    )
    assert alias.status_code == 200
    assert alias.json()["results"][0]["source_domain"] == "backup-core"

    single = client.get("/api/domains/vrf-office/lookup", params={"ip": "10.10.2.7"})
    assert single.status_code == 200
    assert single.json()["next_hop"] == "10.10.0.254"

    bad = client.get("/api/domains/vrf-office/lookup", params={"ip": "bad"})
    assert bad.status_code == 400


def test_effective_routes_endpoint(client):
    resp = client.get("/api/domains/vrf-office/effective-routes")
    assert resp.status_code == 200
    rows = resp.json()["effective_routes"]
    by_prefix = {row["prefix"]: row for row in rows}
    # 同前缀裁决后只保留一个胜出项：本地 /24
    assert by_prefix["10.10.1.0/24"]["source_domain"] == "vrf-office"
    assert by_prefix["10.10.0.0/16"]["source_domain"] == "backup-core"
    assert by_prefix["192.168.100.0/24"]["source_domain"] == "backup-core"
    # 掩码降序
    lengths = [row["prefix_length"] for row in rows]
    assert lengths == sorted(lengths, reverse=True)
