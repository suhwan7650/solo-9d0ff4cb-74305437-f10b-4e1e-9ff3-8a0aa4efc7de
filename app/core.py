"""园区备份网段共享 —— 虚拟路由域导入服务的核心领域逻辑。

设计要点
--------
1. 配置以不可变快照 :class:`Snapshot` 表示；写操作在锁内基于当前快照构造
   新快照，校验全部通过后才整体替换引用，因此“错误更新保留原配置”。
2. 查询只读取一次 ``store.snapshot()`` 并在该快照内完成整批解析，因此同一批
   结果一定取自同一套配置；更新只替换引用，不影响进行中的查询。
   每个域的路由表在构造时编成按前缀长度分桶的 :class:`PrefixIndex`；入口域的
   裁决索引 :class:`DomainIndex` 只引用这些共享索引并按需缓存在快照内，
   因此多个入口域导入同一源表不会各复制一份，单地址查找也不扫描整张源表。
   快照被替换后，旧索引仅由仍在用旧快照的在途查询持有，最后一个查询结束即回收。
3. 导入只读取源域的**本地路由**（``Domain.routes``），绝不递归读取源域自己的
   ``sources``，所以导入项不可能被二次转供（无传递导入）。
4. 选路规则：最长前缀匹配；同前缀（掩码与网络号都相同）时本地路由优先，
   其余按入口域配置的源域顺序（列表越靠前优先级越高）。
"""

from __future__ import annotations

import ipaddress
import threading
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Callable, Mapping, Sequence

IPV4_MAX = (1 << 32) - 1


class ConfigError(Exception):
    """配置/查询语义错误，携带 HTTP 状态码与机器可读 code。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        code: str = "config_error",
        details: object | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.details = details


# ---------------------------------------------------------------------------
# 输入规范化与校验
# ---------------------------------------------------------------------------

def validate_domain_name(name: object) -> str:
    """域名（虚拟路由域标识）校验：1..64 字符，不含空白与 URL 保留字符。"""
    if not isinstance(name, str):
        raise ConfigError("路由域名必须是字符串")
    name = name.strip()
    if not name:
        raise ConfigError("路由域名不能为空")
    if len(name) > 64:
        raise ConfigError(f"路由域名过长（最多 64 个字符）: {name!r}")
    if any(ch.isspace() for ch in name):
        raise ConfigError(f"路由域名不能包含空白字符: {name!r}")
    if any(ch in name for ch in ("/", "?", "#", "\\", "%")):
        raise ConfigError(
            f"路由域名不能包含 / ? # \\ % 等字符: {name!r}",
            code="invalid_domain_name",
        )
    if name in (".", ".."):
        raise ConfigError(f"非法路由域名: {name!r}")
    return name


def normalize_prefix(raw: object) -> tuple[str, int, int]:
    """把 CIDR 前缀规范化为 ``(规范字符串, 网络号整数, 掩码长度)``。

    主机位非零时按 ``strict=False`` 归一到网络地址（路由表的常规做法）；
    非法输入抛 :class:`ConfigError`。
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError("IPv4 前缀不能为空，例如 10.0.0.0/16")
    text = raw.strip()
    try:
        net = ipaddress.IPv4Network(text, strict=False)
    except (ValueError, TypeError) as exc:
        raise ConfigError(
            f"非法 IPv4 前缀: {raw!r}（应为 CIDR，例如 10.0.0.0/16）",
            code="invalid_prefix",
        ) from exc
    return str(net), int(net.network_address), net.prefixlen


def normalize_ipv4(raw: object, *, what: str = "IPv4 地址") -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{what}不能为空")
    try:
        return str(ipaddress.IPv4Address(raw.strip()))
    except (ValueError, TypeError) as exc:
        raise ConfigError(
            f"非法 IPv4 {what}: {raw!r}",
            code="invalid_ipv4",
        ) from exc


def ipv4_to_int(ip: str) -> int:
    return int(ipaddress.IPv4Address(ip))


