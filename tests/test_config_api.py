"""配置录入/管理接口与“错误更新保留原配置”的原子性测试。"""

from __future__ import annotations


def test_create_list_get_domain(client):
    resp = client.post("/api/domains", json={"name": "vrf-new", "description": "新域"})
    assert resp.status_code == 201, resp.text
    detail = resp.json()
    assert detail["name"] == "vrf-new"
    assert detail["route_count"] == 0
    assert detail["import_sources"] == []

    listing = client.get("/api/domains").json()
    names = [d["name"] for d in listing["domains"]]
    assert "vrf-new" in names and "vrf-office" in names
    office = next(d for d in listing["domains"] if d["name"] == "vrf-office")
    assert office["route_count"] == 1
    assert office["import_sources"] == ["backup-core", "backup-peer"]

    got = client.get("/api/domains/vrf-new")
    assert got.status_code == 200 and got.json()["description"] == "新域"

    missing = client.get("/api/domains/ghost")
    assert missing.status_code == 404


def test_create_duplicate_domain_409(client):
    resp = client.post("/api/domains", json={"name": "vrf-office"})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "domain_exists"


def test_domain_name_validation(client):
    assert client.post("/api/domains", json={"name": "   "}).status_code == 422
    # 路径保留字符在 Pydantic 边界即被拒绝（422），不会进入存储
    assert client.post("/api/domains", json={"name": "a/b"}).status_code == 422
    assert client.post("/api/domains", json={"name": "bad name"}).status_code == 422


