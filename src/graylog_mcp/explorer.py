"""The admin page's log explorer: request logs per API, traces and messages, read straight from Graylog.

Not a tool of the model: no output budget and no focus, but every value is redacted and every list capped. Each
number comes from an aggregation over the whole range, never from a sample of messages. The API, status and latency
fields are the instance's settings (``endpoint_fields``, ``status_fields``, ``latency_fields``). Traces are in
``explorer_traces``.
"""

from __future__ import annotations

import asyncio
import weakref
from datetime import timedelta
from typing import Any

from graylog_mcp.backends import Graylog
from graylog_mcp.backends.base import COUNT, AggResult, MessageQuery, Metric
from graylog_mcp.config import resolve_latency_unit
from graylog_mcp.timerange import TimeRange, choose_interval, floor_to, parse_graylog_ts, resolve_range
from graylog_mcp.tools import App, ToolInputError, and_queries, error_queries, escape_field, phrase

MAX_LIMIT = 500
MAX_WINDOW = 10_000  # offset + limit: OpenSearch's index.max_result_window by default
MAX_TOP = 100
TREND_CONFIDENCE = 0.99  # a change against the earlier window below this is as likely chance, as for scan rules
PARALLEL_PER_INSTANCE = 2  # explorer requests at once; the instance's max_concurrency still caps Graylog requests
PERCENTILES = (50, 95, 99)

_gates: weakref.WeakKeyDictionary[Graylog, asyncio.Semaphore] = weakref.WeakKeyDictionary()


class Scope:
    """The instance, query, streams and window of one explorer request, and the fields found in its logs."""

    def __init__(
        self,
        app: App,
        gl: Graylog,
        query: str,
        streams: tuple[str, ...],
        tr: TimeRange,
        names: set[str],
        latency: str | None,
    ):
        self.app, self.gl, self.query, self.streams, self.tr = app, gl, query or "*", streams, tr
        cfg = gl.cfg

        def first(candidates: tuple[str, ...]) -> str | None:
            return next((f for f in candidates if f in names), None)

        self.service = first(cfg.service_fields)
        self.endpoint = first(cfg.endpoint_fields)
        self.status = first(cfg.status_fields)
        self.latency = latency
        self.trace = first(cfg.trace_fields)
        self.business, self.technical = error_queries(cfg, self.status)
        unit = resolve_latency_unit(cfg.latency_unit, self.latency)
        self.latency_scale = 1000 if unit == "s" else 1  # values are shown in ms

    def where(self, *clauses: str | None) -> str:
        return and_queries(self.query, *clauses)

    def redact(self, field: str | None, value: Any) -> Any:
        return self.app.redact_key(field or "message", value)

    async def aggregate(self, query: str, group_by: list[str], limit: int, metrics: list[Metric]) -> AggResult:
        return await self.gl.aggregate(query, self.tr, self.streams, group_by, limit, metrics)

    def fields(self) -> dict[str, str | None]:
        return {"service": self.service, "endpoint": self.endpoint, "status": self.status, "latency": self.latency,
                "trace": self.trace}  # fmt: skip

    def header(self) -> dict[str, Any]:
        return {"instance": self.gl.cfg.name, "range": self.tr.display(self.gl.cfg.tz), "query": self.query,
                "fields": self.fields()}  # fmt: skip


async def open_scope(
    app: App,
    instance: str | None,
    query: str | None,
    streams: str | None,
    range: str | None,
    from_time: str | None,
    to_time: str | None,
) -> Scope:
    gl = app.gl(instance or None)
    try:
        tr = resolve_range(range, from_time, to_time, gl.cfg.tz, default="1h")
    except ValueError as exc:
        raise ToolInputError(str(exc)) from None
    stream_ids = await gl.resolve_streams([s for s in (streams or "").split(",") if s.strip()])
    return Scope(app, gl, (query or "").strip(), stream_ids, tr, await gl.field_names(), await gl.latency_field())


def gate(gl: Graylog) -> asyncio.Semaphore:
    gate = _gates.get(gl)
    if gate is None:
        gate = _gates[gl] = asyncio.Semaphore(PARALLEL_PER_INSTANCE)
    return gate