def mask_bits(prefix_len: int) -> int:
    return (IPV4_MAX << (32 - prefix_len)) & IPV4_MAX


# ---------------------------------------------------------------------------
# 不可变配置对象
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Route:
    """一条域内本地 IPv4 路由。同一域内以前缀字符串为唯一键（upsert）。"""

    prefix: str
    network: int
    mask: int
    next_hop: str

    @classmethod
    def create(cls, prefix: object, next_hop: object) -> "Route":
        canonical_prefix, network, mask = normalize_prefix(prefix)
        canonical_nh = normalize_ipv4(next_hop, what="下一跳")
        return cls(
            prefix=canonical_prefix,
            network=network,
            mask=mask,
            next_hop=canonical_nh,
        )

    def contains(self, ip_int: int) -> bool:
        return (ip_int & mask_bits(self.mask)) == self.network


@dataclass(frozen=True, slots=True, weakref_slot=True)
class Domain:
    """一个虚拟路由域：本地路由表 + 有序的可导入源域列表。

    ``index`` 是该域本地路由表的按长度分桶索引，随 ``routes`` 一起构造。
    其他域导入本域时直接共享这个对象，不复制路由表；仅修改 ``sources`` 时
    通过 :meth:`with_sources` 复用原索引（仅修改导入关系/顺序不重建源表索引）。
    """

    name: str
    description: str = ""
    routes: tuple[Route, ...] = ()
    sources: tuple[str, ...] = ()
    index: "PrefixIndex | None" = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if self.index is None:
            object.__setattr__(self, "index", PrefixIndex.build(self.routes))

    def with_routes(self, routes: Sequence[Route]) -> "Domain":
        """替换本地路由表：重建索引。"""
        return replace(self, routes=tuple(routes), index=None)

    def with_sources(self, sources: Sequence[str]) -> "Domain":
        """替换导入源列表/顺序：沿用原索引（不复制也不重建源表索引）。"""
        return replace(self, sources=tuple(sources))


@dataclass(frozen=True, slots=True)
class Snapshot:
    """某一时刻的完整配置；对象不可变，可被任意查询线程安全持有。

    入口域的裁决索引（:class:`DomainIndex`）按需编译并缓存在本快照内。
    快照被替换后，只有仍在使用它的在途查询持有其旧索引；最后一笔查询结束、
    快照引用释放后，旧索引随之回收，不会留在全局缓存中继续占用。
    """

    version: int
    domains: Mapping[str, Domain]
    _plans: dict[str, "DomainIndex"] = field(
        default_factory=dict, compare=False, repr=False
    )
    _plans_lock: threading.Lock = field(
        default_factory=threading.Lock, compare=False, repr=False
    )

    def get_domain(self, name: str) -> Domain | None:
        return self.domains.get(name)

    def plan(self, name: str) -> "DomainIndex":
        """取得入口域的只读裁决索引（在同一快照内只编译一次）。"""
        domain = self.domains.get(name)
        if domain is None:
            raise ConfigError(
                f"入口虚拟路由域不存在: {name}",
                status_code=404,
                code="domain_not_found",
            )
        plan = self._plans.get(name)
        if plan is None:
            with self._plans_lock:
                plan = self._plans.get(name)
                if plan is None:
                    plan = DomainIndex.compile(self.domains, domain)
                    self._plans[name] = plan
        return plan


def make_snapshot(version: int, domains: Mapping[str, Domain]) -> Snapshot:
    return Snapshot(version=version, domains=MappingProxyType(dict(domains)))



# ---------------------------------------------------------------------------
# 配置存储：读写分离 + 写串行化 + 原子替换
# ---------------------------------------------------------------------------

