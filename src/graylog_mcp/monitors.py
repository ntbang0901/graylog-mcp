"""Operation watchlist checks and their local, sustained breach state."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import statistics
import time
from datetime import timedelta
from typing import Any

from graylog_mcp.backends.base import COUNT, Metric
from graylog_mcp.client import GraylogError
from graylog_mcp.config import ConfigError, Monitor, Workload, parse_monitor_rule, workload_dict
from graylog_mcp.configuration import database, monitor_dict, settings_hash, target
from graylog_mcp.explorer import Scope, epoch_ms, gate, open_scope
from graylog_mcp.redact import MARKS
from graylog_mcp.timerange import TimeRange, floor_to, parse_duration
from graylog_mcp.tools import App, ToolInputError, and_queries, escape_field, phrase
from graylog_mcp.workloads import errors, metrics, summary

CHECK_SECONDS = 300
CHECK_TIMEOUT = 240
BACKTEST_WINDOWS = 288  # 24 hours of five-minute checks
BACKTEST_TIMEOUT = 120
BACKTEST_LISTED = 20  # fired periods and gaps in the data that the answer lists
BACKTEST_CANDIDATES = 4  # sources tried (up to four counts each) when the monitor names none
BACKTEST_CODE_LIMIT = 101  # error codes read per bucket: more than 100 is reported, not listed
log = logging.getLogger(__name__)


def route_filter(field: str, route: str, normalize: bool) -> str:
    if not normalize:
        return f"{escape_field(field)}:{phrase(route)}"
    # Lucene regexp syntax: the entire term must match, no anchors or Python \d shorthand.
    uuid = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    segments = route.split("/")
    pattern = r"\/".join(
        r"([0-9]+|\{id\})"
        if s == "{id}"
        else rf"({uuid}|\{{uuid\}})"
        if s == "{uuid}"
        else re.sub(r'([.\\?+*|{}\[\]()"<>@#&~$^])', r"\\\1", s)
        for s in segments
    )
    host = r"(([A-Za-z][A-Za-z0-9\+\.\-]*:)?\/\/[^\/]+)?"
    return f"{escape_field(field)}:/{host}{pattern}([\\?\\#].*)?/"


def operation_filter(w: Workload, key: str) -> str | None:
    rest = key
    clauses = [w.query]
    for role in ("service", "method"):
        if role in w.fields:
            try:
                if rest.startswith('"'):
                    value, end = json.JSONDecoder().raw_decode(rest)
                    if not isinstance(value, str) or rest[end : end + 1] != " ":
                        return None
                    rest = rest[end + 1 :]
                else:
                    value, sep, rest = rest.partition(" ")
                    if not sep:
                        return None
            except ValueError:
                return None
            if not value:
                return None
            clauses.append(f"{escape_field(w.fields[role])}:{phrase(value)}")
    if not rest:
        return None
    clauses.append(route_filter(w.fields["operation"], rest, w.normalize))
    return and_queries(*clauses)


async def resolve_operation(
    s: Scope,
    key: str,
    source: str = "",
    periods: tuple[TimeRange, ...] = (),
    *,
    limit: int | None = None,
    searched: list[int] | None = None,
) -> tuple[Workload, str]:
    """The source and query of an operation key. With several candidate sources and none named, each is counted
    (``searched[0]`` gets the number of searches sent); more than ``limit`` candidates are refused."""
    if MARKS.search(key):
        raise ToolInputError("a redacted operation key cannot be monitored; select an unredacted structured identity")
    candidates = [
        (w, q)
        for w in s.gl.cfg.workloads
        if w.kind != "function" and (not source or w.name == source) and (q := operation_filter(w, key))
    ]
    if len(candidates) == 1:
        return candidates[0]
    if limit is not None and len(candidates) > limit:
        raise ToolInputError(f"{len(candidates)} sources could hold this operation; choose its source")
    sent = searched if searched is not None else [0]
    matches = []
    for w, q in candidates:
        sent[0] += 1
        if await s.gl.count(and_queries(s.query, q), s.tr, s.streams):
            matches.append((w, q))
    if not matches:
        # Legacy/manual monitors without a bound source still resolve after current traffic disappears.
        for w, q in candidates:
            for period in periods:
                sent[0] += 1
                if await s.gl.count(and_queries(s.query, q), period, s.streams):
                    matches.append((w, q))
                    break
    if len(matches) != 1:
        raise ToolInputError("operation must identify exactly one approved source; no match or ambiguous sources")
    return matches[0]


def _fingerprint(monitor: Monitor, source: Workload) -> str:
    body = json.dumps([monitor_dict(monitor), workload_dict(source)], sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def judge(
    kind: str,
    threshold: float,
    *,
    count: int = 0,
    p95: float | None = None,
    bad: int | None = None,
    baseline_count: float | None = None,
    new_codes: list[Any] | None = None,
) -> tuple[Any, bool | None, str | None]:
    """The value, whether it breaches (None: unknown) and a note for one rule, from the figures of one window.
    The live check and the backtest both decide a rule here."""
    if kind == "p95":
        return p95, None if p95 is None else p95 > threshold, None
    if kind == "err":
        if bad is None or not count:
            return None, None, None
        value = round(100 * bad / count, 3)
        return value, value > threshold, None
    if kind == "traffic":
        if not baseline_count:
            return None, None, "No nonzero seasonal traffic baseline"
        value = round(100 * count / baseline_count, 3)
        return value, value < threshold, None
    return new_codes, None if new_codes is None else bool(new_codes), None


async def evaluate(s: Scope, monitor: Monitor) -> dict[str, Any]:
    from graylog_mcp.scan import Baseline

    baseline = Baseline.build(s.tr, s.tr.end - s.tr.start, timedelta(seconds=parse_duration(monitor.baseline)), 3)
    source, query = await resolve_operation(s, monitor.operation, monitor.source, baseline.periods)
    query = and_queries(s.query, query)
    kinds = {parse_monitor_rule(r)[0] for r in monitor.rules}
    agg = await s.aggregate(query, [], 1, metrics(source) if "p95" in kinds else [COUNT])
    current = summary(source, agg.rows[0].values if agg.rows else {})
    count = current["count"]
    # Use the median of seasonal windows; retention gaps are unknown, rather than zero traffic.
    reference: list[tuple[int, TimeRange]] = []
    for period in baseline.periods if kinds & {"traffic", "new_code"} else ():
        if await s.gl.count(s.query, period, s.streams):
            reference.append((await s.gl.count(query, period, s.streams), period))
    reference.sort(key=lambda p: p[0])
    baseline_count = statistics.median([n for n, _ in reference]) if reference else None
    err_query = errors(source)
    bad = await s.gl.count(and_queries(query, err_query), s.tr, s.streams) if err_query and "err" in kinds else None
    checks: list[dict[str, Any]] = []
    for text in monitor.rules:
        kind, threshold = parse_monitor_rule(text)
        value: Any = None
        breached: bool | None = None
        note: str | None = None
        if kind == "new_code":
            field = source.fields.get("status")
            if field and err_query and reference:
                found = await s.aggregate(and_queries(query, err_query), [field], 101, [COUNT])
                rows, _ = found.split_missing()
                if len(rows) > 100:
                    note = "Error code list exceeds 100 values"
                else:
                    seen: set[str] = set()
                    for _, period in reference if rows else ():
                        previous_codes = await s.gl.aggregate(
                            and_queries(query, err_query), period, s.streams, [field], 101, [COUNT]
                        )
                        prior, _ = previous_codes.split_missing()
                        if len(prior) > 100:
                            note = "Baseline error code list exceeds 100 values"
                            break
                        seen.update(str(r.keys[0]) for r in prior)
                    if note is None:
                        new = [s.redact(field, r.keys[0]) for r in rows if str(r.keys[0]) not in seen]
                        value, breached, _ = judge(kind, threshold, new_codes=new)
        else:
            value, breached, note = judge(
                kind,
                threshold,
                count=count,
                p95=(current.get("latency_ms") or {}).get("p95"),
                bad=bad,
                baseline_count=baseline_count,
            )
            if kind == "p95" and value is None:
                note = note or agg.note
        checks.append({"rule": text, "value": value, "breached": breached, "note": note})
    return {
        "operation": monitor.operation,
        "source": source.name,
        "query": query,
        "count": count,
        "errors": bad,
        "baseline_count": baseline_count,
        "baseline": baseline.describe(),
        "for": monitor.window,
        "checks": checks,
        "fingerprint": _fingerprint(monitor, source),
    }


def sustain(current: dict[str, Any], previous: dict[str, Any] | None, now: float) -> dict[str, Any]:
    previous = previous or {}
    contiguous = (
        current.get("fingerprint") == previous.get("fingerprint")
        and 0 <= now - previous.get("checked_at", 0) <= CHECK_SECONDS * 2
    )
    prior = {r["rule"]: r for r in previous.get("checks", [])} if contiguous else {}
    for check in current["checks"]:
        since = prior.get(check["rule"], {}).get("since") if check["breached"] else None
        check["since"] = (since if since is not None else now) if check["breached"] else None
        check["state"] = (
            "unknown"
            if check["breached"] is None
            else "ok"
            if not check["breached"]
            else "breached"
            if now - check["since"] >= parse_duration(current["for"])
            else "pending"
        )
    states = {r["state"] for r in current["checks"]}
    current["state"] = next((v for v in ("breached", "pending", "unknown") if v in states), "ok")
    current["checked_at"] = now
    return current


def _unsupported(source: Workload, kind: str) -> str | None:
    """Why this source cannot answer a rule, as the live check would leave it unknown."""
    roles = source.fields
    if kind == "p95" and "latency" not in roles:
        return "the source has no latency field"
    if kind == "err" and not errors(source):
        return "the source has no status or ok field and no failure query"
    if kind == "new_code" and "status" not in roles:
        return "the source has no status field"
    return None


def _periods(starts: list[int], step_s: int) -> list[dict[str, Any]]:
    """Runs of consecutive five-minute windows (their start times in ms) as {start, duration_s}."""
    out: list[dict[str, Any]] = []
    for t in starts:
        if out and out[-1]["start"] + out[-1]["duration_s"] * 1000 == t:
            out[-1]["duration_s"] += step_s
        else:
            out.append({"start": t, "duration_s": step_s})
    return out


async def backtest(app: App, instance: str | None, monitor: Monitor, to_time: str | None = None) -> dict[str, Any]:
    """When a monitor would have fired over the last 24 hours, judged like the live check in the five-minute
    windows that end on the clock's five-minute marks. Each rule is decided by ``judge`` and the duration by
    ``sustain``, so a monitor behaves here as it would have live.

    Searches do not depend on the number of windows: a date histogram of the operation (with the p95 when a rule
    needs it), one of its errors, and, for a traffic or new-code rule, a count histogram of the operation and one of
    all logs (to tell a quiet operation from a gap in the retention) that reach back three baselines (1d or 7d)
    before the first window. A new-code rule reads the error codes in four histograms of 24 hours each (the
    windows, then the same day one, two and three baselines earlier; at most 288 buckets of 101 codes each, never
    the days between). At most eight searches, plus up to four counts per candidate source (at most
    ``BACKTEST_CANDIDATES``) when the monitor names no source; ``searches`` says how many were sent.

    It holds a slot of the explorer's gate for as long as it runs, up to ``BACKTEST_TIMEOUT`` (120 seconds)."""
    from graylog_mcp.scan import Baseline

    gl = app.gl(instance)
    s = await open_scope(app, gl.cfg.name, None, None, "24h", None, to_time)
    step = timedelta(seconds=CHECK_SECONDS)
    end = floor_to(s.tr.end, CHECK_SECONDS)
    first = end - BACKTEST_WINDOWS * step
    s.tr = TimeRange(first, end, "backtest")
    shift = timedelta(seconds=parse_duration(monitor.baseline))
    baseline = Baseline.build(s.tr, step, shift, 3)
    parsed = [parse_monitor_rule(r) for r in monitor.rules]
    kinds = {kind for kind, _ in parsed}
    try:
        async with asyncio.timeout(BACKTEST_TIMEOUT), gate(gl):
            resolved = [0]
            source, query = await resolve_operation(
                s, monitor.operation, monitor.source, baseline.periods, limit=BACKTEST_CANDIDATES, searched=resolved
            )
            query = and_queries(s.query, query)
            skipped = {k: why for k in kinds if (why := _unsupported(source, k))}
            wanted = kinds - skipped.keys()
            err_query = errors(source)
            status = source.fields.get("status")
            reach = first - 3 * shift if wanted & {"traffic", "new_code"} else first
            full, interval = TimeRange(reach, end, "backtest and baselines"), f"{CHECK_SECONDS // 60}m"
            latency = source.fields.get("latency")
            p95 = Metric("percentile", latency, 95) if latency and "p95" in wanted else None
            searches: dict[str, Any] = {}
            if p95 or reach == first:
                searches["now"] = s.gl.histogram(query, s.tr, s.streams, interval, [COUNT, p95] if p95 else [COUNT])
            if reach != first:  # the baselines need the counts before the first window; they hold the windows' too
                searches["history"] = s.gl.histogram(query, full, s.streams, interval, [COUNT])
                searches["all"] = s.gl.histogram(s.query, full, s.streams, interval, [COUNT])
            if "err" in wanted and err_query:
                searches["errors"] = s.gl.histogram(and_queries(query, err_query), s.tr, s.streams, interval, [COUNT])
            if "new_code" in wanted and status and err_query:
                # the windows' own day and the same day of each baseline, not the days between
                for k in range(4):
                    day = TimeRange(first - k * shift, end - k * shift, "error codes")
                    searches[f"codes{k}"] = s.gl.histogram_by(
                        and_queries(query, err_query), day, s.streams, interval, status, BACKTEST_CODE_LIMIT, [COUNT]
                    )
            found = dict(zip(searches, await asyncio.gather(*searches.values()), strict=True))
    except TimeoutError:
        raise ToolInputError("The backtest exceeded its time budget") from None

    def counts(name: str) -> dict[int, int]:
        rows = found[name].rows if name in found else []
        return {
            t: int(r.values.get(COUNT.name) or 0) for r in rows if r.keys and (t := epoch_ms(r.keys[0])) is not None
        }

    now_rows = {
        t: r
        for r in found["now" if "now" in found else "history"].rows
        if r.keys and (t := epoch_ms(r.keys[0])) is not None
    }
    history, everything, bad = counts("history"), counts("all"), counts("errors")
    codes: dict[int, set[str]] = {}
    for name in found:
        for row in found[name].split_missing()[0] if name.startswith("codes") else []:
            if (t := epoch_ms(row.keys[0])) is not None:
                codes.setdefault(t, set()).add(str(row.keys[1]))
    step_ms = CHECK_SECONDS * 1000
    shift_ms = int(shift.total_seconds()) * 1000
    fired: list[int] = []
    gaps: list[int] = []
    previous: dict[str, Any] | None = None
    for i in range(BACKTEST_WINDOWS):
        begin = int(first.timestamp() * 1000) + i * step_ms
        values = now_rows[begin].values if begin in now_rows else {}
        current_figures = summary(source, values)
        count = current_figures["count"]
        if not count:
            gaps.append(begin)
        references = [begin - k * shift_ms for k in (1, 2, 3) if everything.get(begin - k * shift_ms)]
        reference = sorted(history.get(t, 0) for t in references)
        baseline_count = statistics.median(reference) if reference else None
        checks = []
        for text, (kind, threshold) in zip(monitor.rules, parsed, strict=True):
            value: Any = None
            breached: bool | None = None
            note: str | None = None
            if kind in skipped:
                note = skipped[kind]
            elif kind == "new_code":
                now_codes = codes.get(begin, set())
                if not references:
                    pass  # nothing to compare with: unknown
                elif len(now_codes) >= BACKTEST_CODE_LIMIT:
                    note = "Error code list exceeds 100 values"
                elif any(len(codes.get(t, ())) >= BACKTEST_CODE_LIMIT for t in references):
                    note = "Baseline error code list exceeds 100 values"
                else:
                    seen = set().union(*(codes.get(t, set()) for t in references))
                    value, breached, _ = judge(kind, threshold, new_codes=sorted(now_codes - seen))
            else:
                value, breached, note = judge(
                    kind,
                    threshold,
                    count=count,
                    p95=(current_figures.get("latency_ms") or {}).get("p95"),
                    bad=bad.get(begin, 0) if err_query else None,
                    baseline_count=baseline_count,
                )
            checks.append({"rule": text, "value": value, "breached": breached, "note": note})
        window = {"fingerprint": "backtest", "for": monitor.window, "checks": checks}
        previous = sustain(window, previous, (begin + step_ms) / 1000)
        if previous["state"] == "breached":
            fired.append(begin + step_ms)  # it fires at the check that ends the window
    periods = _periods(fired, CHECK_SECONDS)
    if fired and fired[-1] == int(end.timestamp() * 1000):
        periods[-1]["ongoing"] = True  # still firing at the newest check
    gap_periods = _periods(gaps, CHECK_SECONDS)
    return {
        "operation": monitor.operation,
        "source": source.name,
        "range": s.tr.display(gl.cfg.tz),
        "timezone": gl.cfg.timezone,
        "window_s": CHECK_SECONDS,
        "windows": BACKTEST_WINDOWS,
        "for": monitor.window,
        "baseline": monitor.baseline,
        "searches": len(searches) + resolved[0],
        "skipped": [
            {"rule": r, "reason": skipped[k]} for r, (k, _) in zip(monitor.rules, parsed, strict=True) if k in skipped
        ],
        "fired": periods[:BACKTEST_LISTED],
        "fired_count": len(periods),
        # said apart: the period still firing is the newest, which a long list leaves out
        "still_firing": bool(periods) and periods[-1].get("ongoing", False),
        "no_data": gap_periods[:BACKTEST_LISTED],
        "no_data_windows": len(gaps),
        "no_data_count": len(gap_periods),
    }


