"""Suggest configuration from the logs themselves.

Looks at which candidate fields exist and how many messages carry them
(coverage), what the level field contains (syslog numbers or words), and which
application packages appear in stack traces. Read-only like everything else.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from graylog_mcp.backends import Graylog
from graylog_mcp.backends.base import COUNT, MessageQuery, is_number_type
from graylog_mcp.client import GraylogError
from graylog_mcp.config import GROUP_FIELD_NAMES, Workload
from graylog_mcp.field_checks import MAX_SERVICES, is_http_status, splits_services
from graylog_mcp.timerange import resolve_range
from graylog_mcp.tools import App, and_queries, escape_field

if TYPE_CHECKING:
    from graylog_mcp.explorer import Scope

CANDIDATES: dict[str, list[str]] = {
    "service_fields": [
        "service", "service_name", "serviceName", "application_name", "application", "app", "app_name",
        "kubernetes_container_name", "container_name", "k8s_container_name", "facility", "component",
    ],
    "trace_fields": [
        "trace_id", "traceId", "trace.id", "traceid", "correlation_id", "correlationId", "correlation-id",
        "request_id", "requestId", "X-Request-ID", "x_request_id", "x-request-id", "span_id", "spanId",
    ],
    "version_fields": [
        "app_version", "version", "service_version", "application_version", "build", "build_version",
        "release", "git_commit", "commit", "commit_sha", "image_tag", "image", "kubernetes_container_image",
    ],
    "latency_fields": [
        "took_ms", "duration_ms", "elapsed_ms", "latency_ms", "response_time_ms", "response_time",
        "request_time", "duration", "elapsed", "time_taken",
    ],
    "endpoint_fields": [
        "route", "http_route", "http.route", "path", "request_path", "http_path", "uri", "request_uri", "url_path",
        "endpoint", "api",
    ],
    "status_fields": [
        "http_status", "status_code", "statusCode", "http_status_code", "response_status", "http.status_code",
        "status",
    ],
    "code_fields": [
        "error_code", "errorCode", "error_code_name", "app_error_code", "failure_code", "reason_code",
    ],
    **{name: list(fields) for name, fields in GROUP_FIELD_NAMES.items()},
    "level": ["level", "severity", "log_level", "loglevel", "levelname", "Severity", "log.level"],
}  # fmt: skip
MAX_ERROR_SHARE = 0.5  # an error-code field on more of a log type's lines than this does not mean failure
_FRAME_PKG = re.compile(r"\bat ((?:[a-z][\w]*\.){2,})[A-Z$][\w$]*")
_FRAMEWORK = (
    "java.", "javax.", "jdk.", "sun.", "com.sun.", "kotlin.", "kotlinx.", "scala.", "org.springframework.",
    "org.apache.", "io.netty.", "reactor.", "org.hibernate.", "com.fasterxml.", "io.micrometer.", "org.eclipse.",
    "ch.qos.", "org.junit.", "okhttp3.", "com.zaxxer.", "io.grpc.", "org.postgresql.", "com.mysql.", "io.undertow.",
    "org.glassfish.", "jakarta.", "com.google.", "io.opentelemetry.", "feign.", "retrofit2.", "org.slf4j.",
)  # fmt: skip
SYSLOG_WORDS = {"ERROR", "ERR", "FATAL", "CRITICAL", "CRIT", "SEVERE", "PANIC", "EMERG", "ALERT"}


def local_timezone() -> str:
    """The machine's IANA timezone, best effort (TZ, /etc/timezone, /etc/localtime), else UTC."""
    tz = os.environ.get("TZ", "").lstrip(":")
    if "/" in tz:
        return tz
    try:
        name = Path("/etc/timezone").read_text(encoding="utf-8").strip()
        if "/" in name:
            return name
    except OSError:
        pass
    try:
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return "UTC"