class Store:
    """持有当前快照。

    * ``snapshot()`` 不加锁返回不可变引用，读路径永不被写阻塞；
    * ``update(mutate)`` 在锁内基于当前快照调用 ``mutate`` 构造下一版快照，
      ``mutate`` 抛异常时引用不会被替换（错误更新保留原配置）。
    """

    def __init__(self, snapshot: Snapshot | None = None) -> None:
        self._lock = threading.Lock()
        self._snapshot: Snapshot = snapshot or make_snapshot(0, {})

    def snapshot(self) -> Snapshot:
        return self._snapshot

    def update(self, mutate: Callable[[Snapshot], Snapshot]) -> Snapshot:
        with self._lock:
            current = self._snapshot
            next_snapshot = mutate(current)
            self._snapshot = next_snapshot
            return next_snapshot

    def replace_all(self, domains: Mapping[str, Domain]) -> Snapshot:
        """整表替换（用于重置/播种），版本号单调递增。"""
        with self._lock:
            snapshot = make_snapshot(self._snapshot.version + 1, domains)
            self._snapshot = snapshot
            return snapshot

    # -- 领域操作：每个方法先做输入校验，再在 update 回调内做存在性校验与提交 --

    def create_domain(self, name: object, description: str = "") -> Snapshot:
        domain_name = validate_domain_name(name)

        def mutate(snap: Snapshot) -> Snapshot:
            if domain_name in snap.domains:
                raise ConfigError(
                    f"路由域已存在: {domain_name}",
                    status_code=409,
                    code="domain_exists",
                )
            domains = dict(snap.domains)
            domains[domain_name] = Domain(
                name=domain_name, description=(description or "").strip()
            )
            return make_snapshot(snap.version + 1, domains)

        return self.update(mutate)

    def upsert_route(
        self, domain_name: object, prefix: object, next_hop: object
    ) -> tuple[Snapshot, Route, bool]:
        name = validate_domain_name(domain_name)
        route = Route.create(prefix, next_hop)  # 先校验，失败则完全不动状态
        replaced_holder: list[bool] = []

        def mutate(snap: Snapshot) -> Snapshot:
            domains = dict(snap.domains)
            domain = domains.get(name)
            replaced = False
            if domain is None:
                domain = Domain(name=name)
            routes = list(domain.routes)
            for index, existing in enumerate(routes):
                if existing.prefix == route.prefix:
                    routes[index] = route
                    replaced = True
                    break
            else:
                routes.append(route)
            routes.sort(key=lambda r: (-r.mask, r.prefix, r.next_hop))
            replaced_holder.append(replaced)
            domains[name] = domain.with_routes(routes)
            return make_snapshot(snap.version + 1, domains)

        snapshot = self.update(mutate)
        return snapshot, route, replaced_holder[0]

    def bulk_upsert_routes(
        self,
        domain_name: object,
        routes: Sequence[tuple[object, object]],
        mode: str = "upsert",
    ) -> tuple[Snapshot, Domain]:
        """批量录入。``mode='replace'`` 时整表替换，否则按前缀 upsert。

        所有路由先全部构造/校验通过后才进入提交，任一非法即整体不生效。
        """
        name = validate_domain_name(domain_name)
        if mode not in ("upsert", "replace"):
            raise ConfigError("mode 只能是 upsert 或 replace")
        prepared = [Route.create(prefix, next_hop) for prefix, next_hop in routes]
        if not prepared:
            raise ConfigError("routes 不能为空")

        def mutate(snap: Snapshot) -> Snapshot:
            domains = dict(snap.domains)
            domain = domains.get(name) or Domain(name=name)
            if mode == "replace":
                merged: dict[str, Route] = {r.prefix: r for r in prepared}
            else:
                merged = {r.prefix: r for r in domain.routes}
                for route in prepared:
                    merged[route.prefix] = route
            ordered = tuple(
                sorted(merged.values(), key=lambda r: (-r.mask, r.prefix, r.next_hop))
            )
            domains[name] = domain.with_routes(ordered)
            return make_snapshot(snap.version + 1, domains)

        snapshot = self.update(mutate)
        return snapshot, snapshot.domains[name]

    def delete_route(self, domain_name: object, prefix: object) -> tuple[Snapshot, Route]:
        name = validate_domain_name(domain_name)
        canonical_prefix, _, _ = normalize_prefix(prefix)
        removed_holder: list[Route] = []

        def mutate(snap: Snapshot) -> Snapshot:
            domain = snap.domains.get(name)
            if domain is None:
                raise ConfigError(
                    f"入口路由域不存在: {name}", status_code=404, code="domain_not_found"
                )
            target = next(
                (r for r in domain.routes if r.prefix == canonical_prefix), None
            )
            if target is None:
                raise ConfigError(
                    f"域 {name} 下不存在前缀 {canonical_prefix}",
                    status_code=404,
                    code="route_not_found",
                )
            remaining = [r for r in domain.routes if r.prefix != canonical_prefix]
            removed_holder.append(target)
            domains = dict(snap.domains)
            domains[name] = domain.with_routes(remaining)
            return make_snapshot(snap.version + 1, domains)

        snapshot = self.update(mutate)
        return snapshot, removed_holder[0]

    def set_imports(self, domain_name: object, sources: Sequence[object]) -> Snapshot:
        """整体设置有序导入源列表（顺序即同前缀裁决优先级）。"""
        name = validate_domain_name(domain_name)
        ordered: list[str] = []
        seen: set[str] = set()
        for raw in sources:
            source = validate_domain_name(raw)
            if source == name:
                raise ConfigError(f"路由域 {name} 不能把自身列为导入源")
            if source in seen:
                raise ConfigError(f"导入源顺序中存在重复域: {source}")
            seen.add(source)
            ordered.append(source)

        def mutate(snap: Snapshot) -> Snapshot:
            missing = [s for s in ordered if s not in snap.domains]
            if missing:
                raise ConfigError(
                    "以下导入源域尚未录入（请先创建该域及其本地路由）: "
                    + ", ".join(missing),
                    code="unknown_import_source",
                    details={"missing": missing},
                )
            domains = dict(snap.domains)
            domain = domains.get(name) or Domain(name=name)
            domains[name] = domain.with_sources(ordered)
            return make_snapshot(snap.version + 1, domains)

        return self.update(mutate)

    def add_import(self, domain_name: object, source: object) -> Snapshot:
        name = validate_domain_name(domain_name)
        source_name = validate_domain_name(source)
        if source_name == name:
            raise ConfigError(f"路由域 {name} 不能把自身列为导入源")

        def mutate(snap: Snapshot) -> Snapshot:
            if source_name not in snap.domains:
                raise ConfigError(
                    f"导入源域不存在: {source_name}",
                    status_code=404,
                    code="source_domain_not_found",
                )
            domains = dict(snap.domains)
            domain = domains.get(name) or Domain(name=name)
            if source_name in domain.sources:
                raise ConfigError(
                    f"导入关系已存在: {name} -> {source_name}",
                    status_code=409,
                    code="import_relation_exists",
                )
            domains[name] = domain.with_sources((*domain.sources, source_name))
            return make_snapshot(snap.version + 1, domains)

        return self.update(mutate)

    def remove_import(self, domain_name: object, source: object) -> Snapshot:
        name = validate_domain_name(domain_name)
        source_name = validate_domain_name(source)

        def mutate(snap: Snapshot) -> Snapshot:
            domain = snap.domains.get(name)
            if domain is None:
                raise ConfigError(
                    f"入口路由域不存在: {name}", status_code=404, code="domain_not_found"
                )
            if source_name not in domain.sources:
                raise ConfigError(
                    f"导入关系不存在: {name} -> {source_name}",
                    status_code=404,
                    code="import_relation_not_found",
                )
            domains = dict(snap.domains)
            domains[name] = domain.with_sources(
                s for s in domain.sources if s != source_name
            )
            return make_snapshot(snap.version + 1, domains)

        return self.update(mutate)

    def delete_domain(
        self, name: object
    ) -> tuple[Snapshot, list[tuple[str, str]]]:
        """删除域及其本地路由，并把它从所有域的导入顺序中级联摘除。

        返回被级联移除的引用列表 ``(入口域, 被删源域)``。
        """
        domain_name = validate_domain_name(name)
        removed_refs: list[tuple[str, str]] = []

        def mutate(snap: Snapshot) -> Snapshot:
            if domain_name not in snap.domains:
                raise ConfigError(
                    f"路由域不存在: {domain_name}",
                    status_code=404,
                    code="domain_not_found",
                )
            domains: dict[str, Domain] = {}
            for other_name, other in snap.domains.items():
                if other_name == domain_name:
                    continue
                if domain_name in other.sources:
                    removed_refs.append((other_name, domain_name))
                    other = other.with_sources(
                        s for s in other.sources if s != domain_name
                    )
                domains[other_name] = other
            return make_snapshot(snap.version + 1, domains)

        snapshot = self.update(mutate)
        return snapshot, removed_refs


