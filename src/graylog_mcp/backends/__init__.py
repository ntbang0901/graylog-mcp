"""Version detection and API selection.

On first use (eagerly at startup) the instance version is read from
``GET /api/system`` (or ``GET /api/`` when the token may not read system info),
then an ordered list of APIs is chosen:

==============  ==============================  ======================================
version         messages                        aggregations
==============  ==============================  ======================================
4.x - 5.1       universal -> views              views pivot
5.2 and later   universal -> views -> scripting  scripting aggregate -> views pivot
==============  ==============================  ======================================

An API answering 404/405/501 is dropped for the rest of the process and the
next one is used; the choice is shown by ``list_instances``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import difflib
import logging
import re
import time
from collections.abc import Awaitable, Callable, Collection
from typing import Any, TypeVar

import httpx

from graylog_mcp.backends.base import (
    COUNT,
    AggResult,
    AggRow,
    MessagePage,
    MessageQuery,
    Metric,
    RawMessage,
    is_number_type,
)
from graylog_mcp.backends.scripting import MISSING, ScriptingBackend
from graylog_mcp.backends.universal import UniversalBackend
from graylog_mcp.backends.views import ViewsBackend
from graylog_mcp.client import (
    AuthError,
    GraylogClient,
    GraylogError,
    NotFound,
    PermissionDenied,
    QueryError,
    UnsupportedVersion,
    narrowed_queries,
)
from graylog_mcp.config import DEFAULT_GROUP_FIELDS, GROUP_FIELD_NAMES, InstanceConfig
from graylog_mcp.focus import wants_everything
from graylog_mcp.shaping import normalize_template
from graylog_mcp.timerange import TimeRange

log = logging.getLogger(__name__)
T = TypeVar("T")

MIN_VERSION = (4, 0, 0)
STREAM_CACHE_SECONDS = 300
SAMPLE_SIZE = 1000  # messages read to count the values of a field Graylog cannot aggregate
SAMPLE_PAGE = 500
TEXT_FIELDS = frozenset({"message", "full_message"})
_OBJECT_ID = re.compile(r"^[0-9a-f]{24}$")
# metrics over the values of a field, which OpenSearch/Elasticsearch compute only on numbers and dates
VALUE_FUNCTIONS = frozenset({"min", "max", "avg", "sum", "percentile", "stddev", "variance"})
# the cause they name when one of those meets a keyword field; Graylog passes it on in the search error
_REFUSED_FIELD = re.compile(r"Field \[([^\]]+)\] of type \[[^\]]+\] is not supported for aggregation")


def parse_version(raw: str) -> tuple[int, int, int]:
    m = re.match(r"\s*v?(\d+)\.(\d+)(?:\.(\d+))?", raw or "")
    if not m:
        raise UnsupportedVersion(f"cannot parse Graylog version {raw!r}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)


def _query_failure(exc: GraylogError) -> bool:
    """Errors a malformed query may produce: 400, or a 500 from the search backend
    ('all shards failed' on 6.x+, 'Missing search type result!' on 4.x-5.x universal search)."""
    return isinstance(exc, QueryError) or exc.status == 500


def _looks_like_syntax(exc: GraylogError) -> bool:
    text = str(exc)
    return any(s in text for s in ("shards failed", "search_phase_execution", "parse", "Missing search type result"))


def _hides_reason(exc: GraylogError) -> bool:
    """Universal search on 4.x-5.x answers any failed search with this; views search names the cause."""
    return exc.status == 500 and "Missing search type result" in str(exc)


def _too_many_clauses(exc: GraylogError) -> bool:
    """A word without a field is looked for in every text field of the index, so a few OR-ed words can pass the
    search backend's clause limit (1024)."""
    text = str(exc).lower()
    return "too_many_nested_clauses" in text or "too_many_clauses" in text or "maxclausecount" in text


def _gone(exc: GraylogError) -> bool:
    """The endpoint does not exist on this version."""
    return isinstance(exc, NotFound) or exc.status in (405, 501)


def _not_aggregatable(exc: GraylogError) -> bool:
    """OpenSearch/Elasticsearch refuse to aggregate full-text (analysed) fields such as ``message``."""
    text = str(exc).lower()
    return "fielddata" in text or "not optimised for operations" in text or "not optimized for operations" in text


