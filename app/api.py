"""FastAPI 路由：域管理、路由录入、导入顺序、批量查路、演示重置。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from .core import ConfigError, Store, effective_prefix_table, resolve_batch, resolve_one
from .schemas import (
    BatchLookupIn,
    BatchLookupOut,
    DomainCreate,
    DomainDetailOut,
    DomainSummaryOut,
    ImportOrderIn,
    ImportSourceIn,
    LookupItemOut,
    RouteIn,
    RouteOut,
    BulkRoutesIn,
    HealthOut,
)
from .seed import build_seed_domains

router = APIRouter(prefix="/api", tags=["虚拟路由域"])


def get_store(request: Request) -> Store:
    return request.app.state.store


def _route_out(route) -> RouteOut:
    return RouteOut(prefix=route.prefix, prefix_length=route.mask, next_hop=route.next_hop)


def _domain_summary(snapshot, domain) -> dict:
    return {
        "name": domain.name,
        "description": domain.description,
        "route_count": len(domain.routes),
        "import_sources": list(domain.sources),
    }


def _domain_detail(snapshot, name: str) -> dict:
    domain = snapshot.domains[name]
    return {
        **_domain_summary(snapshot, domain),
        "routes": [_route_out(r).model_dump() for r in domain.routes],
    }


# ---------------------------------------------------------------------------
# 系统
# ---------------------------------------------------------------------------

@router.get("/health", response_model=HealthOut, summary="健康检查与当前配置版本", tags=["系统"])
def health(store: Store = Depends(get_store)) -> HealthOut:
    return HealthOut(
        status="ok",
        service="vrf-backup-segment-sharing",
        version="1.0.0",
        config_version=store.snapshot().version,
    )


@router.post("/admin/reset", summary="恢复内置演示配置（原子重置）", tags=["系统"])
def reset_demo(store: Store = Depends(get_store)) -> dict:
    snapshot = store.replace_all(build_seed_domains())
    return {
        "reset": True,
        "config_version": snapshot.version,
        "domains": sorted(snapshot.domains.keys()),
    }


# ---------------------------------------------------------------------------
# 路由域
# ---------------------------------------------------------------------------

@router.post(
    "/domains",
    response_model=DomainDetailOut,
    status_code=201,
    summary="创建虚拟路由域",
    tags=["路由域管理"],
)
def create_domain(payload: DomainCreate, store: Store = Depends(get_store)) -> dict:
    snapshot = store.create_domain(payload.name, payload.description)
    return _domain_detail(snapshot, payload.name.strip())


@router.get(
    "/domains",
    summary="列出全部路由域（含本地路由数与导入源顺序）",
    tags=["路由域管理"],
)
def list_domains(store: Store = Depends(get_store)) -> dict:
    snapshot = store.snapshot()
    domains = [
        DomainSummaryOut(**_domain_summary(snapshot, d)).model_dump()
        for _, d in sorted(snapshot.domains.items())
    ]
    return {"count": len(domains), "config_version": snapshot.version, "domains": domains}


@router.get(
    "/domains/{domain}",
    response_model=DomainDetailOut,
    summary="查看单个路由域：本地路由与有序导入源",
    tags=["路由域管理"],
)
def get_domain(domain: str, store: Store = Depends(get_store)) -> dict:
    snapshot = store.snapshot()
    if domain not in snapshot.domains:
        raise ConfigError(
            f"路由域不存在: {domain}", status_code=404, code="domain_not_found"
        )
    return _domain_detail(snapshot, domain)


@router.delete(
    "/domains/{domain}",
    summary="删除路由域，并级联移除其他域对它的导入关系",
    tags=["路由域管理"],
)
def delete_domain(domain: str, store: Store = Depends(get_store)) -> dict:
    snapshot, removed_refs = store.delete_domain(domain)
    return {
        "deleted": domain,
        "config_version": snapshot.version,
        "removed_import_references": [
            {"domain": owner, "source": source} for owner, source in removed_refs
        ],
    }


@router.get(
    "/domains/{domain}/effective-routes",
    summary="查看该域每个前缀的裁决胜出路由（本地优先/导入顺序后的结果）",
    tags=["路由域管理"],
)
def get_effective_routes(domain: str, store: Store = Depends(get_store)) -> dict:
    snapshot = store.snapshot()
    if domain not in snapshot.domains:
        raise ConfigError(
            f"路由域不存在: {domain}", status_code=404, code="domain_not_found"
        )
    return {
        "domain": domain,
        "config_version": snapshot.version,
        "effective_routes": effective_prefix_table(snapshot, domain),
    }


# ---------------------------------------------------------------------------
# 本地路由录入 / 撤回
# ---------------------------------------------------------------------------

@router.get(
    "/domains/{domain}/routes",
    response_model=list[RouteOut],
    summary="列出某域的全部本地 IPv4 路由",
    tags=["本地路由"],
)
def list_routes(domain: str, store: Store = Depends(get_store)) -> list[RouteOut]:
    snapshot = store.snapshot()
    target = snapshot.get_domain(domain)
    if target is None:
        raise ConfigError(
            f"路由域不存在: {domain}", status_code=404, code="domain_not_found"
        )
    return [_route_out(r) for r in target.routes]


@router.put(
    "/domains/{domain}/routes",
    summary="录入或更新一条本地路由（按前缀 upsert；域不存在时自动创建）",
    tags=["本地路由"],
)
def upsert_route(
    domain: str, payload: RouteIn, store: Store = Depends(get_store)
) -> dict:
    snapshot, route, replaced = store.upsert_route(
        domain, payload.prefix, payload.next_hop
    )
    return {
        "domain": domain.strip(),
        "replaced_existing": replaced,
        "config_version": snapshot.version,
        "route": _route_out(route).model_dump(),
    }


@router.post(
    "/domains/{domain}/routes/bulk",
    summary="批量录入本地路由（整批校验、原子生效；mode=replace 可整表替换）",
    tags=["本地路由"],
)
def bulk_routes(
    domain: str, payload: BulkRoutesIn, store: Store = Depends(get_store)
) -> dict:
    routes = [(item.prefix, item.next_hop) for item in payload.routes]
    snapshot, updated = store.bulk_upsert_routes(domain, routes, mode=payload.mode)
    return {
        "domain": updated.name,
        "mode": payload.mode,
        "config_version": snapshot.version,
        "route_count": len(updated.routes),
        "routes": [_route_out(r).model_dump() for r in updated.routes],
    }


@router.delete(
    "/domains/{domain}/routes/{prefix:path}",
    summary="撤回一条本地路由（prefix 为 CIDR，路径中可直接带 /，如 /16）",
    tags=["本地路由"],
)
def delete_route(domain: str, prefix: str, store: Store = Depends(get_store)) -> dict:
    snapshot, removed = store.delete_route(domain, prefix)
    return {
        "deleted": _route_out(removed).model_dump(),
        "domain": domain,
        "config_version": snapshot.version,
    }


# ---------------------------------------------------------------------------
# 导入源顺序 / 导入关系
# ---------------------------------------------------------------------------

@router.put(
    "/domains/{domain}/imports",
    response_model=DomainDetailOut,
    summary="设置可导入源域的有序列表（整体替换；空列表清空导入）",
    tags=["导入关系"],
)
def set_imports(
    domain: str, payload: ImportOrderIn, store: Store = Depends(get_store)
) -> dict:
    snapshot = store.set_imports(domain, payload.sources)
    return _domain_detail(snapshot, domain.strip())


@router.post(
    "/domains/{domain}/imports",
    summary="向导入顺序末尾追加一个源域（导入关系）",
    tags=["导入关系"],
)
def add_import(
    domain: str, payload: ImportSourceIn, store: Store = Depends(get_store)
) -> dict:
    snapshot = store.add_import(domain, payload.source)
    return {
        "domain": domain.strip(),
        "config_version": snapshot.version,
        "import_sources": list(snapshot.domains[domain.strip()].sources),
    }


@router.delete(
    "/domains/{domain}/imports/{source}",
    summary="撤掉一条导入关系（从该域的导入顺序中移除指定源域）",
    tags=["导入关系"],
)
def remove_import(domain: str, source: str, store: Store = Depends(get_store)) -> dict:
    snapshot = store.remove_import(domain, source)
    return {
        "domain": domain.strip(),
        "removed_source": source.strip(),
        "config_version": snapshot.version,
        "import_sources": list(snapshot.domains[domain.strip()].sources),
    }


# ---------------------------------------------------------------------------
# 批查
# ---------------------------------------------------------------------------

def _batch_response(domain: str, destinations: list[str], store: Store) -> BatchLookupOut:
    # 关键：整批只取一次快照，候选表与全部结果都来自同一套配置。
    snapshot = store.snapshot()
    outcomes = resolve_batch(snapshot, domain.strip(), destinations)
    return BatchLookupOut(
        domain=domain.strip(),
        config_version=snapshot.version,
        count=len(outcomes),
        results=[LookupItemOut(**item.to_dict()) for item in outcomes],
    )


@router.post(
    "/lookup/batch",
    response_model=BatchLookupOut,
    summary="按入口域 + 目的地址列表批查命中前缀/来源域/下一跳",
    tags=["批查"],
)
@router.post(
    "/lookup",
    response_model=BatchLookupOut,
    include_in_schema=False,
    summary="批查别名",
    tags=["批查"],
)
def batch_lookup(payload: BatchLookupIn, store: Store = Depends(get_store)) -> BatchLookupOut:
    return _batch_response(payload.domain, payload.destinations, store)


@router.get(
    "/domains/{domain}/lookup",
    response_model=LookupItemOut,
    summary="单地址查路（便于 /docs 或浏览器快速验证）",
    tags=["批查"],
)
def single_lookup(
    domain: str, ip: str, store: Store = Depends(get_store)
) -> LookupItemOut:
    snapshot = store.snapshot()
    outcome = resolve_one(snapshot, domain.strip(), ip)
    return LookupItemOut(**outcome.to_dict())
