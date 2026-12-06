"""Pydantic 请求/响应模型（OpenAPI /docs 的数据契约）。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

from .core import ConfigError, validate_domain_name


def _check_domain_name(value: str) -> str:
    try:
        return validate_domain_name(value)
    except ConfigError as exc:
        raise ValueError(exc.message) from exc


class DomainCreate(BaseModel):
    name: str = Field(
        min_length=1,
        max_length=64,
        description="虚拟路由域标识，如 vrf-office；不含空白与 / ? #",
        examples=["vrf-office"],
    )
    description: str = Field(default="", max_length=500, examples=["办公虚拟路由域"])

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _check_domain_name(value)


class RouteIn(BaseModel):
    prefix: str = Field(
        description="IPv4 CIDR 前缀，主机位会被归一到网络地址",
        examples=["10.10.0.0/16"],
    )
    next_hop: str = Field(
        description="下一跳 IPv4 地址",
        examples=["10.10.0.254"],
    )


class BulkRoutesIn(BaseModel):
    routes: list[RouteIn] = Field(min_length=1, max_length=500)
    mode: Literal["upsert", "replace"] = Field(
        default="upsert",
        description="upsert=按前缀合并；replace=用本批列表整体替换该域本地路由表",
    )


class ImportOrderIn(BaseModel):
    sources: list[str] = Field(
        min_length=0,
        max_length=64,
        description=(
            "可导入源域的有序列表；列表顺序即同前缀裁决优先级（越前越高）。"
            "传空列表表示清空全部导入关系。源域必须已存在，且不能包含自身、不能重复。"
        ),
        examples=[["backup-core", "backup-peer"]],
    )

    @field_validator("sources")
    @classmethod
    def _validate_sources(cls, value: list[str]) -> list[str]:
        return [_check_domain_name(item) for item in value]


class ImportSourceIn(BaseModel):
    source: str = Field(min_length=1, max_length=64, examples=["backup-core"])

    @field_validator("source")
    @classmethod
    def _validate_source(cls, value: str) -> str:
        return _check_domain_name(value)


class BatchLookupIn(BaseModel):
    domain: str = Field(
        min_length=1, max_length=64, description="入口（查询所在）虚拟路由域"
    )
    destinations: list[str] = Field(
        min_length=1,
        max_length=1000,
        description="待批查的 IPv4 目的地址列表；整批共用同一配置快照",
        examples=[["10.10.2.7", "192.168.100.7", "8.8.8.8"]],
    )

    @field_validator("domain")
    @classmethod
    def _validate_domain(cls, value: str) -> str:
        return _check_domain_name(value)


# ---- 响应模型 ----


class RouteOut(BaseModel):
    prefix: str
    prefix_length: int
    next_hop: str


class DomainSummaryOut(BaseModel):
    name: str
    description: str
    route_count: int
    import_sources: list[str]


class DomainDetailOut(DomainSummaryOut):
    routes: list[RouteOut]


class LookupItemOut(BaseModel):
    destination: str
    reachable: bool
    prefix: str | None = None
    prefix_length: int | None = None
    source_domain: str | None = None
    origin: Literal["local", "imported"] | None = None
    next_hop: str | None = None
    reason: str | None = None


class BatchLookupOut(BaseModel):
    domain: str
    config_version: int = Field(description="本批结果所取自的配置快照版本")
    count: int
    results: list[LookupItemOut]


class HealthOut(BaseModel):
    status: str
    service: str
    version: str
    config_version: int