def _refused_field(exc: GraylogError) -> str | None:
    match = _REFUSED_FIELD.search(str(exc))
    return match.group(1) if match else None


def _over(metric: Metric, fields: Collection[str]) -> bool:
    return metric.function in VALUE_FUNCTIONS and metric.field in fields


def _demote(apis: list[str], denied: list[str]) -> None:
    """Keep refused APIs as a last resort, after the one that worked."""
    for name in denied:
        if name in apis:
            apis.remove(name)
            apis.append(name)


class Graylog:
    def __init__(self, cfg: InstanceConfig, transport: httpx.AsyncBaseTransport | None = None):
        self.cfg = cfg
        self.client = GraylogClient(cfg, transport)
        self.version: tuple[int, int, int] | None = None
        self.version_raw: str | None = None
        self.detect_error: str | None = None
        self.message_apis: list[str] = []
        self.aggregation_apis: list[str] = []
        self._lock = asyncio.Lock()
        self._backends: dict[str, Any] = {}
        self._streams: list[dict[str, Any]] | None = None
        self._streams_at = 0.0
        self._field_types: dict[str, str | None] | None = None
        self._field_types_at = 0.0

    # ------------------------------------------------------------------ detection

    async def detect(self) -> None:
        info: dict[str, Any] | None = None
        try:
            info = await self.client.get("system")
        except (NotFound, PermissionDenied):
            info = None
        if not info or "version" not in info:
            info = await self.client.get("")
        raw = str((info or {}).get("version", ""))
        version = parse_version(raw)
        if version < MIN_VERSION:
            raise UnsupportedVersion(
                f"Graylog {raw} on instance '{self.cfg.name}' is not supported (need 4.0 or later)"
            )
        self.version, self.version_raw = version, raw
        modern = version >= (5, 2, 0)
        msg = ["universal", "views", "scripting"] if modern else ["universal", "views"]
        agg = ["scripting", "views"] if modern else ["views"]
        if self.cfg.message_api != "auto":
            msg = [self.cfg.message_api]
        if self.cfg.aggregation_api != "auto":
            agg = [self.cfg.aggregation_api]
        self.message_apis, self.aggregation_apis = msg, agg
        self._backends = {
            "universal": UniversalBackend(self.client),
            "views": ViewsBackend(self.client, version),
            "scripting": ScriptingBackend(self.client),
        }
        self.detect_error = None
        log.info("instance %s: Graylog %s, messages via %s, aggregations via %s", self.cfg.name, raw, msg, agg)

    async def ensure(self) -> None:
        if self.cfg.unavailable:
            raise GraylogError(f"instance '{self.cfg.name}' is not usable: {self.cfg.unavailable}")
        if self.version is not None:
            return
        async with self._lock:
            # another coroutine may have finished detection while we waited for the lock
            if self.version is not None:
                return  # type: ignore[unreachable]
            try:
                await self.detect()
            except GraylogError as exc:
                self.detect_error = str(exc)
                raise

    async def aclose(self) -> None:
        await self.client.aclose()

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.cfg.name,
            "url": self.cfg.url,
            "auth": self.cfg.auth,
            "timezone": self.cfg.timezone,
            **({"description": self.cfg.description} if self.cfg.description else {}),
            **({"group": self.cfg.group} if self.cfg.group else {}),
            **({"environment": self.cfg.environment} if self.cfg.environment else {}),
        }
        if self.version is not None:
            out["version"] = self.version_raw
            out["message_api"] = self.message_apis[0] if self.message_apis else "none available"
            out["aggregation_api"] = self.aggregation_apis[0] if self.aggregation_apis else "none available"
            out["fallbacks"] = {"messages": self.message_apis[1:], "aggregations": self.aggregation_apis[1:]}
            out["status"] = "ok"
        elif self.cfg.unavailable:
            out["status"] = f"not configured: {self.cfg.unavailable}"
        else:
            out["status"] = f"not connected: {self.detect_error}" if self.detect_error else "not checked yet"
        return out

    # ------------------------------------------------------------------ query validation

    async def validate(
        self, query: str, tr: TimeRange, streams: tuple[str, ...] = (), syntax_only: bool = False
    ) -> list[str]:
        """Problems Graylog finds in a query (syntax errors, unknown fields). Empty if none or unavailable.
        ``syntax_only`` leaves out the warnings: a field no message of the range holds is not a broken query."""
        await self.ensure()  # the version decides whether the endpoint exists; unknown, nothing would be checked
        if not query or query.strip() == "*" or self.version is None or self.version < (4, 3, 0):
            return []
        body = {"query": query, "timerange": tr.views(), "streams": list(streams)}
        try:
            data = await self.client.post("search/validate", body)
        except GraylogError:
            return []
        out = []
        for exp in (data or {}).get("explanations") or []:
            msg = str(exp.get("error_message") or exp.get("error_title") or "").strip()
            if not msg or (syntax_only and exp.get("error_type") != "QUERY_PARSING_ERROR"):
                continue
            if exp.get("begin_column") is not None and exp.get("error_type") == "QUERY_PARSING_ERROR":
                msg += f" (columns {exp.get('begin_column')}-{exp.get('end_column')})"
            out.append(msg)
        return out

    async def _explain(self, exc: GraylogError, query: str, tr: TimeRange, streams: tuple[str, ...]) -> None:
        if _too_many_clauses(exc):
            raise QueryError(
                f"query {query!r} expands to too many clauses: a word without a field is looked for in every text "
                "field. Name the field, as in message:(a OR b), or split the query",
                exc.status,
            ) from None
        if _query_failure(exc):
            problems = await self.validate(query, tr, streams)
            if problems:
                raise QueryError(f"invalid query {query!r}: {'; '.join(problems)}", exc.status) from None
            if not isinstance(exc, QueryError) and _looks_like_syntax(exc):
                raise QueryError(
                    f"Graylog could not run query {query!r} ({exc}). Check Lucene syntax: balanced parentheses "
                    "and quotes, upper-case AND/OR/NOT, quote values with special characters",
                    exc.status,
                ) from None

    async def _within_clauses(self, query: str, run: Callable[[str], Awaitable[T]]) -> T:
        """Run a query; when it expands to too many clauses, run it again with its bare words limited to the
        message. ``field:(...)`` only sets the field of the words inside that have none."""
        try:
            return await run(query)
        except GraylogError as exc:
            if not _too_many_clauses(exc):
                raise
        result = await run(f"message:({query})")
        log.info("instance %s: too many clauses; bare words limited to message", self.cfg.name)
        if (narrowed := narrowed_queries.get()) is not None:
            narrowed.append(query)
        return result

    # ------------------------------------------------------------------ messages

    async def search(self, mq: MessageQuery) -> MessagePage:
        await self.ensure()
        try:
            return await self._within_clauses(mq.query, lambda q: self._search(dataclasses.replace(mq, query=q)))
        except GraylogError as exc:
            await self._explain(exc, mq.query, mq.timerange, mq.streams)
            raise

    async def _search(self, mq: MessageQuery) -> MessagePage:
        last: GraylogError | None = None
        denied: list[str] = []
        first_denied: PermissionDenied | None = None
        hidden: GraylogError | None = None
        for name in list(self.message_apis):
            query = mq
            if name == "scripting" and mq.fields is None:
                # the Scripting API only returns the fields it is asked for
                query = dataclasses.replace(mq, fields=self.wanted_fields)
            try:
                page = await self._backends[name].search(query)
            except PermissionDenied as exc:
                # a role may allow one search API and not another (e.g. views but not universal search)
                log.warning("instance %s: %s message API refused (%s); trying the next one", self.cfg.name, name, exc)
                denied.append(name)
                first_denied = first_denied or exc
                continue
            except GraylogError as exc:
                if _hides_reason(exc) and name != self.message_apis[-1]:
                    hidden = exc
                    continue
                if not _gone(exc):
                    raise
                log.warning("instance %s: %s message API unavailable (%s); falling back", self.cfg.name, name, exc)
                self.message_apis.remove(name)
                last = exc
                continue
            _demote(self.message_apis, denied)
            return page
        if hidden is not None:
            raise hidden
        if first_denied is not None:
            raise PermissionDenied(f"{first_denied} (also refused: {', '.join(denied[1:]) or 'no other API'})", 403)
        raise GraylogError(f"no message search API is available on instance '{self.cfg.name}': {last}")

    @property
    def wanted_fields(self) -> tuple[str, ...]:
        cfg = self.cfg
        names = [
            *cfg.default_fields,
            *cfg.service_fields,
            *cfg.trace_fields,
            *cfg.group_fields.values(),
            "full_message",
            "streams",
        ]
        return tuple(dict.fromkeys(names))

    async def find_message(self, msg_id: str, tr: TimeRange) -> RawMessage | None:
        """Locate a message by id. Prefers the views search, which also reports the index."""
        await self.ensure()
        mq = MessageQuery(query=f'_id:"{msg_id}"', timerange=tr, limit=1)
        page = None
        try:
            page = await self._backends["views"].search(mq)
        except (AuthError, NotFound):
            raise
        except GraylogError:
            page = None
        if page is None or not page.messages:
            page = await self.search(mq)
        return page.messages[0] if page.messages else None

    async def get_message(self, index: str, msg_id: str) -> RawMessage:
        await self.ensure()
        data = await self.client.get(f"messages/{index}/{msg_id}")
        fields = dict((data or {}).get("message") or {})
        return RawMessage(fields=fields, index=data.get("index", index), id=fields.get("_id", msg_id))

    # ------------------------------------------------------------------ aggregations

    async def aggregate(
        self,
        query: str,
        tr: TimeRange,
        streams: tuple[str, ...],
        group_by: list[str],
        limit: int,
        metrics: list[Metric],
    ) -> AggResult:
        await self.ensure()
        try:
            return await self._numbers_only(
                metrics,
                lambda kept: self._within_clauses(
                    query, lambda q: self._aggregate(q, tr, streams, group_by, limit, kept)
                ),
            )
        except GraylogError as exc:
            sampleable = len(group_by) == 1 and all(m.function == "count" or m.field == "timestamp" for m in metrics)
            if _not_aggregatable(exc) and sampleable:
                log.info("instance %s: %s cannot be aggregated; counting a sample", self.cfg.name, group_by[0])
                return await self._sampled(query, tr, streams, group_by[0], limit, metrics)
            await self._explain(exc, query, tr, streams)
            raise

    async def _numbers_only(
        self, metrics: list[Metric], run: Callable[[list[Metric]], Awaitable[AggResult]]
    ) -> AggResult:
        """Run an aggregation without the metrics a text field cannot answer, rather than fail it whole. A field the
        field list reports as text is left out up front; one the search backend refuses anyway (a field mapped as a
        number in one index and as text in an older one) is left out and the search run again. Universal search on
        4.x-5.x hides that cause, so there only the field list helps."""
        dropped: list[str] = []
        if fields := {m.field for m in metrics if m.function in VALUE_FUNCTIONS and m.field}:
            try:
                types = await self.field_types()
            except AuthError:
                raise
            except GraylogError:
                types = {}
            dropped = sorted(f for f in fields if types.get(f) != "date" and not is_number_type(types.get(f)))
        while True:
            try:
                kept = [m for m in metrics if not _over(m, dropped)]
                if metrics and not kept:
                    kept = [COUNT]  # a pivot without any series is never sent to Graylog
                result = await run(kept)
            except GraylogError as exc:
                field = _refused_field(exc)
                if field is None or field in dropped or not any(_over(m, (field,)) for m in metrics):
                    raise
                dropped.append(field)
                continue
            if dropped:
                log.warning("instance %s: %s mapped as text; left out of the metrics", self.cfg.name, dropped)
                result.dropped = tuple(dropped)
            return result

    async def _sampled(
        self, query: str, tr: TimeRange, streams: tuple[str, ...], field: str, limit: int, metrics: list[Metric]
    ) -> AggResult:
        """Count the values of a field over the newest messages; full-text fields are grouped by template
        (numbers, ids and timestamps replaced) so variants of one log line count together."""
        groups: dict[Any, dict[str, Any]] = {}
        seen, total = 0, None
        while seen < SAMPLE_SIZE:
            size = min(SAMPLE_PAGE, SAMPLE_SIZE - seen)
            mq = MessageQuery(query=query, timerange=tr, streams=streams, fields=(field, "timestamp"), limit=size,
                              offset=seen)  # fmt: skip
            page = await self.search(mq)
            total = page.total if total is None else total
            for msg in page.messages:
                value = msg.fields.get(field)
                key: Any
                if value in (None, "", MISSING):
                    key = None
                elif field in TEXT_FIELDS:
                    key = normalize_template(str(value).split("\n", 1)[0], max_len=200)
                else:
                    key = value if isinstance(value, (str, int, float, bool)) else str(value)
                group = groups.setdefault(key, {"count": 0, "min": None, "max": None, "example": value})
                group["count"] += 1
                ts = msg.fields.get("timestamp")
                if isinstance(ts, str):
                    group["min"] = ts if group["min"] is None or ts < group["min"] else group["min"]
                    group["max"] = ts if group["max"] is None or ts > group["max"] else group["max"]
            seen += len(page.messages)
            if len(page.messages) < size:
                break
        rows = [
            AggRow(
                [key],
                {
                    COUNT.name: g["count"],
                    "min(timestamp)": g["min"],
                    "max(timestamp)": g["max"],
                    "example": g["example"],
                },
            )
            for key, g in sorted(groups.items(), key=lambda kv: -kv[1]["count"])
        ]
        present = [r for r in rows if r.keys[0] is not None]
        if by := next((m for m in metrics if m.sort and m.name in ("min(timestamp)", "max(timestamp)")), None):
            present.sort(key=lambda r: r.values[by.name] or "", reverse=by.sort == "desc")  # ISO strings
        present = present[:limit]
        return AggResult(present + [r for r in rows if r.keys[0] is None], total=total, api="sampled", sampled=seen)

    async def _aggregate(
        self,
        query: str,
        tr: TimeRange,
        streams: tuple[str, ...],
        group_by: list[str],
        limit: int,
        metrics: list[Metric],
    ) -> AggResult:
        last: GraylogError | None = None
        denied: list[str] = []
        for name in list(self.aggregation_apis):
            try:
                result = await self._backends[name].aggregate(query, tr, streams, group_by, limit, metrics)
            except AuthError:
                raise
            except PermissionDenied as exc:
                if name == self.aggregation_apis[-1]:
                    raise
                log.warning("instance %s: %s aggregation API refused (%s); trying the next one", self.cfg.name, name,
                            exc)  # fmt: skip
                denied.append(name)
                last = exc
                continue
            except GraylogError as exc:
                if _gone(exc):
                    self.aggregation_apis.remove(name)
                    log.warning("instance %s: %s aggregation API unavailable; falling back", self.cfg.name, name)
                elif name != "views" and "views" in self.aggregation_apis:
                    log.info("instance %s: %s aggregation failed (%s); trying views pivot", self.cfg.name, name, exc)
                last = exc
                continue
            _demote(self.aggregation_apis, denied)
            return result
        raise last or GraylogError(f"no aggregation API is available on instance '{self.cfg.name}'")

    async def histogram(
        self,
        query: str,
        tr: TimeRange,
        streams: tuple[str, ...],
        interval: str,
        metrics: list[Metric] | None = None,
    ) -> AggResult:
        """Date histogram of one search: the count per bucket, or these metrics (percentiles too) per bucket."""
        await self.ensure()
        try:
            return await self._numbers_only(
                metrics or [],
                lambda kept: self._within_clauses(
                    query, lambda q: self._backends["views"].histogram(q, tr, streams, interval, kept or None)
                ),
            )
        except GraylogError as exc:
            await self._explain(exc, query, tr, streams)
            raise

    async def histogram_by(
        self,
        query: str,
        tr: TimeRange,
        streams: tuple[str, ...],
        interval: str,
        field: str | list[str],
        limit: int,
        metrics: list[Metric],
    ) -> AggResult:
        """Date histogram split by the values of one field, or of several together (rows keyed [bucket, value, ...]);
        ``limit`` is the number of values kept per bucket."""
        await self.ensure()
        try:
            return await self._numbers_only(
                metrics,
                lambda kept: self._within_clauses(
                    query, lambda q: self._backends["views"].histogram_by(q, tr, streams, interval, field, limit, kept)
                ),
            )
        except GraylogError as exc:
            await self._explain(exc, query, tr, streams)
            raise

    async def count(self, query: str, tr: TimeRange, streams: tuple[str, ...]) -> int:
        await self.ensure()
        try:
            return await self._within_clauses(query, lambda q: self._backends["views"].count(q, tr, streams))
        except AuthError:
            raise
        except GraylogError as exc:
            if not (_gone(exc) or isinstance(exc, PermissionDenied)):
                await self._explain(exc, query, tr, streams)
                raise
        page = await self.search(MessageQuery(query=query, timerange=tr, streams=streams, limit=1))
        if page.total is None:
            raise GraylogError("this instance cannot report exact counts (no views search or universal search)")
        return page.total

    async def count_by(self, query: str, tr: TimeRange, streams: tuple[str, ...], field: str, limit: int):
        return await self.aggregate(query, tr, streams, [field], limit, [COUNT])

    # ------------------------------------------------------------------ discovery

    async def streams(self, refresh: bool = False) -> list[dict[str, Any]]:
        await self.ensure()
        if refresh or self._streams is None or time.monotonic() - self._streams_at > STREAM_CACHE_SECONDS:
            data = await self.client.get("streams")
            self._streams = list((data or {}).get("streams") or [])
            self._streams_at = time.monotonic()
        return self._streams

    async def resolve_streams(self, names: list[str] | None) -> tuple[str, ...]:
        """Accept stream titles (case-insensitive) or ids; return ids. ``["*"]`` is every stream: no ids."""
        if not names or wants_everything(names):
            return ()
        streams = await self.streams()
        by_id = {s.get("id"): s for s in streams}
        by_title = {str(s.get("title", "")).lower(): s for s in streams}
        out = []
        for name in names:
            key = name.strip()
            if key in by_id:
                out.append(key)
            elif key.lower() in by_title:
                out.append(by_title[key.lower()]["id"])
            elif _OBJECT_ID.match(key):
                out.append(key)  # not visible in the list (permissions) but may still be searchable
            else:
                titles = [str(s.get("title", "")) for s in streams]
                close = difflib.get_close_matches(key, titles, n=3, cutoff=0.5)
                hint = f" Did you mean: {', '.join(close)}?" if close else " describe(what='streams') lists them."
                raise GraylogError(f"unknown stream {name!r} on instance '{self.cfg.name}'.{hint}")
        return tuple(dict.fromkeys(out))

    async def field_types(self) -> dict[str, str | None]:
        """Each field's type; None where Graylog does not say (``system/fields`` on an old server)."""
        if self._field_types is None or time.monotonic() - self._field_types_at > STREAM_CACHE_SECONDS:
            self._field_types = {
                str(f["name"]): str(f["type"]) if f.get("type") else None for f in await self.fields() if f.get("name")
            }
            self._field_types_at = time.monotonic()
        return self._field_types

    async def field_names(self) -> set[str]:
        return set(await self.field_types())

    async def is_numeric(self, field: str) -> bool:
        """False only for a field Graylog maps as text: a percentile or average over it fails the whole search."""
        kind = (await self.field_types()).get(field)
        return is_number_type(kind)

    async def latency_field(self) -> str | None:
        """The first of ``latency_fields`` these logs have as a number. A default such as ``duration_ms`` can be a
        string on one instance and a number on another, so a text one gives way to the next candidate."""
        types = await self.field_types()
        return next((f for f in self.cfg.latency_fields if f in types and is_number_type(types[f])), None)

    async def group_field(self, group_by: str) -> str:
        """The field behind a group name ('exception', 'logger') or the field itself. A default that does not exist
        here gives way to the first of its other names that does; a configured field never does."""
        configured = self.cfg.group_fields.get(group_by)
        if configured is None or configured != DEFAULT_GROUP_FIELDS.get(group_by):
            return configured or group_by
        try:
            names = await self.field_names()
        except GraylogError:
            return configured
        others = GROUP_FIELD_NAMES.get(group_by, ())
        return next((f for f in (configured, *others) if f in names), configured)

    async def fields(self) -> list[dict[str, Any]]:
        await self.ensure()
        try:
            data = await self.client.get("views/fields")
            out = []
            for item in data or []:
                ftype = item.get("type")
                if isinstance(ftype, dict):
                    ftype = ftype.get("type")
                out.append({"name": item.get("name"), "type": ftype})
            if out:
                return out
        except AuthError:
            raise
        except GraylogError:
            pass
        data = await self.client.get("system/fields")
        return [{"name": f, "type": None} for f in (data or {}).get("fields", [])]