# ---------------------------------------------------------------------------
# 选路引擎
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True, weakref_slot=True)
class PrefixIndex:
    """一张不可变路由表的按前缀长度分桶索引。

    只依赖路由自身的 ``mask/network/next_hop``，与某个域是否导入它无关，
    因此同一源域的本地表被多个入口域导入时只需一份索引（随 ``Domain``
    对象共享，见 :attr:`Domain.index`）。单地址解析沿 ``lengths`` 由长到短
    逐层查找，每层是一次 ``(ip & mask)`` 哈希定位，工作量只随目的地址实际
    命中的前缀长度层数增长（IPv4 至多 33 层），**不随源表条数线性增长**。
    """

    lengths: tuple[int, ...]  # 出现的掩码长度，降序
    tables: Mapping[int, Mapping[int, Route]]  # 掩码长度 -> {网络号: 路由}

    @classmethod
    def build(cls, routes: Sequence[Route]) -> "PrefixIndex":
        by_length: dict[int, dict[int, Route]] = {}
        for route in routes:
            by_length.setdefault(route.mask, {})[route.network] = route
        return cls(
            lengths=tuple(sorted(by_length, reverse=True)),
            tables=MappingProxyType(
                {
                    mask: MappingProxyType(dict(table))
                    for mask, table in by_length.items()
                }
            ),
        )

    def match(self, ip_int: int, stats: dict[str, int] | None = None) -> Route | None:
        """返回该索引中最长前缀命中的路由；无命中返回 ``None``。"""
        for length in self.lengths:
            if stats is not None:
                stats["probes"] = stats.get("probes", 0) + 1
            route = self.tables[length].get(ip_int & mask_bits(length))
            if route is not None:
                return route
        return None


