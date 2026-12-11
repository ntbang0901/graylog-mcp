"""One check per role of a field setting (service, trace, latency, status, queries, ...), against the logs of a window.

Shared by detect, ``configure(action='propose_fields')``, ``configure(action='check')`` and doctor. Read-only."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

from graylog_mcp.backends import Graylog
from graylog_mcp.backends.base import COUNT, MessageQuery, Metric, is_number_type
from graylog_mcp.client import GraylogError, QueryError
from graylog_mcp.config import InstanceConfig, resolve_latency_unit
from graylog_mcp.timerange import TimeRange
from graylog_mcp.tools import App, escape_field, phrase

FIELD_KEYS = (
    "service_fields", "trace_fields", "version_fields", "latency_fields", "latency_unit", "endpoint_fields",
    "status_fields", "error_query", "business_error_query", "technical_error_query", "change_query",
    "group_fields.exception", "group_fields.logger", "default_fields", "slow_ms",
)  # fmt: skip
QUERY_KEYS = ("error_query", "business_error_query", "technical_error_query", "change_query")
# fields every Graylog message has, whether or not the field list names them
BUILTIN_FIELDS = frozenset({"timestamp", "source", "message", "full_message", "streams"})
MIN_COVERAGE = 0.01
MAX_SERVICES = 50  # a service field with this many values holds ids, not service names
SAMPLE_IDS = 5
MAX_FIELDS = 5  # fields of one setting checked; the rest of a candidate list is rarely reached
_CLASS = re.compile(r"[A-Za-z_$][\w$]*(?:(?:\.|::|\\|/)[A-Za-z_$][\w$]*)+|[A-Z][\w$]*")


def is_http_status(value: Any) -> bool:
    """200 or "200"; a field named status often holds words (success, active) instead."""
    try:
        return 100 <= int(str(value)) <= 599
    except ValueError:
        return False


def looks_like_class(value: Any) -> bool:
    """com.acme.OrderService, App\\Orders\\Pay, OrderException: what an exception or logger field holds."""
    return isinstance(value, str) and bool(_CLASS.fullmatch(value.strip()))


def splits_services(distinct: int) -> bool:
    """A service field splits the logs into a handful of values, not one or thousands."""
    return 2 <= distinct < MAX_SERVICES


def setting_value(cfg: InstanceConfig, key: str) -> Any:
    """What an instance uses for a setting, as JSON; ``group_fields.exception`` names one group field."""
    if key.startswith("group_fields."):
        return cfg.group_fields.get(key.split(".", 1)[1])
    value = getattr(cfg, key)
    return list(value) if isinstance(value, tuple) else value


@dataclass
class _Check:
    app: App
    gl: Graylog
    cfg: InstanceConfig
    tr: TimeRange
    total: int
    types: dict[str, Any]
    written: bool
    out: dict[str, Any]
    strict: bool = True  # False: a list with one field these logs have is usable, the absent ones only warned
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def fail(self, text: str) -> None:
        """A problem for a value the proposal writes; a warning for an inherited or default one."""
        (self.problems if self.written else self.warnings).append(text)

    async def count(self, query: str) -> int:
        return await self.gl.count(query, self.tr, ())

    async def present(self, names: Iterable[str]) -> list[str]:
        """The named fields these logs have, with their coverage. A candidate list that is inherited may name
        fields that are absent; only one the proposal writes must name fields that exist."""
        names = [n for n in dict.fromkeys(names) if n][:MAX_FIELDS]
        found, fields, absent = [], [], []
        # an exception field is on error lines only: its coverage is measured there
        within = self.cfg.error_query if self.out["setting"] == "group_fields.exception" else None
        total = await self.count(within) if within else self.total
        for name in names:
            if name not in self.types and name not in BUILTIN_FIELDS:
                absent.append(f"field {name!r} is not in the field list of these logs")
                continue
            found.append(name)
            if not total:
                continue
            exists = f"_exists_:{escape_field(name)}"
            n = await self.count(f"({within}) AND {exists}" if within else exists)
            pct = round(100 * n / total, 1)
            fields.append({"field": name, "coverage_pct": pct, **({"of": "error lines"} if within else {})})
            if n < MIN_COVERAGE * total:
                lines = "error lines" if within else "messages"
                self.warnings.append(f"field {name!r} is on {pct}% of the {lines}")
        if self.written:
            (self.problems if self.strict or not found else self.warnings).extend(absent)
        elif names and not found:
            self.warnings.append(f"none of {names} is in the field list of these logs")
        self.out["fields"] = fields
        return found

    async def values(self, name: str, limit: int = MAX_SERVICES) -> list[Any]:
        agg = await self.gl.aggregate(f"_exists_:{escape_field(name)}", self.tr, (), [name], limit, [COUNT])
        values = [r.keys[0] for r in agg.split_missing()[0]]
        self.out.setdefault("samples", {})[name] = [self.app.redact_key(name, v) for v in values[:3]]
        return values


async def _plain(c: _Check, names: list[str]) -> None:
    await c.present(names)


async def _service(c: _Check, names: list[str]) -> None:
    found = await c.present(names)
    name = next((f for f in found if f != "source"), found[0] if found else None)
    if name is None:
        return
    distinct = len(await c.values(name))
    c.out["distinct_values"] = distinct if distinct < MAX_SERVICES else f"{MAX_SERVICES}+"
    if distinct == 1:
        c.warnings.append(f"{name!r} has a single value, so it cannot tell services apart")
    elif distinct >= MAX_SERVICES:
        c.warnings.append(f"{name!r} has {MAX_SERVICES} or more values: it looks like an id, not a service name")


async def _trace(c: _Check, names: list[str]) -> None:
    found = await c.present(names)
    if not found:
        return
    name = found[0]
    services = [f for f in c.cfg.service_fields if f in c.types and f != "source"] or ["source"]
    page = await c.gl.search(
        MessageQuery(query=f"_exists_:{escape_field(name)}", timerange=c.tr, limit=100, fields=("timestamp", name))
    )
    ids: list[str] = []
    for message in page.messages:
        value = message.fields.get(name)
        # a value the redactor hides is never sent back to Graylog in a query
        usable = isinstance(value, str | int) and str(value) and c.app.redact_key(name, value) == value
        if usable and str(value) not in ids:
            ids.append(str(value))
        if len(ids) == SAMPLE_IDS:
            break
    spanning = 0
    for value in ids:
        agg = await c.gl.aggregate(f"{escape_field(name)}:{phrase(value)}", c.tr, (), [services[0]], 3, [COUNT])
        spanning += len(agg.split_missing()[0]) >= 2
    c.out["sampled_ids"], c.out["ids_across_services"] = len(ids), spanning
    if ids and not spanning:
        c.warnings.append(
            f"none of {len(ids)} sampled {name!r} values appears in two {services[0]!r} values: it may not link "
            "a request across services"
        )


async def _latency(c: _Check, names: list[str]) -> None:
    for name in await c.present(names):
        kind = c.types.get(name)
        if not is_number_type(kind or None):
            c.fail(f"latency field {name!r} is {kind}, not numeric")
            continue
        metric = Metric("percentile", name, 50)
        agg = await c.gl.aggregate(f"_exists_:{escape_field(name)}", c.tr, (), [], 1, [metric])
        median = agg.rows[0].values.get(metric.name) if agg.rows else None
        if agg.note:
            c.fail(f"latency field {name!r}: {agg.note}")
            continue
        if not isinstance(median, int | float) or isinstance(median, bool):
            c.fail(f"latency field {name!r} has no numeric values")
            continue
        unit = resolve_latency_unit(c.cfg.latency_unit, name)
        c.out.setdefault("median", {})[name] = median
        if unit == "ms" and 0 < median < 1:
            c.warnings.append(f'the median of {name!r} is {median:g}: it looks like seconds; set latency_unit = "s"')
        elif unit == "s" and median >= 100:
            c.warnings.append(
                f'the median of {name!r} is {median:g}: it looks like milliseconds; set latency_unit = "ms"'
            )


async def _status(c: _Check, names: list[str]) -> None:
    found = await c.present(names)
    if found and (values := await c.values(found[0], 20)) and not all(is_http_status(v) for v in values):
        c.fail(f"{found[0]!r} holds values that are not HTTP status codes")


async def _class(c: _Check, names: list[str]) -> None:
    found = await c.present(names)
    values = await c.values(found[0], 20) if found else []
    if values and sum(looks_like_class(v) for v in values) * 2 < len(values):
        c.warnings.append(f"the values of {found[0]!r} do not look like class names")


async def _query(c: _Check, query: str) -> None:
    if not query:
        c.out["note"] = "empty: derived from the status field"
        return
    if problems := await c.gl.validate(query, c.tr, (), syntax_only=True):
        c.fail(f"invalid query: {'; '.join(problems)}")
        return
    n = await c.count(query)
    c.out["matches"], c.out["matches_pct"] = n, round(100 * n / c.total, 1)
    if not n:
        c.warnings.append("the query matches nothing in this window")
    elif n * 2 > c.total:
        c.warnings.append(f"the query matches {c.out['matches_pct']}% of the messages, more than half")


ROLES = {
    "service_fields": _service,
    "trace_fields": _trace,
    "latency_fields": _latency,
    "status_fields": _status,
    "version_fields": _plain,
    "endpoint_fields": _plain,
    "default_fields": _plain,
    "group_fields.exception": _class,
    "group_fields.logger": _class,
}


async def check_settings(
    app: App,
    gl: Graylog,
    cfg: InstanceConfig,
    keys: Iterable[str],
    tr: TimeRange,
    written: Collection[str] = (),
    strict: bool = True,
) -> list[dict[str, Any]]:
    """Each setting named in ``keys``, as ``cfg`` has it, checked against the logs of ``tr``.

    Each result has ``problems`` (what makes a value unusable: a field these logs lack, a latency field that is not
    numeric, a status field without HTTP codes, an invalid query) and ``warnings``. Problems are reported only for
    the settings in ``written``; an inherited value gets warnings, since its candidate lists are searched in order.
    Without ``strict``, a written list naming some absent fields is a problem only when none of them exists.
    A setting Graylog could not check has ``unchecked``."""
    total = await gl.count("*", tr, ())
    types = {str(f["name"]): f.get("type") for f in await gl.fields() if f.get("name")} if total else {}
    results = []
    for key in keys:
        value = setting_value(cfg, key)
        out: dict[str, Any] = {"setting": key, "value": value}
        c = _Check(app, gl, cfg, tr, total, types, key in written, out, strict)
        try:
            if not total:
                out["unchecked"] = "no messages in this window"
            elif key in QUERY_KEYS:
                await _query(c, value)
            elif key == "latency_unit":
                c.written = False  # the unit is judged by the values; the fields are latency_fields' own check
                await _latency(c, list(cfg.latency_fields))
            elif key in ROLES:
                await ROLES[key](c, [value] if isinstance(value, str) else list(value or ()))
        except QueryError as exc:
            c.fail(str(exc)[:300])
        except GraylogError as exc:  # a timeout says nothing about the setting
            out["unchecked"] = str(exc)[:300]
        out["problems"], out["warnings"] = c.problems, c.warnings
        results.append(out)
    return results


def verdict(result: dict[str, Any]) -> str:
    """``refused``, ``unchecked``, ``warning`` or ``ready``."""
    if result["problems"]:
        return "refused"
    if "unchecked" in result:
        return "unchecked"
    return "warning" if result["warnings"] else "ready"