def test_route_upsert_creates_domain_and_replaces(client):
    resp = client.put(
        "/api/domains/vrf-fresh/routes",
        json={"prefix": "10.1.2.5/24", "next_hop": "10.1.2.1"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["replaced_existing"] is False
    assert body["route"]["prefix"] == "10.1.2.0/24"  # 主机位归一
    assert body["route"]["next_hop"] == "10.1.2.1"

    again = client.put(
        "/api/domains/vrf-fresh/routes",
        json={"prefix": "10.1.2.0/24", "next_hop": "10.1.2.254"},
    )
    assert again.status_code == 200
    assert again.json()["replaced_existing"] is True

    routes = client.get("/api/domains/vrf-fresh/routes").json()
    assert len(routes) == 1
    assert routes[0]["next_hop"] == "10.1.2.254"


def test_invalid_route_update_preserves_config(client):
    before = client.get("/api/domains/backup-core/routes").json()
    version_before = client.get("/api/health").json()["config_version"]

    bad_prefix = client.put(
        "/api/domains/backup-core/routes",
        json={"prefix": "10.9.9.9/33", "next_hop": "10.0.0.1"},
    )
    assert bad_prefix.status_code == 400
    assert bad_prefix.json()["error"]["code"] == "invalid_prefix"

    bad_hop = client.put(
        "/api/domains/backup-core/routes",
        json={"prefix": "10.9.9.0/24", "next_hop": "not-an-ip"},
    )
    assert bad_hop.status_code == 400
    assert bad_hop.json()["error"]["code"] == "invalid_ipv4"

    after = client.get("/api/domains/backup-core/routes").json()
    assert after == before
    version_after = client.get("/api/health").json()["config_version"]
    assert version_after == version_before


def test_bulk_routes_atomic_and_modes(client):
    # 先给 d 放一条旧路由
    client.put(
        "/api/domains/vrf-bulk/routes",
        json={"prefix": "10.0.0.0/8", "next_hop": "10.0.0.1"},
    )
    before = client.get("/api/domains/vrf-bulk/routes").json()
    assert len(before) == 1

    # 含一条非法前缀 -> 整批拒绝，旧表不变
    bad = client.post(
        "/api/domains/vrf-bulk/routes/bulk",
        json={
            "mode": "upsert",
            "routes": [
                {"prefix": "10.1.0.0/16", "next_hop": "10.1.0.1"},
                {"prefix": "garbage", "next_hop": "10.1.0.2"},
            ],
        },
    )
    assert bad.status_code == 400
    assert client.get("/api/domains/vrf-bulk/routes").json() == before

    # 合法批量 upsert 合并
    ok = client.post(
        "/api/domains/vrf-bulk/routes/bulk",
        json={
            "mode": "upsert",
            "routes": [
                {"prefix": "10.1.0.0/16", "next_hop": "10.1.0.1"},
                {"prefix": "10.0.0.0/8", "next_hop": "10.0.0.9"},  # 覆盖旧值
            ],
        },
    )
    assert ok.status_code == 200, ok.text
    routes = client.get("/api/domains/vrf-bulk/routes").json()
    by_prefix = {r["prefix"]: r for r in routes}
    assert set(by_prefix) == {"10.0.0.0/8", "10.1.0.0/16"}
    assert by_prefix["10.0.0.0/8"]["next_hop"] == "10.0.0.9"

    # replace 模式整表替换
    replaced = client.post(
        "/api/domains/vrf-bulk/routes/bulk",
        json={
            "mode": "replace",
            "routes": [{"prefix": "192.0.2.0/24", "next_hop": "192.0.2.1"}],
        },
    )
    assert replaced.status_code == 200
    routes = client.get("/api/domains/vrf-bulk/routes").json()
    assert [r["prefix"] for r in routes] == ["192.0.2.0/24"]


def test_set_imports_validation_and_clear(client):
    resp = client.put(
        "/api/domains/vrf-office/imports",
        json={"sources": ["backup-peer", "backup-core"]},
    )
    assert resp.status_code == 200
    assert resp.json()["import_sources"] == ["backup-peer", "backup-core"]

    # 重复
    dup = client.put(
        "/api/domains/vrf-office/imports",
        json={"sources": ["backup-core", "backup-core"]},
    )
    assert dup.status_code == 400
    # 自身
    self_ref = client.put(
        "/api/domains/vrf-office/imports",
        json={"sources": ["vrf-office"]},
    )
    assert self_ref.status_code == 400
    # 不存在的源域
    missing = client.put(
        "/api/domains/vrf-office/imports",
        json={"sources": ["backup-core", "ghost-domain"]},
    )
    assert missing.status_code == 400
    assert missing.json()["error"]["details"]["missing"] == ["ghost-domain"]

    # 失败后顺序保持上一次成功设置
    assert client.get("/api/domains/vrf-office").json()["import_sources"] == [
        "backup-peer",
        "backup-core",
    ]

    # 空列表清空导入关系
    cleared = client.put("/api/domains/vrf-office/imports", json={"sources": []})
    assert cleared.status_code == 200
    assert cleared.json()["import_sources"] == []


def test_add_and_remove_single_import_relation(client):
    resp = client.post(
        "/api/domains/vrf-dmz/imports", json={"source": "vrf-chain"}
    )
    assert resp.status_code == 200
    assert resp.json()["import_sources"] == [
        "backup-peer",
        "backup-core",
        "vrf-chain",
    ]

    dup = client.post(
        "/api/domains/vrf-dmz/imports", json={"source": "backup-core"}
    )
    assert dup.status_code == 409

    missing_source = client.post(
        "/api/domains/vrf-dmz/imports", json={"source": "nope"}
    )
    assert missing_source.status_code == 404

    removed = client.delete("/api/domains/vrf-dmz/imports/vrf-chain")
    assert removed.status_code == 200
    assert removed.json()["import_sources"] == ["backup-peer", "backup-core"]

    again = client.delete("/api/domains/vrf-dmz/imports/vrf-chain")
    assert again.status_code == 404

    unknown_domain = client.delete("/api/domains/ghost/imports/backup-core")
    assert unknown_domain.status_code == 404


def test_delete_route_endpoint(client):
    resp = client.delete("/api/domains/backup-core/routes/10.10.1.0/24")
    assert resp.status_code == 200
    assert resp.json()["deleted"]["prefix"] == "10.10.1.0/24"

    routes = [r["prefix"] for r in client.get("/api/domains/backup-core/routes").json()]
    assert "10.10.1.0/24" not in routes

    again = client.delete("/api/domains/backup-core/routes/10.10.1.0/24")
    assert again.status_code == 404

    unknown_domain = client.delete("/api/domains/ghost/routes/10.0.0.0/8")
    assert unknown_domain.status_code == 404


def test_delete_domain_cascades_import_references(client):
    resp = client.delete("/api/domains/backup-peer")
    assert resp.status_code == 200
    refs = {(r["domain"], r["source"]) for r in resp.json()["removed_import_references"]}
    assert ("vrf-office", "backup-peer") in refs
    assert ("vrf-dmz", "backup-peer") in refs

    assert client.get("/api/domains/backup-peer").status_code == 404
    assert client.get("/api/domains/vrf-office").json()["import_sources"] == [
        "backup-core"
    ]
    assert client.get("/api/domains/vrf-dmz").json()["import_sources"] == [
        "backup-core"
    ]

    assert client.delete("/api/domains/backup-peer").status_code == 404


def test_reset_restores_seed(client):
    client.delete("/api/domains/backup-core/routes/10.0.0.0/8")
    client.put("/api/domains/vrf-office/imports", json={"sources": []})
    resp = client.post("/api/admin/reset")
    assert resp.status_code == 200
    assert set(resp.json()["domains"]) == {
        "backup-core",
        "backup-peer",
        "vrf-office",
        "vrf-dmz",
        "vrf-chain",
    }
    office = client.get("/api/domains/vrf-office").json()
    assert office["import_sources"] == ["backup-core", "backup-peer"]
    core_prefixes = [r["prefix"] for r in client.get("/api/domains/backup-core/routes").json()]
    assert "10.0.0.0/8" in core_prefixes