@dataclass(frozen=True, slots=True)
class ImportedSource:
    """入口域导入的一个源域：导入顺序下标 + 源域名 + 共享的本地表索引。"""

    order: int
    name: str
    index: PrefixIndex


@dataclass(frozen=True, slots=True)
class DomainIndex:
    """入口域的可复用裁决索引。

    本地表索引与每个源域索引都是共享对象：多个入口域导入同一源域时只引用
    同一份 :class:`PrefixIndex`，不会为每个入口复制整张源表。
    """

    domain: str
    local: PrefixIndex
    imported: tuple[ImportedSource, ...]
    lengths: tuple[int, ...]  # 所有导入源域出现过的掩码长度，降序

    @classmethod
    def compile(
        cls, domains: Mapping[str, Domain], domain: Domain
    ) -> "DomainIndex":
        imported: list[ImportedSource] = []
        lengths: set[int] = set()
        for order, source_name in enumerate(domain.sources):
            source = domains.get(source_name)
            if source is None:
                # 删除域会级联清理引用；防御性跳过悬空引用。
                continue
            imported.append(
                ImportedSource(order=order, name=source.name, index=source.index)
            )
            lengths.update(source.index.lengths)
        return cls(
            domain=domain.name,
            local=domain.index,
            imported=tuple(imported),
            lengths=tuple(sorted(lengths, reverse=True)),
        )

    def lookup(
        self, ip_int: int, stats: dict[str, int] | None = None
    ) -> Candidate | None:
        """按选路规则解析一个地址，返回胜出候选。

        本地路由（``tier=0``）在同前缀长度上优先；导入路由只在比本地命中更长
        的前缀层上可能胜出。因此先取本地最长命中作为下界，再按掩码由长到短
        扫描导入源的共享索引：首个有命中的长度层就是该地址的最长匹配长度，
        层内按导入顺序取第一个命中的源。
        """
        local_route = self.local.match(ip_int, stats)
        floor = local_route.mask if local_route is not None else -1
        for length in self.lengths:
            if length <= floor:
                break
            mask = mask_bits(length)
            for source in self.imported:
                if stats is not None:
                    stats["probes"] = stats.get("probes", 0) + 1
                table = source.index.tables.get(length)
                if table is None:
                    continue
                route = table.get(ip_int & mask)
                if route is not None:
                    # 同长度层内导入顺序靠前的源优先。
                    return _candidate(route, source.name, "imported", source.order)
        if local_route is not None:
            return _candidate(local_route, self.domain, "local", -1)
        return None


