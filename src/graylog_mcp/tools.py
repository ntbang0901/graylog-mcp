"""Tool implementations. Each returns a plain dict; ``server.py`` serializes it.

Everything returned has been redacted and shaped (see ``redact.py`` and
``shaping.py``) and fits the configured character budget.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import statistics
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from graylog_mcp import recover, ui_links
from graylog_mcp.ask.providers import Providers
from graylog_mcp.backends import TEXT_FIELDS, Graylog
from graylog_mcp.backends.base import COUNT, MessageQuery, Metric, RawMessage
from graylog_mcp.client import GraylogError, QueryError, requests_sent
from graylog_mcp.config import Config, InstanceConfig
from graylog_mcp.focus import MIN_SCORE, SAME_NAME, guess_service, mentions_field, name_query, wants_everything
from graylog_mcp.redact import Redactor
from graylog_mcp.shaping import Budget, Shaper, dedup, dumps, group_key, is_error_level, is_internal, truncate
from graylog_mcp.timerange import (
    TimeRange,
    choose_interval,
    format_ts,
    interval_seconds,
    parse_duration,
    parse_graylog_ts,
    parse_time,
    resolve_range,
)

log = logging.getLogger(__name__)
SAMPLE_CHARS = 1500
PAGING_HINT_AT = 100  # messages skipped before a search points at aggregate kind='extract'
_EXCEPTION_HINT = re.compile(r"\b(ERROR|FATAL|CRITICAL|SEVERE|PANIC|Exception|Traceback|panic:)\b")
_LUCENE_FIELD_SPECIAL = re.compile(r'([+\-=&|><!(){}\[\]^"~*?:\\/ ])')


class ToolInputError(ValueError):
    """Bad arguments from the model; the message says how to fix them."""


# --------------------------------------------------------------------------- query helpers


def phrase(value: Any) -> str:
    text = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def escape_field(name: str) -> str:
    return _LUCENE_FIELD_SPECIAL.sub(r"\\\1", name)


def requests_left(app: App) -> int:
    """Graylog requests the current tool call may still send within ``limits.max_requests``. Outside a tool call
    nothing is counted."""
    sent = requests_sent.get()
    return app.config.limits.max_requests - (sent[0] if sent else 0)


def requests_used(app: App) -> str:
    """ "18/20", for the sentence saying why something was left out."""
    sent = requests_sent.get()
    return f"{sent[0] if sent else 0}/{app.config.limits.max_requests}"


def and_queries(*queries: str | None) -> str:
    parts = [q.strip() for q in queries if q and q.strip() and q.strip() != "*"]
    if not parts:
        return "*"
    if len(parts) == 1:
        return parts[0]
    return " AND ".join(f"({p})" for p in parts)


def parse_sort(sort: str | None) -> tuple[str, str]:
    text = (sort or "timestamp:desc").strip()
    if text.lower() in ("asc", "desc"):
        return "timestamp", text.lower()
    field, _, order = text.rpartition(":")
    if not field:
        field, order = text, "desc"
    order = order.lower()
    if order not in ("asc", "desc"):
        raise ToolInputError(f"invalid sort {sort!r}; use 'timestamp:desc', 'asc' or '<field>:asc'")
    return field, order


def parse_ref(ref: str) -> tuple[str | None, str]:
    ref = ref.strip()
    if "/" in ref:
        index, _, msg_id = ref.rpartition("/")
        return index or None, msg_id
    return None, ref


# --------------------------------------------------------------------------- app state


@dataclass
class App:
    config: Config
    instances: dict[str, Graylog]
    redactor: Redactor
    focus_cache: dict[str, FocusScope | None] = field(default_factory=dict)
    providers: Providers = field(default_factory=lambda: Providers([]))  # whom ask may ask; none: its rules alone
    config_stamp: tuple[int, int] | None = None  # (mtime_ns, size) of the config file when last taken up

    @classmethod
    def create(
        cls,
        config: Config,
        transport: Any = None,
        graylog: Callable[[InstanceConfig], Graylog] | None = None,
        provider_transport: Any = None,
    ) -> App:
        """``graylog`` supplies the client of each instance (the shared server reuses them across repositories)."""
        make = graylog or (lambda cfg: Graylog(cfg, transport))
        return cls(
            config=config,
            instances={name: make(cfg) for name, cfg in config.instances.items()},
            redactor=Redactor(config.redaction),
            providers=Providers.create(config.ask.providers, provider_transport),
        )

    def gl(self, name: str | None) -> Graylog:
        cfg = self.config.instance(name)
        return self.instances[cfg.name]

    def shaper(self, gl: Graylog) -> Shaper:
        return Shaper(
            redactor=self.redactor,
            stacktrace=self.config.stacktrace,
            tz=gl.cfg.tz,
            max_value_chars=self.config.limits.max_value_chars,
            default_fields=gl.cfg.default_fields,
        )

    def budget(self, tool_limit: int | None = None) -> Budget:
        limit = self.config.limits.max_output_chars
        return Budget(min(limit, tool_limit) if tool_limit else limit)

    def limit(self, value: int | None) -> int:
        lim = self.config.limits
        if value is None:
            return lim.default_limit
        if value < 1:
            raise ToolInputError("limit must be at least 1")
        return min(value, lim.max_limit)

    def redact_key(self, field: str, value: Any) -> Any:
        if value is None:
            return None
        if self.redactor.is_sensitive_field(field):
            return "[REDACTED]"
        return self.redactor.value(value)

    async def close(self) -> None:
        closing = [gl.aclose() for gl in self.instances.values()]
        await asyncio.gather(*closing, self.providers.aclose(), return_exceptions=True)


# --------------------------------------------------------------------------- focus


@dataclass(frozen=True)
class FocusScope:
    """The focus of one instance, resolved against its fields and streams."""

    field: str | None
    values: tuple[str, ...]
    stream_ids: tuple[str, ...]
    stream_names: tuple[str, ...]
    origin: str  # where the service comes from


WIDEN = "streams=['*'] searches every stream; a query naming a service field (e.g. application:other) another service"


async def _guess_focus(
    gl: Graylog, repo_names: Sequence[str], fields: Sequence[str], stream_ids: tuple[str, ...]
) -> tuple[str, str] | None:
    """The service field and value that clearly name the repository.

    Grouping a day of every service's logs takes a busy Graylog many seconds, so the values are first filtered by
    the name: the last hour when one has the very name, else the whole day, where every contender is seen. Only a
    name spelled differently is left to the list of services of the last hour.
    """
    for window, by_name, min_score in (("1h", True, SAME_NAME), ("24h", True, MIN_SCORE), ("1h", False, MIN_SCORE)):
        tr = resolve_range(window, None, None, gl.cfg.tz, default=window)
        queries = [name_query(escape_field(f), repo_names) if by_name else "*" for f in fields]
        wanted = [(f, q) for f, q in zip(fields, queries, strict=True) if q]
        found = await asyncio.gather(
            *(gl.aggregate(q, tr, stream_ids, [f], 300, [COUNT]) for f, q in wanted), return_exceptions=True
        )
        for (name, _), agg in zip(wanted, found, strict=True):
            if isinstance(agg, QueryError) and by_name:
                continue  # regexes are not allowed here: the list of services is left
            if isinstance(agg, BaseException):
                raise agg
            seen = [str(r.keys[0]) for r in agg.rows if r.keys and r.keys[0] is not None]
            if match := guess_service(repo_names, seen, min_score):
                return name, match
    return None


async def resolve_focus(app: App, gl: Graylog) -> FocusScope | None:
    """[focus] of the repository, resolved once per instance; None when there is none or nothing matched."""
    focus = app.config.focus
    if not focus.active:
        return None
    if gl.cfg.name in app.focus_cache:
        return app.focus_cache[gl.cfg.name]
    try:
        stream_ids = await gl.resolve_streams(list(focus.streams)) if focus.streams else ()
        by_id = {str(s.get("id")): str(s.get("title", "")) for s in await gl.streams()} if stream_ids else {}
        names = await gl.field_names()
        service_fields = [focus.field] if focus.field else [f for f in gl.cfg.service_fields if f in names]
        field_name: str | None = service_fields[0] if service_fields else None
        values, origin = focus.services, "focus.service in the config"
        if not values and focus.auto and focus.repo_names:
            origin = f"guessed from the repository name {focus.repo_names[0]!r}"
            candidates = [f for f in service_fields if f != "source"][:3]
            if found := await _guess_focus(gl, focus.repo_names, candidates, stream_ids):
                field_name, values = found[0], (found[1],)
    except GraylogError as exc:
        log.warning("instance %s: cannot resolve the focus (%s); searching without it", gl.cfg.name, exc)
        return None  # not cached: try again on the next call
    scope = None
    if (values and field_name) or stream_ids:
        scope = FocusScope(field_name if values else None, values if field_name else (), stream_ids,
                           tuple(by_id.get(s, s) for s in stream_ids), origin)  # fmt: skip
    app.focus_cache[gl.cfg.name] = scope
    return scope


async def apply_focus(
    app: App, gl: Graylog, query: str | None, streams: list[str] | None, about: str | None = None
) -> tuple[str, tuple[str, ...], dict[str, Any] | None]:
    """The query and streams to run, narrowed to the repository's service unless the call asks for more:
    streams=['*'] (every stream), explicit streams, a query naming a service field, or ``about`` (the field
    being grouped or counted) being a service field."""
    q = query or "*"
    if wants_everything(streams):
        return q, (), None
    if streams:
        return q, await gl.resolve_streams(streams), None
    scope = await resolve_focus(app, gl)
    if scope is None:
        return q, (), None
    note: dict[str, Any] = {}
    service_fields = {*gl.cfg.service_fields, *([scope.field] if scope.field else [])} - {"source"}
    if scope.field and not mentions_field(query, service_fields) and about not in service_fields:
        clause = " OR ".join(f"{escape_field(scope.field)}:{phrase(v)}" for v in scope.values)
        q = and_queries(clause, query)
        note["service"] = clause
        note["origin"] = scope.origin
    if scope.stream_ids:
        note["streams"] = list(scope.stream_names)
    if not note:
        return q, scope.stream_ids, None
    note["widen"] = WIDEN
    return q, scope.stream_ids, note


def _range(gl: Graylog, range: str | None, from_time: str | None, to_time: str | None, default: str) -> TimeRange:
    try:
        return resolve_range(range, from_time, to_time, gl.cfg.tz, default=default)
    except ValueError as exc:
        raise ToolInputError(str(exc)) from None


def _header(gl: Graylog, tr: TimeRange, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"instance": gl.cfg.name, "range": tr.display(gl.cfg.tz)}
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


def _link(app: App, budget: Budget, out: dict[str, Any], gl: Graylog, tab: str, tr: TimeRange, **view: Any) -> None:
    """Add ``ui``, the explorer link to this view, while an admin page runs; it counts against ``budget``."""
    url = ui_links.link(app, gl.cfg.name, tab, tr, **view)
    if url and budget.take(url):
        out["ui"] = url


def _service(app: App, fields: dict[str, Any], service_fields: tuple[str, ...]) -> str:
    for name in service_fields:
        val = fields.get(name)
        if val not in (None, ""):
            return str(app.redact_key(name, val))
    return "unknown"


def _is_error(fields: dict[str, Any]) -> bool:
    if "level" in fields:
        return is_error_level(fields.get("level"))
    return bool(_EXCEPTION_HINT.search(str(fields.get("message", ""))[:500]))


def error_queries(cfg: InstanceConfig, status_field: str | None) -> tuple[str | None, str]:
    """The business and the technical error query of an instance; ``status_field`` is the HTTP status field its
    logs have, if any. Without a configured query, business errors are status 4xx (None without a status field)
    and technical ones status 5xx or the error query."""
    status = escape_field(status_field) if status_field else None
    business = cfg.business_error_query or (f"{status}:[400 TO 499]" if status else None)
    technical = cfg.technical_error_query or (
        f"{status}:[500 TO 599] OR ({cfg.error_query})" if status else cfg.error_query
    )
    return business, technical


def _ms(a: datetime | None, b: datetime | None) -> int | None:
    if a is None or b is None:
        return None
    return int((b - a).total_seconds() * 1000)


# --------------------------------------------------------------------------- search tools


async def search_logs(
    app: App,
    query: str = "*",
    range: str | None = None,
    from_time: str | None = None,
    to_time: str | None = None,
    streams: list[str] | None = None,
    fields: list[str] | None = None,
    sort: str = "timestamp:desc",
    limit: int | None = None,
    offset: int = 0,
    dedup_lines: bool = True,
    instance: str | None = None,
) -> dict[str, Any]:
    gl = app.gl(instance)
    tr = _range(gl, range, from_time, to_time, "15m")
    sort_field, sort_order = parse_sort(sort)
    if offset < 0:
        raise ToolInputError("offset must be >= 0")
    limit = app.limit(limit)
    effective, stream_ids, focus = await apply_focus(app, gl, query, streams)
    effective, rewritten = await _safe_rewrite(gl, query, effective)

    def run(q: str) -> Any:
        return gl.search(
            MessageQuery(
                query=q,
                timerange=tr,
                streams=stream_ids,
                fields=tuple(fields) if fields and "*" not in fields else None,
                sort_field=sort_field,
                sort_order=sort_order,
                limit=limit,
                offset=offset,
            )
        )

    async with _wildcard_help(app, gl, effective, tr, stream_ids):
        page = await run(effective)
    suggestions: list[dict[str, Any]] | None = None
    if not page.messages and offset == 0:
        rec = await recover.recover(gl, query, effective, tr, stream_ids, focus is not None)
        if rec.auto is not None:  # a fix learned from earlier searches: rerun with it
            page, rewritten = (
                await run(rec.auto.query),
                _rewritten(query, rec.auto.query, [recover.learned_note(rec.auto)]),
            )
            effective = rec.auto.query
        else:
            suggestions = [c.as_dict() for c in rec.suggestions]
    recover.LEARNED.observe(gl.cfg.name, query or "*", len(page.messages))
    shaper = app.shaper(gl)
    shaped = [shaper.message(m.fields, m.index, m.id, select=fields) for m in page.messages]
    budget = app.budget(app.config.limits.search_output_chars)
    out = _header(gl, tr, query=query or "*", focus=focus, total=page.total, offset=offset, rewritten=rewritten)
    _link(app, budget, out, gl, "all", tr, query=effective, streams=streams)
    if page.total is not None:
        more_after_page = offset + len(page.messages) < page.total
    else:
        more_after_page = len(page.messages) == limit
    items = dedup(shaped) if dedup_lines else shaped
    fitted = budget.fit(items)
    if not fitted and items:
        # a single oversized message: return a cut-down copy so paging always moves forward
        fitted = [_minimal(items[0])]
    if dedup_lines:
        if len(items) < len(shaped):
            out["note"] = (
                "repeated lines grouped (count/first/last are within this page); set dedup_lines=false for raw lines"
            )
        # messages are consumed up to the first one whose group did not fit
        shown = {group_key(item.get("sample", item)) for item in fitted}
        consumed = next((i for i, m in enumerate(shaped) if group_key(m) not in shown), len(shaped))
    else:
        consumed = len(fitted)
    if consumed < len(page.messages):
        next_offset: int | None = offset + consumed
    elif more_after_page:
        next_offset = offset + len(page.messages)
    else:
        next_offset = None
    if offset >= PAGING_HINT_AT:
        out["hint"] = (
            "paging to collect values? aggregate kind='extract' reads numbers and words out of up to "
            f"{app.config.limits.max_extract_lines} lines in one call"
        )
    out["returned"] = consumed
    out["messages"] = fitted
    out["truncated"] = budget.truncated
    out["next_offset"] = next_offset
    if not page.messages:
        diagnosis = await _diagnose(app, gl, effective, tr, stream_ids) if offset == 0 else None
        out["hint"] = await _empty_hint(gl, effective, tr, stream_ids, focus, suggestions, diagnosis)
        if suggestions:
            out["suggestions"] = suggestions
        if diagnosis:
            out["diagnosis"] = diagnosis
    return out


@contextlib.asynccontextmanager
async def _wildcard_help(
    app: App, gl: Graylog, query: str, tr: TimeRange, streams: tuple[str, ...]
) -> AsyncIterator[None]:
    """Add the values a refused leading wildcard would have matched to Graylog's error."""
    try:
        yield
    except QueryError as exc:
        if "not allowed as first character" not in str(exc):
            raise
        advice = await recover.leading_wildcards(gl, query, tr, streams, app.redact_key)
        raise QueryError(f"{exc} {advice}".strip(), exc.status) from None