async def check_instance(
    app: App,
    instance: str,
    *,
    query: str | None = None,
    streams: str | None = None,
    to_time: str | None = None,
    persist: bool = True,
) -> list[dict[str, Any]]:
    gl = app.gl(instance)
    if not gl.cfg.monitors:
        return []
    signature = settings_hash(gl.cfg)
    s = await open_scope(app, instance, query, streams, "5m", None, to_time)
    key = target(app, instance)
    with database() as con:
        previous = {
            r["operation"]: json.loads(r["body"])
            for r in con.execute("SELECT operation,body FROM monitor_states WHERE target=?", (key,))
        }
    if query or streams or to_time:
        previous = {}

    async def one(monitor: Monitor) -> dict[str, Any]:
        now = time.time()
        try:
            # Queueing shares this deadline: a busy instance becomes explicitly unknown instead
            # of stretching every check interval and preventing any duration from completing.
            async with asyncio.timeout(CHECK_TIMEOUT), gate(gl):
                current = await evaluate(s, monitor)
        except (GraylogError, ToolInputError, ConfigError, TimeoutError) as exc:
            note = "Monitor check exceeded its time budget" if isinstance(exc, TimeoutError) else str(exc)
            current = {
                "operation": monitor.operation,
                "for": monitor.window,
                "checks": [{"rule": r, "value": None, "breached": None, "note": note} for r in monitor.rules],
            }
        current["settings_hash"] = signature
        clean = app.redactor.value(sustain(current, previous.get(monitor.operation), now))
        # Only the periodic checker writes live duration state. Model scans are observations.
        if persist:
            with database() as con, con:
                con.execute(
                    "INSERT OR REPLACE INTO monitor_states VALUES (?,?,?)",
                    (key, monitor.operation, json.dumps(clean)),
                )
        return clean

    return await asyncio.gather(*(one(monitor) for monitor in gl.cfg.monitors))


async def checker_loop(get_app: Any) -> None:
    while True:
        next_check = asyncio.get_running_loop().time() + CHECK_SECONDS
        try:
            app = await get_app()
            results = await asyncio.gather(
                *(
                    check_instance(app, cfg.name)
                    for cfg in app.config.instances.values()
                    if cfg.monitors and not cfg.unavailable
                ),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, Exception):
                    log.error("Operation monitor check failed: %s", result)
        except asyncio.CancelledError:
            raise
        except ConfigError:
            # The admin page also runs before its first environment has been configured.
            log.debug("Operation monitors are waiting for a valid configuration")
        except Exception:
            log.exception("Operation monitor check failed")
        await asyncio.sleep(max(0, next_check - asyncio.get_running_loop().time()))


@contextlib.asynccontextmanager
async def lifespan(get_app: Any):
    task = asyncio.create_task(checker_loop(get_app))
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