def packs_for_timezone(tz: str) -> list[str]:
    if tz in ("Asia/Ho_Chi_Minh", "Asia/Saigon"):
        return ["vn"]
    if tz.startswith("America/"):
        return ["us"]
    if tz.startswith("Europe/London"):
        return ["uk", "eu"]
    if tz.startswith("Europe/"):
        return ["eu"]
    if tz in ("Asia/Kolkata", "Asia/Calcutta"):
        return ["in"]
    return []


def app_packages_from_traces(texts: list[str], limit: int = 3) -> list[str]:
    counts: Counter[str] = Counter()
    for text in texts:
        for match in _FRAME_PKG.finditer(text):
            pkg = match.group(1)
            if pkg.startswith(_FRAMEWORK):
                continue
            parts = pkg.rstrip(".").split(".")
            counts[".".join(parts[:2])] += 1
    return [p for p, n in counts.most_common(limit) if n >= 2]


def error_query_for(level_field: str, values: list[tuple[Any, int]]) -> tuple[str, str]:
    """Error query and the reason, from the observed values of the level field."""
    field = escape_field(level_field)
    numeric = [v for v, _ in values if str(v).strip().isdigit()]
    if values and len(numeric) >= len(values) / 2:
        return f"{field}:<=3", "level values are syslog numbers (0-7)"
    words = sorted({str(v).upper() for v, _ in values if str(v).upper() in SYSLOG_WORDS})
    if words:
        variants = sorted({w for v, _ in values for w in [str(v)] if w.upper() in SYSLOG_WORDS})
        return f"{field}:({' OR '.join(variants)})", f"level values are words ({', '.join(words)})"
    return f"{field}:<=3", "could not tell the level format; assuming syslog numbers"