async def _diagnose(
    app: App, gl: Graylog, effective: str, tr: TimeRange, streams: tuple[str, ...]
) -> dict[str, Any] | None:
    """Why a search found nothing (see ``recover.diagnose``); None when there is nothing to tell."""
    return await recover.diagnose(gl, effective, tr, streams, app.redact_key) or None


async def _safe_rewrite(gl: Graylog, query: str, effective: str) -> tuple[str, dict[str, Any] | None]:
    fix = await recover.safe_rewrite(gl, effective)
    return (fix.query, _rewritten(query, fix.query, fix.why)) if fix else (effective, None)


def _rewritten(query: str, ran: str, why: list[str]) -> dict[str, Any]:
    return {"from": query or "*", "ran": ran, "why": why}


def _minimal(item: dict[str, Any]) -> dict[str, Any]:
    msg = item.get("sample", item)
    small = {k: msg[k] for k in ("ts", "source", "level", "ref") if k in msg}
    small["message"] = truncate(str(msg.get("message", "")), 1000)
    small["cut"] = "fields omitted to fit the size limit; use get_message with ref"
    return {**{k: v for k, v in item.items() if k != "sample"}, "sample": small} if "sample" in item else small


async def _empty_hint(
    gl: Graylog,
    query: str,
    tr: TimeRange,
    streams: tuple[str, ...],
    focus: dict[str, Any] | None = None,
    suggestions: list[dict[str, Any]] | None = None,
    diagnosis: dict[str, Any] | None = None,
) -> str:
    problems = await gl.validate(query, tr, streams)
    if suggestions:
        best = suggestions[0]
        where = (
            f" with range={best['range']!r}"
            if best.get("range")
            else " with streams=['*']"
            if best.get("streams")
            else ""
        )
        hint = (f"no matches; {best['query']!r}{where} finds {best['count']} ({best['why']}). "
                "See suggestions (exact counts) and run the one that fits")  # fmt: skip
        return f"{hint}. Graylog says: {'; '.join(problems)}" if problems else hint
    found = recover.summarize(diagnosis) if diagnosis else ""
    if found:
        hint = f"no matches: {found}. See diagnosis"
        return f"{hint}. Graylog says: {'; '.join(problems)}" if problems else hint
    hint = "no matches: widen the range, check field names with describe(what='fields'), or simplify the query"
    if focus:
        hint += ". Only this repository's service was searched (focus); pass streams=['*'] to search every stream"
    return f"{hint}. Graylog says: {'; '.join(problems)}" if problems else hint