def _candidate(
    route: Route, source_domain: str, origin: str, source_order: int
) -> Candidate:
    return Candidate(
        prefix=route.prefix,
        prefix_length=route.mask,
        network=route.network,
        next_hop=route.next_hop,
        source_domain=source_domain,
        origin=origin,
        source_order=source_order,
    )


@dataclass(frozen=True, slots=True)
class Candidate:
    """一条可参与裁决的路由候选（已标注来源域与来源层级）。"""

    prefix: str
    prefix_length: int
    network: int
    next_hop: str
    source_domain: str
    origin: str  # "local" | "imported"
    source_order: int  # 本地为 -1；导入为源域在导入顺序中的下标

    @property
    def mask(self) -> int:
        return mask_bits(self.prefix_length)

    def contains(self, ip_int: int) -> bool:
        return (ip_int & self.mask) == self.network

    def rank_key(self) -> tuple[int, int, int]:
        # 掩码越长越优先（用负掩码做升序）；同前缀时本地(tier=0)先于导入(tier=1)；
        # 同为导入时按导入顺序下标升序。
        tier = 0 if self.origin == "local" else 1
        order = 0 if self.origin == "local" else self.source_order
        return (-self.prefix_length, tier, order)


@dataclass(frozen=True, slots=True)
class LookupOutcome:
    destination: str
    reachable: bool
    prefix: str | None = None
    prefix_length: int | None = None
    source_domain: str | None = None
    origin: str | None = None
    next_hop: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "destination": self.destination,
            "reachable": self.reachable,
            "prefix": self.prefix,
            "prefix_length": self.prefix_length,
            "source_domain": self.source_domain,
            "origin": self.origin,
            "next_hop": self.next_hop,
            "reason": self.reason,
        }


def collect_candidates(snapshot: Snapshot, domain_name: str) -> list[Candidate]:
    """线性收集入口域全部候选（保留作小规模校验/对照基线）。

    在线查询不再走这里，而是走 :meth:`Snapshot.plan` 的共享前缀索引。
    导入候选只遍历源域的 ``routes``（源域本地路由），不遍历源域的
    ``sources`` —— imported routes are never re-exported（无传递导入）。
    """
    domain = snapshot.get_domain(domain_name)
    if domain is None:
        raise ConfigError(
            f"入口虚拟路由域不存在: {domain_name}",
            status_code=404,
            code="domain_not_found",
        )
    candidates: list[Candidate] = []
    for route in domain.routes:
        candidates.append(_candidate(route, domain.name, "local", -1))
    for order, source_name in enumerate(domain.sources):
        source = snapshot.get_domain(source_name)
        if source is None:
            continue
        for route in source.routes:  # 仅源域本地路由，不递归
            candidates.append(_candidate(route, source.name, "imported", order))
    return candidates