async def detect(app: App, gl: Graylog, range: str = "24h") -> dict[str, Any]:
    """Field suggestions for one instance, with coverage and (redacted) sample values."""
    tr = resolve_range(range, None, None, gl.cfg.tz)
    fields = {str(f["name"]): f.get("type") for f in await gl.fields() if f.get("name")}
    total = await gl.count("*", tr, ())
    if total == 0:
        return {"total_messages": 0, "hint": f"no messages in the last {range}; try a longer range"}
    present = {cat: [f for f in names if f in fields] for cat, names in CANDIDATES.items()}
    wanted = sorted({f for names in present.values() for f in names})
    sem = asyncio.Semaphore(app.config.limits.sample_concurrency)

    async def coverage(field: str) -> tuple[str, float]:
        async with sem:
            try:
                n = await gl.count(f"_exists_:{escape_field(field)}", tr, ())
            except GraylogError:
                n = 0
        return field, n / total

    cov = dict(await asyncio.gather(*(coverage(f) for f in wanted)))

    async def samples(field: str, limit: int = 5) -> list[tuple[Any, int]]:
        async with sem:
            try:
                agg = await gl.aggregate("*", tr, (), [field], limit, [COUNT])
            except GraylogError:
                return []
        rows, _ = agg.split_missing()
        return [(r.keys[0], int(r.values.get(COUNT.name) or 0)) for r in rows]

    def ranked(cat: str, min_cov: float = 0.01) -> list[str]:
        return sorted((f for f in present[cat] if cov.get(f, 0) >= min_cov), key=lambda f: -cov[f])

    services = ranked("service_fields", 0.2)
    traces = ranked("trace_fields", 0.01)
    versions = ranked("version_fields", 0.2)
    latencies = [f for f in ranked("latency_fields", 0.01) if is_number_type(fields.get(f) or None)]
    exceptions, loggers, levels = ranked("exception", 0.0001), ranked("logger", 0.05), ranked("level", 0.2)
    endpoints, statuses = ranked("endpoint_fields", 0.01), ranked("status_fields", 0.01)

    # a service field must split the logs into a handful of values, not one or thousands
    sample_fields = list(dict.fromkeys([*services[:4], *versions[:2], *traces[:1], *exceptions[:1], *levels[:1],
                                        *endpoints[:3], *statuses[:3]]))  # fmt: skip
    sampled = await asyncio.gather(*(samples(f, MAX_SERVICES) for f in sample_fields))
    sample_values = dict(zip(sample_fields, sampled, strict=True))
    services = [f for f in services if splits_services(len(sample_values.get(f, [])))] or services[:1]
    # a route template has few values; a path with ids in it has thousands, so it comes after
    endpoints = sorted(endpoints[:3], key=lambda f: len(sample_values.get(f, [])) >= MAX_SERVICES)
    statuses = [f for f in statuses[:3] if sample_values.get(f) and all(is_http_status(v) for v, _ in sample_values[f])]

    error_query, error_reason = None, None
    if levels:
        error_query, error_reason = error_query_for(levels[0], sample_values.get(levels[0], []))

    packages: list[str] = []
    q = error_query or "*"
    try:
        page = await gl.search(MessageQuery(query=q, timerange=tr, limit=50))
        texts = [str(m.fields.get(k, "")) for m in page.messages for k in ("full_message", "stacktrace", "message")]
        packages = app_packages_from_traces(texts)
    except GraylogError:
        pass

    def details(names: list[str]) -> list[dict[str, Any]]:
        out = []
        for f in names[:5]:
            item: dict[str, Any] = {"field": f, "coverage_pct": round(100 * cov.get(f, 0), 1)}
            if f in sample_values:
                item["samples"] = [app.redact_key(f, v) for v, _ in sample_values[f][:3]]
                item["distinct_values_seen"] = len(sample_values[f])
            if fields.get(f):
                item["type"] = fields[f]
            out.append(item)
        return out

    suggestion: dict[str, Any] = {}
    if services:
        suggestion["service_fields"] = [*services[:2], "source"] if "source" not in services else services[:3]
    if traces:
        suggestion["trace_fields"] = traces[:4]
    if versions:
        suggestion["version_fields"] = versions[:3]
    if latencies:
        suggestion["latency_fields"] = latencies[:3]
    if endpoints:
        suggestion["endpoint_fields"] = endpoints
    if statuses:
        suggestion["status_fields"] = statuses
    if error_query:
        suggestion["error_query"] = error_query
    group_fields = {}
    if exceptions:
        group_fields["exception"] = exceptions[0]
    if loggers:
        group_fields["logger"] = loggers[0]
    if group_fields:
        suggestion["group_fields"] = group_fields

    return {
        "instance": gl.cfg.name,
        "range": range,
        "total_messages": total,
        "suggested": suggestion,
        "app_packages": packages,
        "error_query_reason": error_reason,
        "evidence": {
            "service": details(services),
            "trace": details(traces),
            "version": details(versions),
            "latency": details(latencies),
            "endpoint": details(endpoints),
            "status": details(statuses),
            "exception": details(exceptions),
            "logger": details(loggers),
            "level": details(levels),
        },
    }


async def _error_code_failure(s: Scope, source: Workload) -> dict[str, str]:
    """A business failure class for a source whose error-code field marks failed requests the status or ok rule
    misses. Only a field named after an error or failure, and only when most lines have none: a code on every line
    also means success. The proposal is reviewed, and the card shows what the query matched."""
    from graylog_mcp.workloads import failure_classes

    code = source.fields.get("code")
    if not code or not any(word in code.lower() for word in ("error", "failure")):
        return {}
    q = and_queries(source.query)
    coded = await s.gl.count(and_queries(q, f"_exists_:{escape_field(code)}"), s.tr, s.streams)
    if not coded or coded > MAX_ERROR_SHARE * await s.gl.count(q, s.tr, s.streams):
        return {}
    query = f"_exists_:{escape_field(code)}"
    if rule := failure_classes(source).get("technical"):
        query = f"{query} AND NOT {rule}"
    return {"business": query} if await s.gl.count(and_queries(q, query), s.tr, s.streams) else {}


