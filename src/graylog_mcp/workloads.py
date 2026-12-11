"""Configured operation sources. Every metric is aggregated over the selected raw values, never averaged p95s."""

from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from typing import Any
from urllib.parse import urlsplit

from graylog_mcp.backends.base import COUNT, Metric
from graylog_mcp.client import GraylogError
from graylog_mcp.config import Workload, workload_dict
from graylog_mcp.explorer import (
    MAX_TOP,
    PERCENTILES,
    Scope,
    _scaled,
    any_of,
    epoch_ms,
    gate,
    grouped_counts,
    nothing,
    open_scope,
    trend_counts,
)
from graylog_mcp.timerange import choose_interval
from graylog_mcp.tools import App, ToolInputError, _sample, and_queries, escape_field, phrase

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
MAX_RAW = 500
MAX_LINE = 200  # characters of a message-text sample shown for a source that needs an extractor
MAX_BUCKETS = 120  # the interval aims at 60; a range wider than the longest interval allows is cut to the newest
IDENTITY = ("service", "method", "operation")
MAX_STATUS = 100  # distinct status values read for the mix; any beyond them count as "other"
MAX_CODES = 10
HOT_SHARE = 0.5  # a function is hot when its p95 is at least this share of its parent operation's p95
MAX_PARENT_SOURCES = 4  # operation sources counted (a search each) to find the parent operation when none is named
REDACTED_NOTE = "The values of this operation are redacted, so it cannot be selected."


def normalize_route(value: str) -> str:
    path = urlsplit(value).path if "://" in value or value.startswith("//") else value.split("?", 1)[0].split("#", 1)[0]
    return "/".join("{uuid}" if _UUID.fullmatch(p) else "{id}" if p.isdigit() else p for p in path.split("/"))


def operation_key(service: str, method: str, operation: str) -> str:
    def part(value: str) -> str:
        return json.dumps(value, ensure_ascii=False) if re.search(r'[\s"\\]', value) else value

    return " ".join([*(part(v) for v in (service, method) if v), operation])


def _status_failure(source: Workload) -> str | None:
    if status := source.fields.get("status"):
        return f"{escape_field(status)}:[500 TO 599]"
    if ok := source.fields.get("ok"):
        return f"{escape_field(ok)}:(false OR 0)"
    return None


def failure_classes(source: Workload) -> dict[str, str]:
    """The failure query of each class the source defines. Without a failure table, the status rule is the only
    class ("technical"); with one, the status rule still stands for "technical" unless the table sets that class."""
    classes = dict(source.failure)
    if "technical" not in classes and (rule := _status_failure(source)):
        classes = {"technical": rule, **classes}
    return classes


def errors(source: Workload) -> str | None:
    """Every failed request of the source, whatever its class: what err % and the error rules count."""
    classes = list(failure_classes(source).values())
    if len(classes) > 1:
        return " OR ".join(f"({q})" for q in classes)
    return classes[0] if classes else None


def metrics(source: Workload) -> list[Metric]:
    out = [COUNT, Metric("max", "timestamp")]
    if latency := source.fields.get("latency"):
        out += [Metric("percentile", latency, p) for p in PERCENTILES]
        out.append(Metric("sum", latency))
    return out