def select_best(candidates: Sequence[Candidate], ip_int: int) -> Candidate | None:
    """线性扫描版裁决（保留作小规模校验/对照用；在线查路走索引）。"""
    best: Candidate | None = None
    best_key: tuple[int, int, int] | None = None
    for candidate in candidates:
        if not candidate.contains(ip_int):
            continue
        key = candidate.rank_key()
        if best_key is None or key < best_key:
            best, best_key = candidate, key
    return best


def resolve_one(
    snapshot: Snapshot,
    domain_name: str,
    destination: object,
    *,
    candidates: Sequence[Candidate] | None = None,
    plan: DomainIndex | None = None,
    stats: dict[str, int] | None = None,
) -> LookupOutcome:
    """解析单个地址。

    默认走快照内共享的索引 ``plan``；传入 ``candidates`` 时退回线性扫描
    （保留兼容旧调用与对照测试）。``stats`` 可选收集索引探测次数，
    只用于工作量对照，不影响结果。
    """
    ip_text = normalize_ipv4(destination, what="目的地址")
    ip_int = ipv4_to_int(ip_text)
    if candidates is not None:
        best = select_best(candidates, ip_int)
    else:
        if plan is None:
            plan = snapshot.plan(domain_name)
        best = plan.lookup(ip_int, stats)
    if best is None:
        return LookupOutcome(
            destination=ip_text,
            reachable=False,
            reason="no matching prefix in local or imported source routes",
        )
    return LookupOutcome(
        destination=ip_text,
        reachable=True,
        prefix=best.prefix,
        prefix_length=best.prefix_length,
        source_domain=best.source_domain,
        origin=best.origin,
        next_hop=best.next_hop,
    )


def resolve_batch(
    snapshot: Snapshot, domain_name: str, destinations: Sequence[object]
) -> list[LookupOutcome]:
    """整批解析：索引只编译一次，且全程使用同一个快照。

    每个地址的解析只查 ``(ip & mask)`` 分桶表，工作量与源表条数无关。
    """
    if not destinations:
        raise ConfigError("destinations 不能为空", code="empty_batch")
    # 与原实现一致：先确认入口域存在（404 优先），再整批校验目的地址。
    plan = snapshot.plan(domain_name)
    # 先统一校验全部目的地址，任一非法则整批 400，不返回半批结果。
    normalized = [normalize_ipv4(dest, what="目的地址") for dest in destinations]
    return [resolve_one(snapshot, domain_name, ip, plan=plan) for ip in normalized]


def effective_prefix_table(snapshot: Snapshot, domain_name: str) -> list[dict[str, object]]:
    """返回该域每个前缀的裁决胜出路由（同前缀按 本地 > 导入顺序）。

    直接复用各域已建的索引（去重后的前缀集合），不复制路由表。
    """
    plan = snapshot.plan(domain_name)
    winners: dict[str, Candidate] = {}
    tables: list[tuple[str, int, PrefixIndex]] = [
        (plan.domain, -1, plan.local)
    ]
    for source in plan.imported:
        tables.append((source.name, source.order, source.index))
    for source_name, order, index in tables:
        for length in index.lengths:
            for route in index.tables[length].values():
                candidate = _candidate(
                    route, source_name, "local" if order < 0 else "imported", order
                )
                current = winners.get(candidate.prefix)
                if current is None or candidate.rank_key()[1:] < current.rank_key()[1:]:
                    # 同一前缀掩码相同，只需比较 tier 与导入顺序。
                    winners[candidate.prefix] = candidate
    table = [
        {
            "prefix": c.prefix,
            "prefix_length": c.prefix_length,
            "source_domain": c.source_domain,
            "origin": c.origin,
            "next_hop": c.next_hop,
        }
        for c in winners.values()
    ]
    table.sort(key=lambda row: (-int(row["prefix_length"]), str(row["prefix"])))
    return table