def epoch_ms(value: Any) -> int | None:
    ts = parse_graylog_ts(value)
    return int(ts.timestamp() * 1000) if ts else None


def any_of(field: str, values: list[Any]) -> str:
    return f"{escape_field(field)}:({' OR '.join(phrase(v) for v in values)})"


def _counts(result: AggResult) -> dict[Any, int]:
    rows, _ = result.split_missing()
    return {r.keys[0]: int(r.values.get(COUNT.name) or 0) for r in rows}


def _status_class(value: Any) -> str:
    try:
        return f"{int(str(value)) // 100}xx"
    except ValueError:
        return "other"


# --------------------------------------------------------------------------- dashboard


async def dashboard(
    app: App,
    instance: str | None = None,
    query: str | None = None,
    streams: str | None = None,
    range: str | None = "1h",
    from_time: str | None = None,
    to_time: str | None = None,
    top: int = 20,
) -> dict[str, Any]:
    """Messages per application and per status class, a histogram, and the busiest APIs with their errors,
    latency percentiles and slow calls."""
    s = await open_scope(app, instance, query, streams, range, from_time, to_time)
    top = max(1, min(int(top), MAX_TOP))
    async with gate(s.gl):
        total, apps, statuses, histogram, endpoints = await asyncio.gather(
            s.gl.count(s.where(), s.tr, s.streams),
            _apps(s),
            _statuses(s),
            _histogram(s),
            _endpoints(s, top),
        )
    out = s.header()
    out.update(total=total, apps=apps, histogram=histogram, endpoints=endpoints)
    out["status"] = None if statuses is None else {**statuses, "none": max(0, total - sum(statuses.values()))}
    out["slow_ms"] = list(s.gl.cfg.slow_ms)
    out["error_queries"] = {"business": s.business, "technical": s.technical}
    return out


async def _apps(s: Scope) -> list[dict[str, Any]] | None:
    if not s.service:
        return None
    every, business, technical = await asyncio.gather(
        s.aggregate(s.where(), [s.service], 20, [COUNT]),
        s.aggregate(s.where(s.business), [s.service], 20, [COUNT]) if s.business else nothing(),
        s.aggregate(s.where(s.technical), [s.service], 20, [COUNT]),
    )
    bad, broken = _counts(business) if business else {}, _counts(technical)
    return [
        {"app": s.redact(s.service, key), "count": count, "business_errors": bad.get(key, 0),
         "technical_errors": broken.get(key, 0)}
        for key, count in _counts(every).items()
    ]  # fmt: skip


async def nothing() -> None:
    return None


async def grouped_counts(
    s: Scope, query: str, fields: list[str], limit: int, clauses: list[str | None]
) -> list[dict[tuple[str, ...], int] | None]:
    """One aggregation per condition over all selected identities, shared by both breakdowns."""
    found = await asyncio.gather(
        *(
            s.aggregate(and_queries(query, clause), fields, limit, [COUNT]) if clause else nothing()
            for clause in clauses
        )
    )
    return [
        {tuple(str(k) for k in r.keys): int(r.values.get(COUNT.name) or 0) for r in result.split_missing()[0]}
        if result is not None
        else None
        for result in found
    ]