async def count_logs(
    app: App,
    query: str = "*",
    range: str | None = None,
    from_time: str | None = None,
    to_time: str | None = None,
    streams: list[str] | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    gl = app.gl(instance)
    tr = _range(gl, range, from_time, to_time, "15m")
    effective, stream_ids, focus = await apply_focus(app, gl, query, streams)
    effective, rewritten = await _safe_rewrite(gl, query, effective)
    async with _wildcard_help(app, gl, effective, tr, stream_ids):
        count = await gl.count(effective, tr, stream_ids)
    suggestions: list[dict[str, Any]] | None = None
    if count == 0:
        rec = await recover.recover(gl, query, effective, tr, stream_ids, focus is not None)
        if rec.auto is not None and rec.auto.count:
            count, effective = rec.auto.count, rec.auto.query
            rewritten = _rewritten(query, rec.auto.query, [recover.learned_note(rec.auto)])
        else:
            suggestions = [c.as_dict() for c in rec.suggestions]
    recover.LEARNED.observe(gl.cfg.name, query or "*", count)
    out = _header(gl, tr, query=query or "*", focus=focus, count=count, rewritten=rewritten)
    if count == 0:
        diagnosis = await _diagnose(app, gl, effective, tr, stream_ids)
        out["hint"] = await _empty_hint(gl, effective, tr, stream_ids, focus, suggestions, diagnosis)
        if suggestions:
            out["suggestions"] = suggestions
        if diagnosis:
            out["diagnosis"] = diagnosis
    return out


async def _fetch_message(app: App, gl: Graylog, ref: str) -> RawMessage:
    index, msg_id = parse_ref(ref)
    if not msg_id:
        raise ToolInputError("ref must be 'index/message_id' (from the 'ref' of a previous result) or a message id")
    if index:
        return await gl.get_message(index, msg_id)
    lookup = parse_duration(gl.cfg.message_lookup_range)
    now = datetime.now(UTC)
    tr = TimeRange(start=now - timedelta(seconds=lookup), end=now, label=f"last {gl.cfg.message_lookup_range}")
    found = await gl.find_message(msg_id.replace('"', ""), tr)
    if found is None:
        raise GraylogError(
            f"message {msg_id!r} not found in the last {gl.cfg.message_lookup_range}; pass the full 'index/id' ref"
        )
    if found.index and found.id:
        return await gl.get_message(found.index, found.id)
    return found


_SHORT_VALUE = 200  # JSON characters; a shorter value is dropped whole rather than trimmed


def _next_cuts(sizes: dict[str, int], over: int) -> list[str]:
    """Long values first; 'message' when trimming it is enough; else short fields, so 'message' keeps some text.
    Short fields come as many as it takes at once: a message can have thousands, and each pass measures the output."""
    # ref is never cut: it is how the model gets back here. A real ts is short; a long one is a log field named ts.
    longest = [k for k, size in sizes.items() if k not in {"ref", "message"} and size > _SHORT_VALUE]
    if longest:
        return [max(longest, key=sizes.__getitem__)]
    message = sizes.get("message", 0)
    if message > _SHORT_VALUE and message - over >= _SHORT_VALUE:
        return ["message"]
    droppable = [k for k in sizes if k not in {"ts", "ref", "source", "level", "message"}]
    picked: list[str] = []
    needed = over - max(0, message - _SHORT_VALUE)
    for key in sorted(droppable, key=lambda k: len(k) + sizes[k], reverse=True):
        picked.append(key)
        needed -= len(key) + sizes[key] + 4  # quotes, colon and comma around them
        if needed <= 0:
            break
    return picked or (["message"] if message > _SHORT_VALUE else [])


def _fit_message(out: dict[str, Any], msg: dict[str, Any], limit: int) -> None:
    """Cut values until ``out`` fits and name them so the model can ask for them; the names have their own share."""
    if len(dumps(out)) <= limit:
        return
    cut: dict[str, int] = {}
    unlisted: set[str] = set()
    out.update(truncated=True, cut_fields=cut, hint="values were cut to fit; pass names from cut_fields in 'fields'")
    sizes = {k: len(dumps(v)) for k, v in msg.items()}
    while (over := len(dumps(out)) - limit) > 0:
        keys = _next_cuts(sizes, over)
        if not keys:
            break
        for key in keys:
            if key not in cut:
                if len(dumps(cut)) + len(dumps(key)) < limit // 4:
                    cut[key] = sizes[key]
                else:
                    unlisted.add(key)
                    out["cut_more"] = len(unlisted)
            if sizes[key] <= _SHORT_VALUE:
                del msg[key], sizes[key]
                continue
            # sizes are in JSON characters and escapes make them longer than the text: keep the same share of the
            # text, and if escapes are uneven the next pass takes the rest
            value = msg[key]
            left = sizes[key] - (len(dumps(out)) - limit)
            fits = isinstance(value, str) and left >= _SHORT_VALUE // 2
            msg[key] = value[: int(len(value) * left / sizes[key])] if fits else f"[omitted: {sizes[key]} chars]"
            sizes[key] = len(dumps(msg[key]))


async def get_message(
    app: App,
    ref: str,
    fields: list[str] | None = None,
    compact_stacktrace: bool = True,
    instance: str | None = None,
) -> dict[str, Any]:
    gl = app.gl(instance)
    raw = await _fetch_message(app, gl, ref)
    shaper = app.shaper(gl)
    msg = shaper.message(
        raw.fields,
        raw.index,
        raw.id,
        select=fields or ["*"],
        limit=app.config.limits.max_message_chars,
        compact=compact_stacktrace,
    )
    stream_ids = raw.fields.get("streams") or []
    if stream_ids:
        try:
            titles = {s.get("id"): s.get("title") for s in await gl.streams()}
            msg["streams"] = [titles.get(s, s) for s in stream_ids]
        except GraylogError:
            msg["streams"] = stream_ids
    out: dict[str, Any] = {"instance": gl.cfg.name, "message": msg}
    limits = app.config.limits
    # naming fields asks for those values: only the overall cap applies then
    limit = limits.max_output_chars if fields else min(limits.max_output_chars, limits.message_output_chars)
    _fit_message(out, msg, limit)
    return out


# --------------------------------------------------------------------------- investigation tools


async def context_around(
    app: App,
    ref: str,
    seconds: int = 30,
    scope: str = "source",
    query: str | None = None,
    limit: int | None = 60,
    instance: str | None = None,
) -> dict[str, Any]:
    gl = app.gl(instance)
    if scope not in ("source", "stream", "all"):
        raise ToolInputError("scope must be 'source', 'stream' or 'all'")
    if seconds <= 0 or seconds > 86400:
        raise ToolInputError("seconds must be between 1 and 86400")
    anchor = await _fetch_message(app, gl, ref)
    ts = parse_graylog_ts(anchor.fields.get("timestamp"))
    if ts is None:
        raise GraylogError("the message has no usable timestamp")
    limit = app.limit(limit)
    scope_query = None
    stream_ids: tuple[str, ...] = ()
    if scope == "source":
        source = anchor.fields.get("source")
        if source in (None, ""):
            raise ToolInputError("the message has no 'source' field; use scope='stream' or 'all'")
        scope_query = f"source:{phrase(source)}"
    elif scope == "stream":
        # ids from get_message; titles when the message came from the Scripting API
        stream_ids = await gl.resolve_streams([str(s) for s in anchor.fields.get("streams") or ()])
    q = and_queries(scope_query, query)
    eps = timedelta(milliseconds=1)
    before_tr = TimeRange(ts - timedelta(seconds=seconds), ts + eps, "before")
    after_tr = TimeRange(ts, ts + timedelta(seconds=seconds), "after")
    half = max(1, limit // 2)
    # each side may contain the anchor itself; fetch one extra to detect more, one for the anchor
    before, after = await asyncio.gather(
        gl.search(MessageQuery(query=q, timerange=before_tr, streams=stream_ids, sort_order="desc", limit=half + 2)),
        gl.search(MessageQuery(query=q, timerange=after_tr, streams=stream_ids, sort_order="asc", limit=half + 2)),
    )
    before_msgs = [m for m in before.messages if not (anchor.id and m.id == anchor.id)]
    after_msgs = [m for m in after.messages if not (anchor.id and m.id == anchor.id)]
    more_before, more_after = len(before_msgs) > half, len(after_msgs) > half
    seen: set[str] = set()
    merged: list[RawMessage] = []
    for m in [*reversed(before_msgs[:half]), anchor, *after_msgs[:half]]:
        key = f"{m.index}/{m.id}" if m.id else repr(sorted(m.fields.items()))
        if key in seen:
            continue
        seen.add(key)
        merged.append(m)
    merged.sort(key=lambda m: parse_graylog_ts(m.fields.get("timestamp")) or ts)
    shaper = app.shaper(gl)
    anchor_key = anchor.id
    lines = []
    distance: dict[int, int] = {}
    for m in merged:
        entry = shaper.message(m.fields, m.index, m.id, limit=SAMPLE_CHARS)
        mts = parse_graylog_ts(m.fields.get("timestamp"))
        delta = _ms(ts, mts) or 0
        entry = {"dt": f"{'+' if delta >= 0 else ''}{delta}ms", **entry}
        if anchor_key and m.id == anchor_key:
            entry["anchor"] = True
        distance[id(entry)] = abs(delta)
        lines.append(entry)
    budget = app.budget(app.config.limits.context_output_chars)
    out: dict[str, Any] = {
        "instance": gl.cfg.name,
        "anchor": shaper.message(anchor.fields, anchor.index, anchor.id, limit=SAMPLE_CHARS),
        "scope": scope,
        "window": {"from": format_ts(before_tr.start, gl.cfg.tz), "to": format_ts(after_tr.end, gl.cfg.tz)},
        "more_before": more_before,
        "more_after": more_after,
    }
    # the header gets half at most: JSON escapes can make a sample far longer than SAMPLE_CHARS
    limits = app.config.limits
    _fit_message(out, out["anchor"], min(limits.max_output_chars, limits.context_output_chars) // 2)
    if "cut_fields" in out:
        out["hint"] = "values of the anchor were cut to fit; get_message with its ref returns them"
    budget.take(out)
    # nearest first: fitting in time order would drop everything after the anchor.
    # Not budget.fit: it stops at the first long line, and shorter lines further out still help.
    kept = {id(entry) for entry in sorted(lines, key=lambda e: distance[id(e)]) if budget.take(entry)}
    out["messages"] = [entry for entry in lines if id(entry) in kept]
    out["truncated"] = budget.truncated or "cut_fields" in out
    return out


async def _sample(app: App, gl: Graylog, query: str, tr: TimeRange, streams: tuple[str, ...]) -> dict | None:
    page = await gl.search(MessageQuery(query=query, timerange=tr, streams=streams, limit=1))
    if not page.messages:
        return None
    m = page.messages[0]
    return app.shaper(gl).message(m.fields, m.index, m.id, limit=SAMPLE_CHARS)


async def _bounded(app: App, coros: Sequence[Awaitable[Any]]) -> list[Any]:
    sem = asyncio.Semaphore(app.config.limits.sample_concurrency)

    async def run(c: Awaitable[Any]) -> Any:
        async with sem:
            try:
                return await c
            except GraylogError:
                return None

    return await asyncio.gather(*(run(c) for c in coros))


def _sampled_note(field: str, sampled: int, total: int | None) -> dict[str, Any]:
    templated = (
        " Variants of one log line (numbers, ids, timestamps) are counted together." if field in TEXT_FIELDS else ""
    )
    return {
        "method": "sampled",
        "sampled": sampled,
        "note": f"'{field}' is a full-text field that Graylog cannot aggregate, so the newest {sampled} of "
        f"{total if total is not None else 'the'} matching messages were counted; counts and percentages refer "
        f"to that sample.{templated}",
    }


async def error_summary(
    app: App,
    range: str | None = "1h",
    from_time: str | None = None,
    to_time: str | None = None,
    streams: list[str] | None = None,
    group_by: str = "exception",
    query: str | None = None,
    limit: int = 10,
    samples: bool = True,
    instance: str | None = None,
) -> dict[str, Any]:
    gl = app.gl(instance)
    tr = _range(gl, range, from_time, to_time, "1h")
    limit = max(1, min(limit, app.config.limits.max_groups))
    field = await gl.group_field(group_by)
    focused, stream_ids, focus = await apply_focus(app, gl, query, streams, about=field)
    q = and_queries(gl.cfg.error_query, focused)
    metrics = [COUNT, Metric("min", "timestamp"), Metric("max", "timestamp")]
    total, agg = await asyncio.gather(
        gl.count(q, tr, stream_ids),
        gl.aggregate(q, tr, stream_ids, [field], limit + 1, metrics),
    )
    rows, missing = agg.split_missing()
    groups = []
    for row in rows[:limit]:
        value = row.keys[0]
        groups.append(
            {
                "value": app.redact_key(field, value),
                "count": int(row.values.get(COUNT.name) or 0),
                "first": format_ts(row.values["min(timestamp)"], gl.cfg.tz)
                if row.values.get("min(timestamp)") is not None
                else None,
                "last": format_ts(row.values["max(timestamp)"], gl.cfg.tz)
                if row.values.get("max(timestamp)") is not None
                else None,
                "_raw": value,
            }
        )
    if agg.sampled is not None:
        for g, row in zip(groups, rows, strict=False):
            example = row.values.get("example")
            g["sample"] = {"message": app.redact_key(field, str(example)[:SAMPLE_CHARS])} if example else None
    elif samples and groups:
        found = await _bounded(
            app,
            [
                _sample(app, gl, and_queries(q, f"{escape_field(field)}:{phrase(g['_raw'])}"), tr, stream_ids)
                for g in groups
            ],
        )
        for g, sample in zip(groups, found, strict=True):
            g["sample"] = sample
    for g in groups:
        g.pop("_raw", None)
    grouped = sum(g["count"] for g in groups)
    out = _header(
        gl, tr, error_query=q, focus=focus, group_by=field, total_errors=total, aggregation_api=agg.api or None
    )
    if agg.sampled is not None:
        out.update(_sampled_note(field, agg.sampled, total))
    out["ungrouped"] = max(0, (agg.sampled if agg.sampled is not None else total) - grouped)
    if missing:
        out["without_field"] = missing
    if not groups and total:
        out["hint"] = (
            f"{total} errors but no values for field '{field}'; it may not exist in these logs. "
            "Try group_by='source' or check names with describe(what='fields')"
        )
    elif not total:
        out["hint"] = f"no messages match error_query {gl.cfg.error_query!r} in this range"
    budget = app.budget()
    budget.take(out)
    out["groups"] = budget.fit(groups)
    out["truncated"] = budget.truncated
    return out


async def log_histogram(
    app: App,
    query: str = "*",
    range: str | None = "1h",
    from_time: str | None = None,
    to_time: str | None = None,
    streams: list[str] | None = None,
    interval: str | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    gl = app.gl(instance)
    tr = _range(gl, range, from_time, to_time, "1h")
    effective, stream_ids, focus = await apply_focus(app, gl, query, streams)
    if interval:
        try:
            unit, secs = interval_seconds(interval)
        except ValueError as exc:
            raise ToolInputError(str(exc)) from None
        if tr.seconds / secs > 500:
            raise ToolInputError(f"interval {interval} gives more than 500 buckets for this range; use a larger one")
    else:
        unit, secs = choose_interval(tr)
    async with _wildcard_help(app, gl, effective, tr, stream_ids):
        agg = await gl.histogram(effective, tr, stream_ids, unit)
    counts: dict[int, int] = {}
    for row in agg.rows:
        t = parse_graylog_ts(row.keys[0] if row.keys else None)
        if t is not None:
            counts[int(t.timestamp())] = int(row.values.get(COUNT.name) or 0)
    # zero-fill, aligned on the buckets Graylog returned (or on the interval otherwise)
    start_epoch = int(tr.start.timestamp())
    end_epoch = int(tr.end.timestamp())
    anchor = min(counts) if counts else start_epoch - start_epoch % secs
    first = anchor - ((anchor - start_epoch) // secs) * secs  # earliest aligned key >= start
    if first > start_epoch:
        first -= secs  # partial bucket covering the start of the range
    keys = sorted(set(_steps(first, end_epoch, secs)) | set(counts))
    tz = gl.cfg.tz
    fmt = "%Y-%m-%d %H:%M" if secs >= 60 else "%Y-%m-%d %H:%M:%S"
    if tr.seconds <= 86400 and secs < 86400:
        fmt = fmt[9:]  # drop the date for ranges within a day
    labels = [datetime.fromtimestamp(k, UTC).astimezone(tz).strftime(fmt) for k in keys]
    values = [counts.get(k, 0) for k in keys]
    buckets = [[label, value] for label, value in zip(labels, values, strict=True)]
    total = agg.total if agg.total is not None else sum(values)
    out = _header(gl, tr, query=query or "*", focus=focus, interval=unit, total=total)
    out["timezone"] = f"{gl.cfg.timezone} ({format_ts(tr.end, tz)[-6:]})"
    if values and any(values):
        peak_i = max(enumerate(values), key=lambda iv: iv[1])[0]
        out["peak"] = {"at": labels[peak_i], "count": values[peak_i]}
        nz = [i for i, v in enumerate(values) if v]
        out["first_nonzero"] = labels[nz[0]]
        out["last_nonzero"] = labels[nz[-1]]
        median = statistics.median(values)
        threshold = max(median * 3, median + 5)
        onset = next((i for i, v in enumerate(values) if v > threshold), None)
        if onset is not None:
            out["onset"] = {"at": labels[onset], "count": values[onset], "median": median}
    budget = app.budget()
    budget.take(out)
    out["buckets"] = budget.fit(buckets)
    out["truncated"] = budget.truncated
    return out


def _steps(start: int, stop: int, step: int):
    v = start
    while v < stop:
        yield v
        v += step


async def top_values(
    app: App,
    field: str,
    query: str = "*",
    range: str | None = "1h",
    from_time: str | None = None,
    to_time: str | None = None,
    streams: list[str] | None = None,
    limit: int = 10,
    instance: str | None = None,
) -> dict[str, Any]:
    gl = app.gl(instance)
    if not field or not field.strip():
        raise ToolInputError("field is required")
    tr = _range(gl, range, from_time, to_time, "1h")
    effective, stream_ids, focus = await apply_focus(app, gl, query, streams, about=field)
    limit = max(1, min(limit, app.config.limits.max_groups))
    async with _wildcard_help(app, gl, effective, tr, stream_ids):
        agg = await gl.aggregate(effective, tr, stream_ids, [field], limit + 1, [COUNT])
    total = agg.total if agg.total is not None else await gl.count(effective, tr, stream_ids)
    rows, missing = agg.split_missing()
    base = agg.sampled if agg.sampled is not None else total  # percentages of what was counted
    values = []
    for row in rows[:limit]:
        count = int(row.values.get(COUNT.name) or 0)
        value: dict[str, Any] = {
            "value": app.redact_key(field, row.keys[0]),
            "count": count,
            "pct": round(100 * count / base, 1) if base else None,
        }
        if agg.sampled is not None and row.values.get("example") not in (None, row.keys[0]):
            value["example"] = app.redact_key(field, str(row.values["example"])[:SAMPLE_CHARS])
        values.append(value)
    out = _header(gl, tr, query=query or "*", focus=focus, field=field, total=total)
    if agg.sampled is not None:
        out.update(_sampled_note(field, agg.sampled, total))
    out["other"] = max(0, (base or 0) - sum(v["count"] for v in values) - missing)
    if missing:
        out["without_field"] = missing
    if not values and total:
        out["hint"] = (
            f"no values for field '{field}' among {total} messages; check the name with describe(what='fields')"
        )
    budget = app.budget()
    budget.take(out)
    out["values"] = budget.fit(values)
    out["truncated"] = budget.truncated
    return out


async def compare_periods(
    app: App,
    split_at: str | None = None,
    window: str = "1h",
    baseline_from: str | None = None,
    baseline_to: str | None = None,
    current_from: str | None = None,
    current_to: str | None = None,
    query: str | None = None,
    errors_only: bool = True,
    group_by: str = "exception",
    streams: list[str] | None = None,
    limit: int = 15,
    instance: str | None = None,
) -> dict[str, Any]:
    gl = app.gl(instance)
    tz = gl.cfg.tz
    now = datetime.now(UTC)
    try:
        span = timedelta(seconds=parse_duration(window))
        if split_at:
            split = parse_time(split_at, tz, now)
            base = TimeRange(split - span, split, "baseline")
            cur = TimeRange(split, min(split + span, now), "current")
        elif baseline_from or current_from:
            if not (baseline_from and baseline_to and current_from):
                raise ToolInputError("give baseline_from, baseline_to and current_from (current_to defaults to now)")
            base = resolve_range(None, baseline_from, baseline_to, tz, now)
            cur = resolve_range(None, current_from, current_to, tz, now)
        else:
            cur = TimeRange(now - span, now, "current")
            base = TimeRange(now - 2 * span, now - span, "baseline")
    except ValueError as exc:
        raise ToolInputError(str(exc)) from None
    if cur.start >= cur.end or base.start >= base.end:
        raise ToolInputError("a period is empty (is split_at in the future?)")

    field = await gl.group_field(group_by)
    focused, stream_ids, focus = await apply_focus(app, gl, query, streams, about=field)
    q = and_queries(gl.cfg.error_query if errors_only else None, focused)
    fetch = max(1, min(limit * 3, app.config.limits.max_groups))
    (total_a, agg_a), (total_b, agg_b) = await asyncio.gather(
        asyncio.gather(gl.count(q, base, stream_ids), gl.aggregate(q, base, stream_ids, [field], fetch, [COUNT])),
        asyncio.gather(gl.count(q, cur, stream_ids), gl.aggregate(q, cur, stream_ids, [field], fetch, [COUNT])),
    )

    def counts(agg) -> dict[Any, int]:
        rows, _missing = agg.split_missing()
        return {r.keys[0]: int(r.values.get(COUNT.name) or 0) for r in rows}

    a, b = counts(agg_a), counts(agg_b)
    # values that fell outside the top list of one period: get their exact count there
    # (rows include the bucket of documents without the field, which also takes a slot)
    cut_a, cut_b = len(agg_a.rows) >= fetch, len(agg_b.rows) >= fetch
    missing_a = sorted((k for k in b if k not in a), key=lambda k: -b[k])[:10] if cut_a else []
    missing_b = sorted((k for k in a if k not in b), key=lambda k: -a[k])[:10] if cut_b else []
    extra = await _bounded(
        app,
        [gl.count(and_queries(q, f"{escape_field(field)}:{phrase(k)}"), base, stream_ids) for k in missing_a]
        + [gl.count(and_queries(q, f"{escape_field(field)}:{phrase(k)}"), cur, stream_ids) for k in missing_b],
    )
    for k, v in zip(missing_a, extra[: len(missing_a)], strict=True):
        if v is not None:
            a[k] = v
    for k, v in zip(missing_b, extra[len(missing_a) :], strict=True):
        if v is not None:
            b[k] = v

    hours_a, hours_b = base.seconds / 3600, cur.seconds / 3600
    groups = []
    for key in set(a) | set(b):
        ca, cb = a.get(key, 0), b.get(key, 0)
        ra, rb = ca / hours_a, cb / hours_b
        ratio = (rb + 0.01) / (ra + 0.01)
        if ca == 0 and cb > 0:
            status = "new"
        elif cb == 0 and ca > 0:
            status = "gone"
        elif ratio >= 2 and cb - ca >= 3:
            status = "increased"
        elif ratio <= 0.5 and ca - cb >= 3:
            status = "decreased"
        else:
            status = "unchanged"
        groups.append(
            {
                "value": app.redact_key(field, key),
                "status": status,
                "baseline": ca,
                "current": cb,
                "ratio": round(ratio, 2) if ca else None,
            }
        )
    order = {"new": 0, "increased": 1, "gone": 2, "decreased": 3, "unchanged": 4}
    groups.sort(key=lambda g: (order[g["status"]], -g["current"], -g["baseline"]))
    rate_a, rate_b = total_a / hours_a, total_b / hours_b
    out: dict[str, Any] = {
        "instance": gl.cfg.name,
        "query": q,
        **({"focus": focus} if focus else {}),
        "group_by": field,
        "baseline": {**base.display(tz), "total": total_a, "per_hour": round(rate_a, 1)},
        "current": {**cur.display(tz), "total": total_b, "per_hour": round(rate_b, 1)},
        "change_pct": round(100 * (rate_b - rate_a) / rate_a, 1) if rate_a else None,
        "summary": {s: sum(1 for g in groups if g["status"] == s) for s in order},
    }
    budget = app.budget()
    budget.take(out)
    out["groups"] = budget.fit(groups[:limit])
    out["truncated"] = budget.truncated or len(groups) > limit
    return out


# --------------------------------------------------------------------------- discovery


async def list_streams(app: App, include_disabled: bool = False, instance: str | None = None) -> dict[str, Any]:
    gl = app.gl(instance)
    streams = await gl.streams(refresh=True)
    items = []
    for s in sorted(streams, key=lambda s: str(s.get("title", "")).lower()):
        if s.get("disabled") and not include_disabled:
            continue
        item = {"id": s.get("id"), "title": s.get("title")}
        if s.get("description"):
            item["description"] = truncate(str(s["description"]), 120)
        if s.get("disabled"):
            item["disabled"] = True
        items.append(item)
    budget = app.budget()
    return {"instance": gl.cfg.name, "count": len(items), "streams": budget.fit(items), "truncated": budget.truncated}


async def list_fields(
    app: App,
    contains: str | None = None,
    include_internal: bool = False,
    instance: str | None = None,
) -> dict[str, Any]:
    gl = app.gl(instance)
    fields = await gl.fields()
    needle = (contains or "").lower()
    items = []
    for f in sorted(fields, key=lambda f: str(f.get("name", "")).lower()):
        name = str(f.get("name") or "")
        if not name or (not include_internal and is_internal(name) and name != "timestamp"):
            continue
        if needle and needle not in name.lower():
            continue
        items.append(f"{name}:{f['type']}" if f.get("type") else name)
    budget = app.budget()
    return {
        "instance": gl.cfg.name,
        "count": len(items),
        "fields": budget.fit(items),
        "truncated": budget.truncated,
        "trace_fields": list(gl.cfg.trace_fields),
        "error_query": gl.cfg.error_query,
        "group_fields": {name: await gl.group_field(name) for name in gl.cfg.group_fields},
    }


async def list_instances(app: App) -> dict[str, Any]:
    async def check(gl: Graylog) -> None:
        with contextlib.suppress(GraylogError):
            await gl.ensure()

    await asyncio.gather(*(check(gl) for gl in app.instances.values()))
    out: dict[str, Any] = {"default": app.config.default_instance}
    cfg = app.config
    if cfg.groups:
        out["default_group"] = cfg.default_group
        out["groups"] = [
            {
                "group": g.name,
                "description": g.description or None,
                "environments": sorted(i.environment or i.name for i in cfg.instances.values() if i.group == g.name),
                "default_environment": g.default_environment or cfg.default_environment,
            }
            for g in cfg.groups.values()
        ]
        out["how_to_choose"] = "instance='<group>/<environment>' (e.g. 'payment/prod'), or just the group name"
    if cfg.environments:
        out["environments"] = {e: d or None for e, d in cfg.environments.items()}
    if cfg.current_repo:
        out["current_repo"] = {"repo": cfg.current_repo, "group": cfg.repo_group}
    if cfg.scope:
        not_loaded = sorted({g for g in cfg.out_of_scope.values() if g})
        out["scope"] = {"groups": list(cfg.scope), "because": cfg.scope_reason, "not_loaded": not_loaded}
    out["instances"] = [gl.status() for gl in app.instances.values()]
    if cfg.focus.active:
        scope = await resolve_focus(app, app.gl(None))
        if scope:
            service = " OR ".join(f"{scope.field}:{phrase(v)}" for v in scope.values) if scope.field else None
            out["focus"] = {"service": service, "streams": list(scope.stream_names) or None, "origin": scope.origin,
                            "widen": WIDEN}  # fmt: skip
        elif cfg.focus.services or cfg.focus.streams:
            out["focus"] = {"configured": cfg.focus.services or cfg.focus.streams, "status": "not resolved"}
        else:
            out["focus"] = {"status": f"no service matches the repository name {cfg.focus.repo_names[0]!r}; "
                            "set [focus] service in .graylog-mcp.toml"}  # fmt: skip
    out["redaction"] = app.redactor.active_rules
    return out


def list_glossary(app: App, instance: str | None = None) -> dict[str, Any]:
    """The team's terms and code shapes; with ``instance``, those that apply to it."""
    glossary = app.config.glossary
    inst = app.gl(instance).cfg if instance else None
    terms = [t for t in glossary.terms.values() if inst is None or t.applies_to(inst)]
    codes = [c for c in glossary.codes.values() if inst is None or c.applies_to(inst)]

    def entry(name: str, **values: Any) -> dict[str, Any]:
        return {"name": name} | {k: list(v) if isinstance(v, tuple) else v for k, v in values.items() if v}

    budget = app.budget()
    # the few code shapes first: a long list of terms must not be what leaves them out
    listed_codes = budget.fit(
        [
            entry(c.name, pattern=c.pattern, fields=c.fields, description=c.description, instances=c.instances)
            for c in codes
        ]
    )
    listed_terms = budget.fit(
        [
            entry(
                t.name,
                aliases=t.aliases,
                description=t.description,
                query=t.query,
                keywords=t.keywords,
                preset=t.preset,
                instances=t.instances,
            )
            for t in terms
        ]
    )
    out: dict[str, Any] = {
        "count": {"terms": len(terms), "codes": len(codes)},
        "terms": listed_terms,
        "codes": listed_codes,
        "truncated": budget.truncated,
    }
    if budget.truncated:
        out["hint"] = "the glossary is longer than one answer: pass instance to list only what applies to it"
    elif not glossary.terms and not glossary.codes:
        out["hint"] = "no glossary configured: add [glossary.terms.<name>] and [glossary.codes.<name>] to the config"
    return out


def list_presets(app: App) -> dict[str, Any]:
    return {
        "presets": [
            {"name": p.name, "tool": p.tool, "description": p.description, "args": p.args}
            for p in app.config.presets.values()
        ]
    }