def summary(source: Workload, values: dict[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {
        "count": int(values.get(COUNT.name) or 0),
        "last_ts": epoch_ms(values.get("max(timestamp)")),
    }
    if latency := source.fields.get("latency"):
        scale = 1000 if source.latency_unit == "s" else 1
        item["latency_ms"] = {
            f"p{p}": _scaled(values.get(Metric("percentile", latency, p).name), scale) for p in PERCENTILES
        }
        item["sum_ms"] = _scaled(values.get(Metric("sum", latency).name), scale)
    return item


def redact_row(s: Scope, source: Workload, item: dict[str, Any]) -> None:
    """Mask the identity of one operation row and drop its replay query when anything in it is sensitive."""
    fields = source.fields
    original = [item[r] for r in IDENTITY]
    for role in IDENTITY:
        item[role] = s.redact(fields.get(role), item[role])
    item["key"] = operation_key(item["service"], item["method"], item["operation"])
    sensitive = any(s.app.redactor.is_sensitive_field(fields[r]) for r in IDENTITY if r in fields) or original != [
        item[r] for r in IDENTITY
    ]
    item["query"] = None if sensitive else s.app.redactor.value(item["query"])
    for key in ("failure_query", "failure_queries"):
        if key in item:
            item[key] = s.app.redactor.value(item[key])


async def source_breakdown(
    s: Scope,
    source: Workload,
    top: int,
    service: str | None = None,
    trend: bool = False,
    slow: bool = True,
    raw_cap: int | None = None,
) -> dict[str, Any]:
    """The busiest operations of one source. ``trend`` adds two searches however many operations: the requests per
    time bucket and the change against the same window a day earlier (``trend`` of each row, ``trend`` of the part).
    ``slow=False`` leaves out the counts over each slow threshold. ``raw_cap`` is how many raw values are read (five
    per operation asked for, by default): routes with ids in them need many to be counted whole."""
    fields = source.fields
    operation = fields["operation"]
    q = and_queries(s.query, source.query)
    if service:
        if not fields.get("service"):
            return {"source": source.name, "kind": source.kind, "rows": [], "note": "source has no service field"}
        q = and_queries(q, f"{escape_field(fields['service'])}:{phrase(service)}")
    roles = [r for r in IDENTITY if r in fields]
    cap = min(MAX_RAW, raw_cap or top * 5)
    raw = await s.aggregate(q, [fields[r] for r in roles], cap + 1, [COUNT])
    if raw.sampled is not None:
        raise ToolInputError(f"{source.name}: operation fields must support exact terms aggregations; add an extractor")
    rows, missing = raw.split_missing()
    clipped = len(rows) > cap
    groups: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    identities: dict[tuple[str, str, str], list[tuple[str, ...]]] = defaultdict(list)
    counts: dict[tuple[str, str, str], int] = defaultdict(int)
    for row in rows[:cap]:
        values = dict(zip(roles, (str(k) for k in row.keys), strict=True))
        route = normalize_route(values["operation"]) if source.normalize else values["operation"]
        key = (values.get("service", ""), values.get("method", ""), route)
        groups[key].append(values["operation"])
        identities[key].append(tuple(str(k) for k in row.keys))
        counts[key] += int(row.values.get(COUNT.name) or 0)
    shown = sorted(groups, key=lambda k: -counts[k])[:top]

    def selected_query(key: tuple[str, str, str]) -> str:
        svc, method, _route = key
        return and_queries(
            q,
            any_of(operation, groups[key]),
            f"{escape_field(fields['service'])}:{phrase(svc)}" if "service" in fields else None,
            f"{escape_field(fields['method'])}:{phrase(method)}" if "method" in fields else None,
        )

    queries = {key: selected_query(key) for key in shown}
    over = []
    if slow and (latency := fields.get("latency")):
        scale = 1000 if source.latency_unit == "s" else 1
        over = [(t, f"{escape_field(latency)}:>={t / scale:g}") for t in s.gl.cfg.slow_ms]
    # Batch errors and slow counts over every selected raw identity. Percentiles still need
    # one aggregation per normalized template: merging raw percentiles would be incorrect.
    selected = " OR ".join(f"({query})" for query in queries.values())
    identity_fields, wanted = [fields[r] for r in roles], sum(len(identities[key]) for key in shown)
    failed = errors(source)
    # One more count per class only when there is more than one; a single class is the error count itself.
    classes = failure_classes(source)
    split = list(classes.items()) if len(classes) > 1 else []
    conditions = [failed, *(query for _, query in split), *(clause for _, clause in over)]
    found, moved = (
        await asyncio.gather(
            grouped_counts(s, selected, identity_fields, wanted, conditions),
            # An id in a route is another raw value in every period, so with normalized routes the baseline reads the
            # busiest routes of the source like the first aggregation does and adds them up per template. Without
            # normalization the raw values are the same in both periods and are counted exactly.
            trend_counts(s, selected, identity_fields, wanted, *((q, cap + 1) if source.normalize else ()))
            if trend
            else nothing(),
        )
        if shown
        else ([None] * len(conditions), None)
    )
    class_counts, slow_counts = found[1 : 1 + len(split)], found[1 + len(split) :]
    earlier: dict[tuple[str, str, str], int] = defaultdict(int)
    for identity, n in (moved.before if moved else {}).items():
        values = dict(zip(roles, identity, strict=True))
        route = normalize_route(values["operation"]) if source.normalize else values["operation"]
        earlier[(values.get("service", ""), values.get("method", ""), route)] += n
    sem = asyncio.Semaphore(4)
    notes: set[str] = set()

    async def one(key: tuple[str, str, str]) -> dict[str, Any]:
        svc, method, route = key
        async with sem:
            agg = await s.aggregate(queries[key], [], 1, metrics(source))
        if agg.note:
            notes.add(agg.note)

        def count(values: dict[tuple[str, ...], int] | None) -> int | None:
            return sum(values.get(identity, 0) for identity in identities[key]) if values is not None else None

        bad = count(found[0])
        item = summary(source, agg.rows[0].values if agg.rows else {})
        from graylog_mcp.monitors import route_filter

        drill_query = and_queries(
            q,
            route_filter(operation, route, source.normalize),
            f"{escape_field(fields['service'])}:{phrase(svc)}" if "service" in fields else None,
            f"{escape_field(fields['method'])}:{phrase(method)}" if "method" in fields else None,
        )

        def pct(n: int | None) -> float | None:
            return round(100 * n / item["count"], 2) if n is not None and item["count"] else None

        by_class = {name: count(values) for (name, _), values in zip(split, class_counts, strict=True)}
        return {
            **item,
            "key": operation_key(*key),
            "service": svc,
            "method": method,
            "operation": route,
            "errors": bad,
            "error_pct": pct(bad),
            **(
                {"errors_by_class": by_class, "error_pct_by_class": {k: pct(n) for k, n in by_class.items()}}
                if split
                else {}
            ),
            "query": drill_query,
            # The lines behind the error count, so a drill-down shows the failures this table counted.
            "failure_query": failed,
            **({"failure_queries": dict(split)} if split else {}),
            "raw_values": groups[key],
            "slow": {str(t): count(values) for (t, _), values in zip(over, slow_counts, strict=True)},
            **({"trend": moved.row(identities[key], item["count"], earlier[key])} if moved else {}),
        }

    out = await asyncio.gather(*(one(key) for key in shown))
    # Field-aware redaction happens before these rows reach either the admin or a model.
    for item in out:
        item["raw_values"] = [s.redact(operation, v) for v in item["raw_values"]]
        redact_row(s, source, item)
    return {
        "source": source.name,
        "kind": source.kind,
        "rows": out,
        "more": clipped or len(groups) > top,
        "raw_values_capped": clipped,
        "without_field": missing,
        "covered": sum(r["count"] for r in out),
        "note": " ".join(sorted(notes)) or None,
        **({"trend": {**moved.meta(), "capped": source.normalize and len(moved.before) > cap}} if moved else {}),
    }


async def parent_figures(
    s: Scope, parent: str, service: str | None, method: str | None, source: str | None
) -> tuple[dict[str, Any] | None, str | None]:
    """The requests and p95 of the operation whose functions are listed, over the same window, read from its own
    source: one aggregation per candidate source (the named one, else every operation source, at most
    ``MAX_PARENT_SOURCES``); the source with the most requests answers. Without figures, the reason why."""
    configured = [w for w in s.gl.cfg.workloads if not source or w.name == source]
    if source and not configured:
        raise ToolInputError(f"unknown operation source {source!r}")
    if source and configured[0].kind == "function":
        raise ToolInputError(f"{source!r} is not an operation source")
    candidates = [w for w in configured if w.kind != "function"]
    selected = [(w, *_operation_query(s, w, parent, service or "", method or "")) for w in candidates]
    queries = [(w, q) for w, q, _ in selected if q]
    if not candidates:
        return None, "No operation source is configured, so calls per request are unknown."
    if len(queries) > MAX_PARENT_SOURCES:
        return None, (
            f"The operation could be counted in {len(queries)} sources; name one to see calls per request "
            f"(at most {MAX_PARENT_SOURCES} are tried)."
        )
    found = await asyncio.gather(*(s.aggregate(q, [], 1, metrics(w)) for w, q in queries))
    best: dict[str, Any] | None = None
    for (w, _), agg in zip(queries, found, strict=True):
        item = summary(w, agg.rows[0].values if agg.rows else {})
        if item["count"] and (best is None or item["count"] > best["count"]):
            best = {"source": w.name, "count": item["count"], "p95_ms": (item.get("latency_ms") or {}).get("p95")}
    if best:
        return best, None
    if queries:
        return None, "No request of this operation in the window, so calls per request are unknown."
    return None, next(reason for _, _, reason in selected if reason)


def function_tree(order: list[str], caller: dict[str, str]) -> list[tuple[str, int]]:
    """The functions in call order with their depth: each function under its caller, a function without a caller
    (or whose caller is not listed) at depth 0. Siblings keep the order given. A call cycle is cut where it is
    entered, so every function appears exactly once."""
    children: dict[str, list[str]] = defaultdict(list)
    roots: list[str] = []
    for name in order:
        (children[caller[name]] if name in caller else roots).append(name)
    out: list[tuple[str, int]] = []
    seen: set[str] = set()

    def walk(name: str, depth: int) -> None:
        seen.add(name)
        out.append((name, depth))
        for child in children[name]:
            if child not in seen:
                walk(child, depth + 1)

    for name in [*roots, *order]:
        if name not in seen:
            walk(name, 0)
    return out


def deepest_hot(tree: list[tuple[str, int]], hot: set[str]) -> set[str]:
    """The hot functions with no hot function below them (the deeper rows that follow one in ``function_tree``
    order): a slow caller is slow because of its slow callee, so only the callee is marked."""
    out = set()
    for i, (name, depth) in enumerate(tree):
        if name not in hot:
            continue
        j = i + 1
        while j < len(tree) and tree[j][1] > depth and tree[j][0] not in hot:
            j += 1
        if not (j < len(tree) and tree[j][1] > depth):
            out.add(name)
    return out


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


async def function_part(
    s: Scope,
    w: Workload,
    parent: str,
    service: str | None,
    method: str | None,
    top: int,
    figures: dict[str, Any] | None,
    figures_note: str | None,
) -> dict[str, Any]:
    """The functions of one function source called under an operation: figures per function, calls per request
    and hot marks, as a call tree when the source maps ``parent_function``. A source with a failure rule costs one
    search more (and one per class when there are several): the failed calls of the listed functions."""
    from graylog_mcp.monitors import route_filter

    child, parent_field = function_fields(w) or ("", "")
    clauses = [s.query, w.query, route_filter(parent_field, parent, True)]
    asked = {"service": service, "method": method}
    # A query that replays one function would repeat what the redactor hides, so it is left out then.
    hidden = (
        s.redact(parent_field, parent) != parent
        or any(v and s.redact(w.fields.get(r), v) != v for r, v in asked.items())
        or any(s.app.redactor.is_sensitive_field(f) for f in (child, parent_field))
    )
    notes = []
    if service and "service" in w.fields:
        clauses.append(f"{escape_field(w.fields['service'])}:{phrase(service)}")
    elif service:
        notes.append("This function source has no service field; functions are joined by parent route only.")
    if method and "method" in w.fields:
        clauses.append(f"{escape_field(w.fields['method'])}:{phrase(method)}")
    elif method:
        notes.append("No method field; all methods sharing this parent are included.")
    q = and_queries(*clauses)
    caller_field = w.fields.get("parent_function")

    async def read_callers() -> Any:
        if not caller_field:
            return None
        try:
            edges = await s.aggregate(q, [child, caller_field], top + 1, [COUNT])
        except GraylogError as exc:  # the functions are still worth showing, just not as a tree
            notes.append(f"Callers could not be read ({str(exc)[:150]}); the functions are listed flat.")
            return None
        if edges.sampled is not None:
            notes.append(
                "The parent_function field must support exact terms aggregations; the functions are listed flat."
            )
            return None
        return edges

    agg, edges = await asyncio.gather(s.aggregate(q, [child], top + 1, metrics(w)), read_callers())
    if agg.sampled is not None:
        raise ToolInputError(f"{w.name}: function field must support exact terms aggregations")
    if agg.note:
        notes.append(agg.note)
    rows, missing = agg.split_missing()
    items = {str(r.keys[0]): summary(w, r.values) for r in rows[:top]}
    names = list(items)
    failed = errors(w)
    classes = failure_classes(w)
    split = list(classes.items()) if len(classes) > 1 else []
    found = (
        await grouped_counts(
            s, and_queries(q, any_of(child, names)), [child], len(names) + 1, [failed, *(c for _, c in split)]
        )
        if names and failed
        else [None] * (1 + len(split))
    )

    def failures(name: str) -> dict[str, Any]:
        count = items[name]["count"]

        def pct(n: int | None) -> float | None:
            return round(100 * n / count, 2) if n is not None and count else None

        bad, *per_class = [None if values is None else values.get((name,), 0) for values in found]
        replay = (
            None if hidden or s.redact(child, name) != name else and_queries(q, f"{escape_field(child)}:{phrase(name)}")
        )
        out: dict[str, Any] = {"errors": bad, "error_pct": pct(bad), "query": replay, "failure_query": failed}
        if split:
            by_class = {kind: n for (kind, _), n in zip(split, per_class, strict=True)}
            out.update(
                errors_by_class=by_class,
                error_pct_by_class={k: pct(n) for k, n in by_class.items()},
                failure_queries=dict(split),
            )
        return out

    caller: dict[str, str] = {}
    called: set[str] = set()
    if edges is not None:
        # Most frequent caller first; a caller that is not listed (a wrapper that logs no function line, or one
        # beyond the top) leaves the function at depth 0.
        for edge in edges.split_missing()[0]:
            fn, by = str(edge.keys[0]), str(edge.keys[1])
            if fn in items and by != fn:
                called.add(fn)
                if by in items:
                    caller.setdefault(fn, by)
        names.sort(key=lambda n: -(items[n].get("sum_ms") or 0))
    tree = function_tree(names, caller) if edges is not None else [(n, 0) for n in names]
    if orphans := len(called - caller.keys()):
        notes.append(
            f"{_plural(orphans, 'function is', 'functions are')} called from outside this list (a caller that logs "
            "no function line, or one beyond the top) and shown at the top level."
        )
    if any(depth == 0 and name in caller for name, depth in tree):
        notes.append("A call cycle between functions was cut at its first function.")
    parent_p95 = figures["p95_ms"] if figures else None
    slow = {
        n
        for n, item in items.items()
        if parent_p95
        and (p95 := (item.get("latency_ms") or {}).get("p95")) is not None
        and p95 >= HOT_SHARE * parent_p95
    }
    hot = deepest_hot(tree, slow)
    calls = figures["count"] if figures else None
    out_rows = [
        {
            "function": s.redact(child, name),
            "caller": s.redact(caller_field, caller[name]) if name in caller and caller_field else None,
            "depth": depth,
            **items[name],
            **failures(name),
            "calls_per_request": round(items[name]["count"] / calls, 2) if calls else None,
            "hot": name in hot,
        }
        for name, depth in tree
    ]
    if figures_note:
        notes.append(figures_note)
    return {
        "source": w.name,
        "kind": "function",
        "more": len(rows) > top,
        "without_field": missing,
        "note": " ".join(notes) or None,
        "parent": figures,
        "rows": out_rows,
    }


async def breakdown(
    app: App,
    instance: str | None = None,
    query: str | None = None,
    streams: str | None = None,
    range: str | None = "1h",
    from_time: str | None = None,
    to_time: str | None = None,
    top: int = 20,
    level: str = "operation",
    service: str | None = None,
    source: str | None = None,
    parent: str | None = None,
    method: str | None = None,
    trend: bool = False,
    parent_source: str | None = None,
) -> dict[str, Any]:
    """The busiest operations of every source (``level="operation"``), or the functions called by one operation
    (``level="function"``, ``parent`` its route). Functions come with calls per request and a ``hot`` mark when their
    p95 is at least ``HOT_SHARE`` of the operation's and no function below them is, which costs one search more (the
    operation's own count and p95, from ``parent_source`` or else every operation source, at most
    ``MAX_PARENT_SOURCES``); a source mapping ``parent_function`` costs one more per source and its functions come
    as a tree (``depth``, ``caller``), else ``depth`` is 0."""
    if level not in ("operation", "function"):
        raise ToolInputError("level must be operation or function")
    s = await open_scope(app, instance, query, streams, range, from_time, to_time)
    top = max(1, min(int(top), MAX_TOP))
    sources = [w for w in s.gl.cfg.workloads if not source or w.name == source]
    if source and not sources:
        raise ToolInputError(f"unknown operation source {source!r}")
    async with gate(s.gl):
        if level == "operation":
            parts = await asyncio.gather(
                *(source_breakdown(s, w, top, service, trend) for w in sources if w.kind != "function")
            )
        else:
            if not parent:
                raise ToolInputError("function level requires parent (a raw parent operation value)")
            workable = [w for w in sources if function_fields(w)]
            figures, figures_note = (
                await parent_figures(s, parent, service, method, parent_source) if workable else (None, None)
            )
            parts = [await function_part(s, w, parent, service, method, top, figures, figures_note) for w in workable]
    return app.redactor.value({**s.header(), "level": level, "configured": bool(s.gl.cfg.workloads), "sources": parts})


def function_fields(source: Workload) -> tuple[str, str] | None:
    """The field naming the function and the field joining it to its parent operation, or ``None`` when the
    source cannot list the functions of an operation."""
    child = source.fields.get("child") or (source.fields["operation"] if source.kind == "function" else None)
    parent = source.fields.get("parent") or (source.fields["operation"] if source.fields.get("child") else None)
    return (child, parent) if child and parent else None


def _latency(source: Workload, values: dict[str, Any]) -> dict[str, float | None] | None:
    if not (latency := source.fields.get("latency")):
        return None
    scale = 1000 if source.latency_unit == "s" else 1
    return {f"p{p}": _scaled(values.get(Metric("percentile", latency, p).name), scale) for p in PERCENTILES}


def status_class(value: Any) -> str:
    try:
        return f"{int(float(str(value))) // 100}xx"
    except (ValueError, OverflowError):
        return "other"


def status_mix(source: Workload, result: Any, total: int) -> dict[str, int] | None:
    """Requests per status class (2xx to 5xx); ``other`` is every request without a status in those classes, such as
    a missing or textual value or a rarer status than the first ``MAX_STATUS`` values. ``None`` when the source maps
    no status field."""
    if not source.fields.get("status") or result is None:
        return None
    rows, _ = result.split_missing()
    mix = {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0}
    for row in rows:
        if (cls := status_class(row.keys[0])) in mix:
            mix[cls] += int(row.values.get(COUNT.name) or 0)
    return {**mix, "other": max(0, total - sum(mix.values()))}


def error_codes(
    s: Scope, source: Workload, result: Any, by_class: dict[str, dict[tuple[str, ...], int] | None] | None = None
) -> tuple[list[dict[str, Any]] | None, bool]:
    """The most frequent values of the code field over the requests that have one, and whether more exist. Values go
    through the redactor first, so values it masks to the same text are added together. ``by_class`` (the counts of
    each failure class by code) adds ``classes``: the failed requests of the code per class, left out at zero."""
    if result is None:
        return None, False
    rows, _ = result.split_missing()
    merged: dict[str, int] = defaultdict(int)
    classes: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for row in rows[:MAX_CODES]:
        code = str(s.redact(source.fields["code"], row.keys[0]))
        merged[code] += int(row.values.get(COUNT.name) or 0)
        for kind, values in (by_class or {}).items():
            if n := (values or {}).get((str(row.keys[0]),), 0):
                classes[code][kind] += n
    return [
        {"code": c, "count": n, **({"classes": dict(classes[c])} if by_class else {})} for c, n in merged.items()
    ], len(rows) > MAX_CODES


def _operation_query(
    s: Scope, source: Workload, parent: str, service: str, method: str
) -> tuple[str | None, str | None]:
    """The query selecting one operation of an operation source, or ``None`` and the reason it cannot be selected
    (its values are redacted, or the source has no field for the service or method asked for)."""
    from graylog_mcp.monitors import route_filter

    fields = source.fields
    asked = {"service": service, "method": method, "operation": parent}
    if any(s.app.redactor.is_sensitive_field(fields[r]) for r in IDENTITY if r in fields) or any(
        s.redact(fields.get(r), v) != v for r, v in asked.items()
    ):
        return None, REDACTED_NOTE
    clauses = [s.query, source.query, route_filter(fields["operation"], parent, source.normalize)]
    for role, value in (("service", service), ("method", method)):
        if value and role in fields:
            clauses.append(f"{escape_field(fields[role])}:{phrase(value)}")
        elif value:
            return None, f"Source {source.name} has no {role} field."
    return and_queries(*clauses), None


async def _series_of(s: Scope, chosen: Workload, parent: str, service: str, method: str) -> dict[str, Any]:
    fields = chosen.fields
    interval, secs = choose_interval(s.tr)
    out: dict[str, Any] = {
        "source": chosen.name,
        "kind": chosen.kind,
        "interval_s": secs,
        "buckets": [],
        "operation": None,
        "note": None,
    }
    q, out["note"] = _operation_query(s, chosen, parent, service, method)
    if q is None:
        return out
    bad = errors(chosen)
    per_bucket = [COUNT]
    if latency := fields.get("latency"):
        per_bucket += [Metric("percentile", latency, p) for p in PERCENTILES]
    status, code = fields.get("status"), fields.get("code")
    # The code aggregation asks for two rows more than it shows: one to see there are more, one for no code.
    coded = (
        s.aggregate(and_queries(q, f"_exists_:{escape_field(code)}"), [code], MAX_CODES + 2, [COUNT]) if code else None
    )
    split = list(failure_classes(chosen).items())
    split = split if len(split) > 1 else []
    window, every, failed, classes, codes = await asyncio.gather(
        s.aggregate(q, [], 1, metrics(chosen)),
        s.gl.histogram(q, s.tr, s.streams, interval, per_bucket),
        s.gl.histogram(and_queries(q, bad), s.tr, s.streams, interval) if bad else nothing(),
        s.aggregate(q, [status], MAX_STATUS + 1, [COUNT]) if status else nothing(),
        coded or nothing(),
    )
    per_class = await asyncio.gather(*(s.gl.count(and_queries(q, cq), s.tr, s.streams) for _, cq in split))
    item = summary(chosen, window.rows[0].values if window.rows else {})
    if not item["count"]:
        return out
    failures = (
        {epoch_ms(r.keys[0]): int(r.values.get(COUNT.name) or 0) for r in failed.rows if r.keys} if failed else {}
    )
    buckets: list[dict[str, Any]] = [
        {
            "t": t,
            "count": int(r.values.get(COUNT.name) or 0),
            "errors": failures.get(t, 0) if failed else None,
            "latency_ms": _latency(chosen, r.values),
        }
        for r in every.rows
        if r.keys and (t := epoch_ms(r.keys[0])) is not None
    ]
    total_errors = sum(failures.values()) if failed else None
    coded_classes = None
    if code and split and codes is not None:
        shown = [str(r.keys[0]) for r in codes.split_missing()[0][:MAX_CODES]]
        if shown:
            found = await grouped_counts(
                s, and_queries(q, any_of(code, shown)), [code], len(shown) + 1, [c for _, c in split]
            )
            coded_classes = {kind: values for (kind, _), values in zip(split, found, strict=True)}
    top_codes, more_codes = error_codes(s, chosen, codes, coded_classes)
    item.update(
        status_mix=status_mix(chosen, classes, item["count"]),
        error_codes=top_codes,
        error_codes_more=more_codes,
        key="",
        service=service,
        method=method,
        operation=parent,
        errors=total_errors,
        error_pct=round(100 * total_errors / item["count"], 2) if total_errors is not None else None,
        query=q,
        failure_query=bad,
    )
    if split:
        by_class = {name: int(n) for (name, _), n in zip(split, per_class, strict=True)}
        item.update(
            errors_by_class=by_class,
            error_pct_by_class={k: round(100 * n / item["count"], 2) for k, n in by_class.items()},
            failure_queries=dict(split),
        )
    redact_row(s, chosen, item)
    out.update(operation=item, buckets=sorted(buckets, key=lambda b: b["t"])[-MAX_BUCKETS:])
    return out


async def operation_series(
    app: App,
    instance: str | None = None,
    query: str | None = None,
    streams: str | None = None,
    range: str | None = "1h",
    from_time: str | None = None,
    to_time: str | None = None,
    parent: str | None = None,
    source: str | None = None,
    service: str | None = None,
    method: str | None = None,
) -> dict[str, Any]:
    """One operation (its route ``parent``, with service and method when the source has them): its own figures for
    the window and its count, errors and latency percentiles per time bucket. Each source costs an aggregation and
    two date histograms, however long the window, plus one aggregation for the status mix when the source maps a
    status and one for the error codes when it maps a code. Without ``source`` the sources that list API operations
    are tried and the one with the most requests answers. ``operation`` is None when nothing matched or the values
    of the operation are redacted."""
    if not parent:
        raise ToolInputError("series requires parent (the operation's route)")
    s = await open_scope(app, instance, query, streams, range, from_time, to_time)
    sources = [w for w in s.gl.cfg.workloads if w.kind != "function" and (not source or w.name == source)]
    if not sources:
        raise ToolInputError(f"unknown operation source {source!r}" if source else "no operation source is configured")
    async with gate(s.gl):
        found = await asyncio.gather(*(_series_of(s, w, parent, service or "", method or "") for w in sources))

    def rank(f: dict[str, Any]) -> tuple[int, int]:
        # Without traffic anywhere: a redacted operation says more than a search that found nothing, which says
        # more than a source that has no service or method field to select by.
        if f["operation"]:
            return 3, f["operation"]["count"]
        return (2 if f["note"] == REDACTED_NOTE else 1 if f["note"] is None else 0), 0

    best = max(found, key=rank)
    return app.redactor.value({**s.header(), **best})


async def validate_numeric_role(s: Scope, source: Workload, role: str) -> None:
    name = source.fields[role]
    if not await s.gl.is_numeric(name):
        raise ToolInputError(f"{source.name}: {role} field must be numeric")
    # Also validate on versions that do not report field types.
    metric = Metric("percentile", name, 95)
    agg = await s.aggregate(and_queries(s.query, source.query), [], 1, [metric])
    if agg.note:
        raise ToolInputError(f"{source.name}: {role} field must be numeric: {agg.note}")
    value = agg.rows[0].values.get(metric.name) if agg.rows else None
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise ToolInputError(f"{source.name}: {role} field has no numeric values")


def extractor_fields(source: Workload) -> list[str]:
    """Example names for the structured fields a Graylog extractor or pipeline rule could set so this source works.
    A convention, not something found in the logs: the administrator picks the real names, and the source is proposed
    again mapping them. The server never writes an extractor."""
    names = [f"{source.kind}_operation"]
    if "latency" not in source.fields:
        names.append(f"{source.kind}_duration_{source.latency_unit}")
    return names


async def _failure_line(s: Scope, query: str) -> str | None:
    """The message of one line a failure query matches, redacted and cut, so a reviewer sees what it catches."""
    try:
        sample = await _sample(s.app, s.gl, query, s.tr, s.streams)
    except GraylogError:  # the count is what validation needs; the line only illustrates it
        return None
    message = (sample or {}).get("message")
    return str(message)[:MAX_LINE] if message else None


async def validate_source(s: Scope, source: Workload) -> dict[str, Any]:
    """Validate in this log type, not just against the instance's global field catalog.

    A source that works only in part is reported, not refused: ``status`` is ``partial`` without a latency field
    (traffic and errors only) and ``needs_extractor`` when the operation is only in the message text. A proposal
    holding a ``needs_extractor`` source cannot be approved, so it never reaches the config file."""
    q = and_queries(s.query, source.query)
    total = await s.gl.count(q, s.tr, s.streams)
    if not total:
        raise ToolInputError(f"{source.name}: query matched no messages in the validation window")
    coverage = {}
    for role, name in source.fields.items():
        n = await s.gl.count(and_queries(q, f"_exists_:{escape_field(name)}"), s.tr, s.streams)
        if not n:
            raise ToolInputError(f"{source.name}: {role} field {name!r} is absent from matching messages")
        coverage[role] = round(100 * n / total, 2)
    for role in ("latency", "status"):
        if role in source.fields:
            await validate_numeric_role(s, source, role)
    failures = {}
    for name, failure in source.failure.items():
        try:
            failures[name] = await s.gl.count(and_queries(q, failure), s.tr, s.streams)
        except GraylogError as exc:
            raise ToolInputError(f"{source.name}: failure.{name} is not a query Graylog accepts ({exc})") from exc
    samples = await s.aggregate(q, [source.fields["operation"]], 5, [COUNT])
    result: dict[str, Any] = {"source": workload_dict(source), "messages": total, "coverage_pct": coverage}
    if failures:
        # A class that matched nothing is reported, not refused: a failure that has not happened yet is normal.
        result["failure_counts"] = failures
        lines = await asyncio.gather(
            *(_failure_line(s, and_queries(q, source.failure[name])) for name, n in failures.items() if n)
        )
        matched = [name for name, n in failures.items() if n]
        if found := {name: line for name, line in zip(matched, lines, strict=True) if line}:
            result["failure_samples"] = found
    if samples.sampled is not None:
        fields = extractor_fields(source)
        result.update(
            status="needs_extractor",
            note=f"the operation is only in the text of {source.fields['operation']!r}; ask whoever runs Graylog "
            f"for an extractor or pipeline rule that sets a field for it, for example {', '.join(fields)} (suggested "
            "names, theirs to choose); then propose the source again mapping the field name they set. This server "
            "never writes to Graylog",
            extractor_fields=fields,
        )
    elif "latency" not in source.fields:
        counted = "traffic and errors" if failure_classes(source) else "traffic"
        result.update(status="partial", note=f"{counted} only, no latency")
    else:
        result["status"] = "ready"
    field = source.fields["operation"]

    # A text line can be long; redact it first, then cut, so a cut cannot leave half a secret.
    def cut(value: Any) -> Any:
        return value[:MAX_LINE] if samples.sampled is not None and isinstance(value, str) else value

    result["preview"] = [
        {
            "raw": cut(s.redact(field, r.keys[0])),
            "operation": cut(s.redact(field, normalize_route(str(r.keys[0])) if source.normalize else r.keys[0])),
        }
        for r in samples.rows
        if r.keys and r.keys[0] is not None
    ]
    return result