class Trend:
    """The requests of some values over the window in equal buckets, and over the same window a day earlier (the
    window just before it when the window is longer than a day), both counted per raw value. Only whole buckets are
    plotted: the first and the last of a window rarely are, and a part of a bucket would draw as a drop."""

    def __init__(
        self, tr: TimeRange, interval_s: int, against: str, series: dict[tuple[str, ...], dict[int, int]],
        before: dict[tuple[str, ...], int],
    ):  # fmt: skip
        self.interval_s, self.against, self.series, self.before = interval_s, against, series, before
        self.first = int(floor_to(tr.start, interval_s).timestamp())
        self.lo = 0 if self.first >= tr.start.timestamp() else 1
        self.hi = int((tr.end.timestamp() - self.first) // interval_s)
        self.buckets = max(0, self.hi - self.lo)

    def meta(self) -> dict[str, Any]:
        return {"interval_s": self.interval_s, "against": self.against}

    def row(self, identities: list[tuple[str, ...]], count: int, earlier: int | None = None) -> dict[str, Any] | None:
        """Requests per whole bucket (zeros included), the requests of the earlier window (``earlier``, else summed over
        ``identities``), the change in percent (``None`` without any earlier request) and whether it is more than
        chance (``significant``: scan's test for two rates, both windows being the same length). ``None`` for values the
        histogram did not see although they have requests: they were masked by the redactor, so the search could not
        match them."""
        found = [i for i in identities if i in self.series]
        if count and not found:
            return None
        spark = [0] * self.buckets
        for identity in found:
            for t, n in self.series[identity].items():
                if 0 <= (index := (t // 1000 - self.first) // self.interval_s - self.lo) < self.buckets:
                    spark[index] += n
        if earlier is None:
            earlier = sum(self.before.get(i, 0) for i in identities)
        change = round(100 * (count - earlier) / earlier, 1) if earlier else None
        from graylog_mcp.scan import binom_sf

        # Under equal rates each of the requests falls in either window with equal chance; two sided.
        significant = 2 * binom_sf(max(count, earlier), count + earlier, 0.5) <= 1 - TREND_CONFIDENCE
        return {"spark": spark, "before": earlier, "change_pct": change, "significant": significant}


async def trend_counts(
    s: Scope, query: str, fields: list[str], limit: int, baseline_query: str | None = None, baseline_limit: int = 0
) -> Trend | None:
    """Two searches however many values and buckets: a date histogram of ``query`` split by ``fields`` (``limit``
    values per bucket) and the count by ``fields`` of ``baseline_query`` (default ``query``; ``baseline_limit``
    values) over the baseline of scan, the window shifted back a day. The baseline has its own query for values that
    are not the same raw value in both periods, such as routes with an id. ``None`` when Graylog could only count a
    sample."""
    from graylog_mcp.scan import Baseline

    interval, secs = choose_interval(s.tr)
    day = timedelta(days=1)
    shift = day if s.tr.end - s.tr.start <= day else s.tr.end - s.tr.start
    earlier = Baseline.build(s.tr, timedelta(), shift, 1).periods[0]
    every, before = await asyncio.gather(
        s.gl.histogram_by(query, s.tr, s.streams, interval, fields, limit, [COUNT]),
        s.gl.aggregate(baseline_query or query, earlier, s.streams, fields, baseline_limit or limit, [COUNT]),
    )
    if every.sampled is not None or before.sampled is not None:
        return None
    series: dict[tuple[str, ...], dict[int, int]] = {}
    for row in every.rows:
        if len(row.keys) == len(fields) + 1 and None not in row.keys and (t := epoch_ms(row.keys[0])) is not None:
            series.setdefault(tuple(str(k) for k in row.keys[1:]), {})[t] = int(row.values.get(COUNT.name) or 0)
    counts = {tuple(str(k) for k in r.keys): int(r.values.get(COUNT.name) or 0) for r in before.split_missing()[0]}
    return Trend(s.tr, secs, "yesterday" if shift == day else "previous period", series, counts)


async def service_trends(
    app: App, instance: str | None, field: str, services: dict[str, int], range: str
) -> dict[str, Any] | None:
    """The trend of the services the breakdown lists, given as ``{value as shown: requests}`` (a redacted value
    cannot be looked up and has no trend): ``{interval_s, against, rows: {value: {spark, before, change_pct}}}``."""
    if not services or app.redactor.is_sensitive_field(field):
        return None
    s = await open_scope(app, instance, "", None, range, None, None)
    async with gate(s.gl):
        trend = await trend_counts(s, s.where(any_of(field, list(services))), [field], len(services))
    if trend is None:
        return None
    return {**trend.meta(), "rows": {value: trend.row([(value,)], count) for value, count in services.items()}}


async def _statuses(s: Scope) -> dict[str, int] | None:
    if not s.status:
        return None
    out: dict[str, int] = {}
    for value, count in _counts(await s.aggregate(s.where(), [s.status], 100, [COUNT])).items():
        out[_status_class(value)] = out.get(_status_class(value), 0) + count
    return out


async def _histogram(s: Scope) -> dict[str, Any]:
    interval, secs = choose_interval(s.tr)
    every, errors = await asyncio.gather(
        s.gl.histogram(s.where(), s.tr, s.streams, interval),
        s.gl.histogram(s.where(s.technical), s.tr, s.streams, interval),
    )
    bad = {epoch_ms(r.keys[0]): int(r.values.get(COUNT.name) or 0) for r in errors.rows if r.keys}
    buckets = [
        {"t": t, "count": int(r.values.get(COUNT.name) or 0), "errors": bad.get(t, 0)}
        for r in every.rows
        if r.keys and (t := epoch_ms(r.keys[0])) is not None
    ]
    return {"interval_s": secs, "buckets": sorted(buckets, key=lambda b: b["t"])}


async def _endpoints(s: Scope, top: int) -> dict[str, Any] | None:
    if not s.endpoint:
        return None
    metrics = [COUNT, Metric("max", "timestamp")]
    if s.latency:
        metrics += [Metric("percentile", s.latency, p) for p in PERCENTILES]
    busiest = await s.aggregate(s.where(), [s.endpoint], top + 1, metrics)
    rows, without = busiest.split_missing()
    more, rows = len(rows) > top, rows[:top]
    if not rows:
        return {"rows": [], "more": False, "without_field": without, "note": busiest.note}
    # a latency stored as text has no percentiles, and a range over text compares strings: no slow counts either
    latency = s.latency if s.latency not in busiest.dropped else None
    # the errors and slow calls of these APIs exactly: a top N of errors alone could name other APIs
    names = [r.keys[0] for r in rows]
    shown = any_of(s.endpoint, names)
    slow = [(t, f"{escape_field(latency)}:>={t / s.latency_scale:g}") for t in s.gl.cfg.slow_ms] if latency else []
    queries = [s.business, s.technical, *(clause for _, clause in slow)]
    found = await grouped_counts(s, s.where(shown), [s.endpoint], len(names), queries)
    business, technical, *slow_counts = [{k[0]: n for k, n in (counts or {}).items()} for counts in found]
    out = []
    for r in rows:
        key, count = str(r.keys[0]), int(r.values.get(COUNT.name) or 0)
        errors = business.get(key, 0) + technical.get(key, 0)
        item: dict[str, Any] = {
            "endpoint": s.redact(s.endpoint, key),
            "count": count,
            "business_errors": business.get(key, 0) if s.business else None,
            "technical_errors": technical.get(key, 0),
            "error_pct": round(100 * errors / count, 1) if count else None,
            "last_ts": epoch_ms(r.values.get("max(timestamp)")),
        }
        if s.latency:
            item["latency_ms"] = {
                f"p{p}": _scaled(r.values.get(Metric("percentile", s.latency, p).name), s.latency_scale)
                for p in PERCENTILES
            }
            item["slow"] = {str(t): counts.get(key, 0) for (t, _), counts in zip(slow, slow_counts, strict=True)}
        out.append(item)
    return {
        "rows": out,
        "more": more,
        "covered": sum(i["count"] for i in out),
        "without_field": without,
        "note": busiest.note,
    }


def _scaled(value: Any, scale: int) -> float | None:
    return round(float(value) * scale, 1) if isinstance(value, int | float) else None


# --------------------------------------------------------------------------- messages


async def messages(
    app: App,
    instance: str | None = None,
    query: str | None = None,
    streams: str | None = None,
    range: str | None = "1h",
    from_time: str | None = None,
    to_time: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """The newest messages, every field redacted, with the number matching for "showing N of M"."""
    s = await open_scope(app, instance, query, streams, range, from_time, to_time)
    limit, offset = max(1, min(int(limit), MAX_LIMIT)), int(offset)
    if offset < 0 or offset + limit > MAX_WINDOW:
        raise ToolInputError(f"offset + limit can be at most {MAX_WINDOW}; narrow the range or the query instead")
    async with gate(s.gl):
        mq = MessageQuery(query=s.where(), timerange=s.tr, streams=s.streams, limit=limit, offset=offset)
        page = await s.gl.search(mq)
        total = page.total if page.total is not None else await s.gl.count(s.where(), s.tr, s.streams)
    shaper = app.shaper(s.gl)
    out = s.header()
    out.update(total=total, offset=offset, limit=limit)
    out["messages"] = [shaper.message(m.fields, m.index, m.id, select=["*"]) for m in page.messages]
    return out
