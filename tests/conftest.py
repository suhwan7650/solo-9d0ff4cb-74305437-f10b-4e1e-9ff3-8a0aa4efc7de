"""pytest 公共夹具：每个测试一个全新的、带演示种子的 Store + TestClient。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.core import Store
from app.main import create_app
from app.seed import build_seed_snapshot


@pytest.fixture()
def store() -> Store:
    return Store(build_seed_snapshot(version=1))


@pytest.fixture()
def app(store: Store):
    return create_app(store=store, seed=False)


@pytest.fixture()
def client(app):
    with TestClient(app) as test_client:
        yield test_client


def batch_post(client, domain: str, destinations: list[str]) -> dict:
    resp = client.post(
        "/api/lookup/batch",
        json={"domain": domain, "destinations": destinations},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def index_results(body: dict) -> dict[str, dict]:
    return {item["destination"]: item for item in body["results"]}