async def detect_operations(app: App, gl: Graylog, range: str = "24h") -> dict[str, Any]:
    """Conservative, per-log-type candidates. Detection always saves a pending proposal."""
    from graylog_mcp.config import workload_dict
    from graylog_mcp.configuration import config_path, propose
    from graylog_mcp.explorer import gate, open_scope
    from graylog_mcp.tools import ToolInputError, phrase
    from graylog_mcp.workloads import validate_numeric_role, validate_source

    before = config_path(app).read_text(encoding="utf-8")
    s = await open_scope(app, gl.cfg.name, "*", None, range, None, None)
    names = await gl.field_names()
    discriminator = next((f for f in ("log_type", "logType", "event_type", "eventType") if f in names), None)
    selectors = ["*"]
    if discriminator:
        result = await s.aggregate("*", [discriminator], 20, [COUNT])
        # a value the redactor masks is left out: the selector is written to the configuration as it is
        selectors = [
            f"{escape_field(discriminator)}:{phrase(r.keys[0])}"
            for r in result.rows
            if r.keys[0] is not None and app.redactor.text(str(r.keys[0])) == str(r.keys[0])
        ]
    candidates = [
        "function_name",
        *CANDIDATES["endpoint_fields"],
        "url",
        "consumer",
        "consumer_name",
        "queue",
        "topic",
        "workflow",
    ]
    sources, evidence = [], []
    async with gate(gl):
        for selector in selectors:
            for operation in dict.fromkeys(candidates):
                if operation not in names:
                    continue
                query = and_queries(selector, f"_exists_:{escape_field(operation)}")
                if not await gl.count(query, s.tr, s.streams):
                    continue
                fields = {"operation": operation}
                roles = {
                    "service": CANDIDATES["service_fields"],
                    "method": ["method", "http_method", "httpMethod"],
                    "latency": [*CANDIDATES["latency_fields"], "execution_time"],
                    "status": CANDIDATES["status_fields"],
                    "ok": ["ok", "success", "successful"],
                    "code": CANDIDATES["code_fields"],
                    "parent": ["request_uri", "request_path", "path"],
                }
                kind = (
                    "function"
                    if operation == "function_name"
                    else "consumer"
                    if operation in ("consumer", "consumer_name", "queue", "topic")
                    else "workflow"
                    if operation == "workflow"
                    else "api"
                )
                for role, options in roles.items():
                    if (role == "parent" and kind != "function") or (role == "ok" and "status" in fields):
                        continue
                    for field in options:
                        if (
                            field in names
                            and field != operation
                            and await gl.count(and_queries(query, f"_exists_:{escape_field(field)}"), s.tr, s.streams)
                        ):
                            fields[role] = field
                            break
                w = Workload(
                    f"{kind} · {selector if selector != '*' else operation}",
                    kind,
                    query,
                    fields,
                    "s" if fields.get("latency") == "request_time" else "ms",
                    kind == "api",
                )
                for role in ("latency", "status"):
                    if role in fields:
                        try:
                            await validate_numeric_role(s, w, role)
                        except (ToolInputError, GraylogError):
                            fields.pop(role)
                try:
                    if failure := await _error_code_failure(s, w):
                        w = replace(w, failure=failure)
                    verified = await validate_source(s, w)
                except (ToolInputError, GraylogError):
                    # A failed candidate must not suppress other log types or alternative fields.
                    continue
                if verified["status"] == "needs_extractor":
                    continue  # detection proposes only what can be approved
                sources.append(workload_dict(w))
                evidence.append(verified)
                # One API path field per log type; function/consumer sources still get their own selector.
                if discriminator:
                    break
                if len(sources) >= 10:
                    break
    if not sources:
        return {
            "instance": gl.cfg.name,
            "sources": [],
            "hint": "No structured operation field found. Workflow "
            "steps in message text need a Graylog extractor or pipeline; this server never writes one.",
        }
    # Keep separately stored function logs even when a path candidate was found first.
    return propose(
        app,
        gl.cfg.name,
        "workloads",
        sources,
        {"validation": evidence, "range": range, "heuristic": True},
        before,
        author="detect CLI",
    )
