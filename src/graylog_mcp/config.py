"""Configuration: environment variables plus an optional TOML file.

Everything site-specific (trace fields, redaction rules, timezone, application
packages, ...) lives here so the code stays generic. The configuration is
validated once at startup and any problem raises ``ConfigError`` immediately.

Secrets are never read from the file itself: the file names the environment
variable that holds them (``token_env``, ``password_env``, ...).
"""

from __future__ import annotations

import difflib
import os
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from graylog_mcp.glossary import alias_key
from graylog_mcp.scanrules import BUILTIN_SCAN_RULES


class ConfigError(Exception):
    """Invalid or incomplete configuration."""


class MissingSecret(ConfigError):
    """An environment variable holding a secret is not set (the instance is unusable, the config is valid)."""


DEFAULT_TRACE_FIELDS = [
    "trace_id",
    "traceId",
    "correlation_id",
    "correlationId",
    "request_id",
    "requestId",
    "x_request_id",
    "span_id",
]
DEFAULT_SERVICE_FIELDS = ["service", "service_name", "application", "application_name", "app", "facility", "source"]
DEFAULT_ERROR_QUERY = "level:<=3"
DEFAULT_GROUP_FIELDS = {
    "source": "source",
    "logger": "logger_name",
    "exception": "exception_class",
}
# other names of the same thing, used where the default field does not exist; names that hold a class first
GROUP_FIELD_NAMES = {
    "logger": ("logger_name", "loggerName", "LoggerName", "logger", "log.logger", "logger.name"),
    "exception": (
        "exception_class", "exceptionClass", "exception_type", "exceptionType", "ExceptionType", "error.type",
        "error_type", "error_class", "exception",
    ),
}  # fmt: skip
DEFAULT_FIELDS = ["timestamp", "source", "level", "message"]
DEFAULT_VERSION_FIELDS = [
    "app_version",
    "version",
    "service_version",
    "build",
    "build_version",
    "release",
    "git_commit",
    "commit",
    "image_tag",
]
DEFAULT_LATENCY_FIELDS = [
    "took_ms", "duration_ms", "elapsed_ms", "latency_ms", "response_time_ms", "request_time",
]  # fmt: skip
# The log explorer's API table: a route template first, since a path with ids in it splits one API into many.
DEFAULT_ENDPOINT_FIELDS = ["route", "http_route", "path", "request_path", "uri", "url_path", "endpoint"]
DEFAULT_STATUS_FIELDS = ["http_status", "status_code", "response_status", "status"]
DEFAULT_SLOW_MS = (1000, 3000, 10000)
LATENCY_UNITS = ("auto", "ms", "s")


def resolve_latency_unit(unit: str, field: str | None) -> str:
    """ "ms" or "s"; "auto" means seconds only for a field named like request_time or *_seconds."""
    if unit != "auto":
        return unit
    return "s" if field == "request_time" or (field or "").endswith("_seconds") else "ms"


# Lines that mark a process start/stop or a configuration reload.
DEFAULT_CHANGE_QUERY = (
    '(message:Started AND message:"running for") OR "Shutting down" OR "Graceful shutdown" OR SIGTERM OR '
    '"Server started" OR "Listening on port" OR "Booting worker" OR "configuration reloaded" OR "config reloaded"'
)

API_CHOICES = {
    "message_api": {"auto", "universal", "views", "scripting"},
    "aggregation_api": {"auto", "views", "scripting"},
}


MAX_RESULT_WINDOW = 10_000  # Elasticsearch and OpenSearch refuse offset + limit above this


@dataclass(frozen=True)
class Limits:
    default_limit: int = 50
    max_limit: int = 500
    max_value_chars: int = 2000
    max_message_chars: int = 20000
    max_output_chars: int = 24000
    # lower caps for the tools that return the most text; max_output_chars still applies when it is lower
    search_output_chars: int = 12000
    message_output_chars: int = 4000  # get_message without 'fields'
    context_output_chars: int = 8000
    max_groups: int = 100
    sample_concurrency: int = 4
    scan_concurrency: int = 8
    max_requests: int = 20  # Graylog requests of one trace_request or ask call before optional work is dropped
    max_extract_lines: int = MAX_RESULT_WINDOW  # log lines one aggregate kind='extract' call reads


@dataclass(frozen=True)
class CustomPattern:
    name: str
    pattern: re.Pattern[str]
    replacement: str


@dataclass(frozen=True)
class RedactionConfig:
    packs: tuple[str, ...] = ()
    vn_cmnd: bool = False
    extra_sensitive_fields: tuple[str, ...] = ()
    exclude_fields: tuple[str, ...] = ()
    allow: tuple[re.Pattern[str], ...] = ()
    patterns: tuple[CustomPattern, ...] = ()


@dataclass(frozen=True)
class StacktraceConfig:
    app_packages: tuple[str, ...] = ()
    max_frames: int = 8
    max_app_frames: int = 25


@dataclass(frozen=True)
class Link:
    """How a source joins the layer below it: ``to`` names that source. ``by = "route"`` matches the route in
    ``from_field`` (this source's lines; its operation field when empty) with ``to_field`` (the other's; likewise),
    and the services in ``service_from`` and ``service_to`` when both are given. ``by = "trace"`` follows the
    instance's trace fields."""

    to: str
    by: str
    from_field: str = ""
    to_field: str = ""
    service_from: str = ""
    service_to: str = ""


ROUTE_LINK_KEYS = ("from_field", "to_field", "service_from", "service_to")
MAX_LINKS = 3


@dataclass(frozen=True)
class Workload:
    name: str
    kind: str
    query: str
    fields: dict[str, str]
    latency_unit: str = "ms"
    normalize: bool = False
    # What a failed request is here, by class ("technical", "business"): a Lucene query each. Empty: status 5xx or ok
    # false, as before. A "technical" class falls back to that rule when the source maps status or ok.
    failure: dict[str, str] = field(default_factory=dict)
    links: tuple[Link, ...] = ()


def workload_dict(w: Workload) -> dict[str, Any]:
    """A source as the config writes it: without an empty failure table or links, so older sources keep their
    hashes."""
    out = asdict(w)
    if not out["failure"]:
        del out["failure"]
    if w.links:
        out["links"] = [{k: v for k, v in link.items() if v} for link in out["links"]]
    else:
        del out["links"]
    return out


def _parse_links(data: Any, where: str) -> tuple[Link, ...]:
    if not isinstance(data, list) or len(data) > MAX_LINKS or not all(isinstance(x, dict) for x in data):
        raise ConfigError(
            f'{where}.links: expected at most {MAX_LINKS} tables such as {{ to = "other-source", by = "route" }}'
        )
    out = []
    for item in data:
        _check_keys(f"{where}.links", item, {"to", "by", *ROUTE_LINK_KEYS})
        if item.get("by") not in ("route", "trace"):
            raise ConfigError(f"{where}.links.by: expected route or trace")
        for key, value in item.items():
            if not isinstance(value, str) or not value.strip() or len(value) > 200:
                raise ConfigError(f"{where}.links.{key}: expected a nonempty string (at most 200 characters)")
        if not item.get("to"):
            raise ConfigError(f"{where}.links.to: name the source this one calls")
        if item["by"] == "trace" and any(k in item for k in ROUTE_LINK_KEYS):
            raise ConfigError(f"{where}.links: {', '.join(ROUTE_LINK_KEYS)} belong to a route link")
        if ("service_from" in item) != ("service_to" in item):
            raise ConfigError(f"{where}.links: service_from and service_to go together")
        out.append(Link(**item))
    return tuple(out)


def _check_links(workloads: list[Workload], where: str) -> None:
    kinds = {w.name: w.kind for w in workloads}
    for w in workloads:
        for link in w.links:
            if link.to == w.name or link.to not in kinds:
                raise ConfigError(f"{where}.links: {w.name!r} links to {link.to!r}, which is not another source")
            if "function" in (w.kind, kinds[link.to]):
                raise ConfigError(
                    f"{where}.links: {w.name!r} → {link.to!r}: links join operation sources; functions are listed "
                    "under their operation already"
                )


MAX_FAILURE_CLASSES = 4


@dataclass(frozen=True)
class Monitor:
    operation: str
    rules: tuple[str, ...]
    window: str = "10m"
    baseline: str = "1d"
    source: str = ""


def parse_workloads(data: Any, where: str = "workloads") -> tuple[Workload, ...]:
    if not isinstance(data, list) or len(data) > 30:
        raise ConfigError(f"{where}: expected at most 30 operation sources")
    out = []
    names: set[str] = set()
    roles = {"service", "operation", "method", "latency", "status", "ok", "code", "parent", "child", "parent_function"}
    for item in data:
        if not isinstance(item, dict):
            raise ConfigError(f"{where}: each source must be a table")
        _check_keys(where, item, {"name", "kind", "query", "fields", "latency_unit", "normalize", "failure", "links"})
        for key in ("name", "query"):
            if not isinstance(item.get(key), str) or not item[key].strip() or len(item[key]) > 4000:
                raise ConfigError(f"{where}.{key}: expected a nonempty string (at most 4000 characters)")
        if item["name"] in names:
            raise ConfigError(f"{where}: duplicate source name {item['name']!r}")
        names.add(item["name"])
        if item.get("kind") not in ("api", "consumer", "function", "workflow"):
            raise ConfigError(f"{where}.kind: expected api, consumer, function or workflow")
        fields = item.get("fields")
        if not isinstance(fields, dict) or not fields.get("operation"):
            raise ConfigError(f"{where}.fields: an operation field is required")
        _check_keys(f"{where}.fields", fields, roles)
        if any(not isinstance(v, str) or not v.strip() or len(v) > 200 for v in fields.values()):
            raise ConfigError(f"{where}.fields: expected nonempty field names (at most 200 characters)")
        if "status" in fields and "ok" in fields:
            raise ConfigError(f"{where}.fields: use status or ok")
        if "parent_function" in fields:
            function_field = fields.get("child") or (fields["operation"] if item["kind"] == "function" else None)
            if not function_field:
                raise ConfigError(
                    f"{where}.fields: parent_function names the calling function, so the source must be a "
                    "function source (kind function, or a child field)"
                )
            if fields["parent_function"] == function_field:
                raise ConfigError(f"{where}.fields: parent_function must be another field than the function field")
        unit = item.get("latency_unit", "ms")
        if unit not in ("ms", "s"):
            raise ConfigError(f"{where}.latency_unit: expected ms or s")
        normalize = item.get("normalize", False)
        if not isinstance(normalize, bool):
            raise ConfigError(f"{where}.normalize: expected true or false")
        failure = item.get("failure", {})
        if not isinstance(failure, dict) or len(failure) > MAX_FAILURE_CLASSES:
            raise ConfigError(
                f"{where}.failure: expected a table of at most {MAX_FAILURE_CLASSES} classes, such as "
                "failure.business = 'result:\"REJECTED\"'"
            )
        for name, query in failure.items():
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,23}", name):
                raise ConfigError(f"{where}.failure: class names are lower case words such as technical or business")
            if not isinstance(query, str) or not query.strip() or len(query) > 4000:
                raise ConfigError(f"{where}.failure.{name}: expected a nonempty query (at most 4000 characters)")
        links = _parse_links(item.get("links", []), where)
        out.append(
            Workload(item["name"], item["kind"], item["query"], dict(fields), unit, normalize, dict(failure), links)
        )
    _check_links(out, where)
    return tuple(out)


def parse_monitor_rule(text: Any) -> tuple[str, float]:
    if text == "new error code":
        return "new_code", 0
    if isinstance(text, str):
        m = re.fullmatch(r"\s*(p95|err|traffic)\s*([><])\s*(\d+(?:\.\d+)?)\s*(ms|s|%)\s*", text)
        if m:
            role, op, number, unit = m.groups()
            value = float(number)
            if role == "p95" and op == ">" and unit in ("ms", "s") and value > 0:
                return role, value * (1000 if unit == "s" else 1)
            if (
                role in ("err", "traffic")
                and unit == "%"
                and 0 < value <= 100
                and op == (">" if role == "err" else "<")
            ):
                return role, value
    raise ConfigError("monitor rule: use 'p95 > 1000ms', 'err > 2%', 'traffic < 50%' or 'new error code'")


def parse_monitors(data: Any, where: str = "monitors") -> tuple[Monitor, ...]:
    from graylog_mcp.timerange import parse_duration

    if not isinstance(data, list) or len(data) > 100:
        raise ConfigError(f"{where}: expected at most 100 monitors")
    out = []
    names: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            raise ConfigError(f"{where}: each monitor must be a table")
        _check_keys(where, item, {"operation", "rules", "for", "baseline", "source"})
        operation = item.get("operation")
        if not isinstance(operation, str) or not operation.strip() or len(operation) > 2000:
            raise ConfigError(f"{where}.operation: expected an operation key (at most 2000 characters)")
        if operation in names:
            raise ConfigError(f"{where}: duplicate operation {operation!r}")
        names.add(operation)
        source = item.get("source", "")
        if not isinstance(source, str) or len(source) > 4000:
            raise ConfigError(f"{where}.source: expected a source name (at most 4000 characters)")
        rules = _str_list(f"{where}.rules", item.get("rules"))
        if not 1 <= len(rules) <= 4 or len(set(rules)) != len(rules):
            raise ConfigError(f"{where}.rules: expected 1 to 4 distinct rules")
        for rule in rules:
            parse_monitor_rule(rule)
        window, baseline = item.get("for", "10m"), item.get("baseline", "1d")
        try:
            seconds = parse_duration(window) if isinstance(window, str) else 0
        except ValueError as exc:
            raise ConfigError(f"{where}.for: {exc}") from None
        if not 60 <= seconds <= 86400:
            raise ConfigError(f"{where}.for: use a window from 1m to 1d")
        if baseline not in ("1d", "7d"):
            raise ConfigError(f"{where}.baseline: expected 1d or 7d")
        out.append(Monitor(operation, rules, window, baseline, source))
    return tuple(out)


@dataclass(frozen=True)
class InstanceConfig:
    name: str
    url: str
    auth: str  # "token" | "basic"
    description: str = ""
    unavailable: str | None = None  # why the instance cannot be used (missing secret)
    secret_env: str | None = None  # name of the variable holding the token or password (never the value)
    group: str | None = None  # system / product line, e.g. "payment"
    environment: str | None = None  # e.g. "prod"
    token: str | None = None
    username: str | None = None
    username_env: str | None = None  # name of the variable holding the username of basic auth, when not written
    password: str | None = None
    verify_tls: bool = True
    ca_bundle: str | None = None
    proxy: str | None = None
    timeout: float = 30.0
    max_concurrency: int = 16  # requests in flight to this instance, across every tool call and session
    retries: int = 2  # extra attempts after a connection error, 429 or 502/503/504
    timezone: str = "UTC"
    trace_fields: tuple[str, ...] = tuple(DEFAULT_TRACE_FIELDS)
    service_fields: tuple[str, ...] = tuple(DEFAULT_SERVICE_FIELDS)
    error_query: str = DEFAULT_ERROR_QUERY
    group_fields: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_GROUP_FIELDS))
    default_fields: tuple[str, ...] = tuple(DEFAULT_FIELDS)
    message_api: str = "auto"
    aggregation_api: str = "auto"
    message_lookup_range: str = "30d"
    version_fields: tuple[str, ...] = tuple(DEFAULT_VERSION_FIELDS)
    latency_fields: tuple[str, ...] = tuple(DEFAULT_LATENCY_FIELDS)
    change_query: str = DEFAULT_CHANGE_QUERY
    endpoint_fields: tuple[str, ...] = tuple(DEFAULT_ENDPOINT_FIELDS)
    status_fields: tuple[str, ...] = tuple(DEFAULT_STATUS_FIELDS)
    business_error_query: str = ""  # empty: a status from 400 to 499
    technical_error_query: str = ""  # empty: a status from 500 to 599, or error_query
    slow_ms: tuple[int, ...] = DEFAULT_SLOW_MS
    latency_unit: str = "auto"  # "auto": ms, but seconds for a field named like request_time
    aliases: tuple[str, ...] = ()  # words of a question that mean this instance, beside its own names
    provider_data: str = "question_and_logs"  # one of PROVIDER_DATA: what ask may hand to a provider here
    remote_access: bool = False  # offered to the clients paired over [http.oauth]
    workloads: tuple[Workload, ...] = ()
    monitors: tuple[Monitor, ...] = ()

    @property
    def api_base(self) -> str:
        return self.url + "/api/"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def _applies(instances: tuple[str, ...], inst: InstanceConfig) -> bool:
    """``instances`` names instances, groups or environments; empty means everywhere."""
    if not instances:
        return True
    names = {inst.name.lower(), (inst.group or "").lower(), (inst.environment or "").lower()} - {""}
    return any(i.lower() in names for i in instances)


@dataclass(frozen=True)
class GlossaryTerm:
    """A word of the team's own (see graylog_mcp.glossary) and what it stands for in the logs."""

    name: str
    aliases: tuple[str, ...]  # as written in the config
    description: str = ""
    query: str = ""  # Lucene filter ANDed into a search; empty: the term filters nothing
    keywords: tuple[str, ...] = ()  # plain words to match log text with
    preset: str | None = None
    instances: tuple[str, ...] = ()  # only on these instances, groups or environments; empty: everywhere

    def applies_to(self, inst: InstanceConfig) -> bool:
        return _applies(self.instances, inst)


@dataclass(frozen=True)
class CodeKind:
    """What one kind of business code (an order, a transaction) looks like."""

    name: str
    pattern: str
    fields: tuple[str, ...] = ()  # fields holding the code, searched before full text
    description: str = ""
    instances: tuple[str, ...] = ()

    def applies_to(self, inst: InstanceConfig) -> bool:
        return _applies(self.instances, inst)


DEFAULT_ERROR_WORDS = ("lỗi", "error", "errors", "fail", "failed", "failure", "thất bại", "sự cố", "bug")
DEFAULT_TECHNICAL_WORDS = (
    "exception", "timeout", "time out", "crash", "sập", "treo", "lỗi hệ thống", "5xx", "stack trace",
    "connection refused", "không kết nối được",
)  # fmt: skip
DEFAULT_BUSINESS_WORDS = (
    "bị từ chối", "từ chối", "declined", "rejected", "không hợp lệ", "invalid", "validation", "4xx",
)  # fmt: skip


@dataclass(frozen=True)
class ErrorWords:
    """The words of a question that say which errors it is about."""

    either: tuple[str, ...] = DEFAULT_ERROR_WORDS  # technical and business alike
    technical: tuple[str, ...] = DEFAULT_TECHNICAL_WORDS
    business: tuple[str, ...] = DEFAULT_BUSINESS_WORDS


@dataclass(frozen=True)
class Glossary:
    terms: dict[str, GlossaryTerm] = field(default_factory=dict)
    codes: dict[str, CodeKind] = field(default_factory=dict)
    error_words: ErrorWords = ErrorWords()

    def terms_for(self, inst: InstanceConfig) -> list[GlossaryTerm]:
        return [t for t in self.terms.values() if t.applies_to(inst)]

    def codes_for(self, inst: InstanceConfig) -> list[CodeKind]:
        return [c for c in self.codes.values() if c.applies_to(inst)]


@dataclass(frozen=True)
class Preset:
    name: str
    description: str
    tool: str
    args: dict[str, Any]


@dataclass(frozen=True)
class PromptArgument:
    name: str
    description: str = ""
    default: str | None = None  # None: the user must give it


@dataclass(frozen=True)
class TeamPrompt:
    """A prompt of the team's own: ``text`` with ``{argument}`` placeholders, offered next to the built-in ones."""

    name: str
    text: str
    title: str = ""
    description: str = ""
    arguments: tuple[PromptArgument, ...] = ()


SEVERITIES = ("critical", "high", "medium", "low")


@dataclass(frozen=True)
class ScanRule:
    """One check run by the ``scan`` tool. It fires when ``count > threshold``, when the rate grew by
    ``growth`` with at least ``min_count`` matches and the rise is significant at ``confidence``, or, with
    ``new_groups``, when a ``group_by`` value absent from the baseline shows up at least ``min_count`` times.
    ``per_traffic`` compares the share of traffic (matches / ``traffic_query`` matches) instead of the rate per
    second, so errors that only follow traffic do not fire."""

    name: str
    description: str = ""
    query: str = "*"
    errors_only: bool = False  # AND the instance's error_query
    severity: str = "medium"
    threshold: int | None = None
    growth: float | None = None
    min_count: int = 1
    group_by: str | None = None
    new_groups: bool = False
    baseline: str | None = None  # length of the period before the window; default: the window's length
    baseline_shift: str | None = None  # compare with the window shifted back by this ('1d', '7d'), seasonally
    baseline_periods: int | None = None  # how many shifted periods (their median is the baseline); default 3
    per_traffic: bool = False
    traffic_query: str = "*"  # what counts as traffic for per_traffic
    confidence: float = 0.99  # a growth must be this unlikely to be chance
    exclude: str | None = None  # Lucene query of noise to drop
    requires: tuple[str, ...] = ()  # skip unless one of these fields exists
    instances: tuple[str, ...] = ()  # only on these instances, groups or environments; empty: everywhere
    tags: tuple[str, ...] = ()
    builtin: bool = False

    def applies_to(self, inst: InstanceConfig) -> bool:
        return _applies(self.instances, inst)


@dataclass(frozen=True)
class ScanConfig:
    rules: dict[str, ScanRule] = field(default_factory=dict)  # enabled rules, built-in and configured
    exclude: str | None = None  # noise dropped from every rule
    disabled: tuple[str, ...] = ()


CHATGPT_REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"


@dataclass(frozen=True)
class OAuthConfig:
    """[http.oauth]: the channel for a client on the internet (ChatGPT web), served on a port of its own that
    a tunnel the user runs forwards to."""

    enabled: bool = False
    public_url: str = ""  # the tunnel's https address, without a path
    host: str = "127.0.0.1"
    port: int = 8766
    allowed_redirects: tuple[str, ...] = (CHATGPT_REDIRECT,)
    access_minutes: int = 60
    refresh_days: int = 7


@dataclass(frozen=True)
class HttpConfig:
    host: str = "127.0.0.1"
    port: int = 8000
    path: str = "/mcp"
    auth_token: str | None = None
    allowed_hosts: tuple[str, ...] = ()
    # whether a shared server may read a repository folder named by a client; None: only on a loopback address
    repo_paths: bool | None = None
    oauth: OAuthConfig = OAuthConfig()


@dataclass(frozen=True)
class TimeSettings:
    """How ``ask`` reads time phrases (see graylog_mcp.ask.when). Parts of the day are hours, the end excluded."""

    morning: tuple[int, int] = (6, 12)
    noon: tuple[int, int] = (11, 14)
    afternoon: tuple[int, int] = (12, 18)
    evening: tuple[int, int] = (18, 24)
    night: tuple[int, int] = (22, 6)  # ends on the next day
    week_start: int = 0  # 0 Monday .. 6 Sunday
    day_first: bool = True  # 12/11 is 12 November


INTENT_WORDS: dict[str, tuple[str, ...]] = {
    "count": (
        "bao nhiêu", "mấy lần", "mấy lỗi", "số lượng", "số lần", "đếm", "tổng số", "tần suất",
        "how many", "how much", "number of", "count", "how often",
    ),
    "compare": (
        "so với", "so sánh", "thay đổi", "khác gì", "khác nhau", "khác biệt", "tăng", "giảm", "nhiều hơn", "ít hơn",
        "tệ hơn", "what changed", "compare", "compared", "difference", "differ", "different", "versus", "vs",
        "more than", "increase", "increased", "decrease", "worse", "better", "than before", "before and after",
    ),
    "root_cause": (
        "nguyên nhân", "do đâu", "tại đâu", "hỏng trước", "hỏng đầu tiên", "dịch vụ nào", "service nào",
        "root cause", "broke first", "which service", "what is causing", "what's causing", "causing", "cause of",
        "incident", "outage",
    ),
    "error_summary": (
        "lỗi gì", "lỗi nào", "những lỗi", "các lỗi", "loại lỗi", "tổng hợp", "thống kê", "tóm tắt", "phổ biến",
        "hay gặp", "nhiều nhất", "which errors", "what errors", "main errors", "top errors", "most common",
        "common errors", "summary", "summarize", "overview", "kinds of errors",
    ),
    "follow_flow": (
        "bước nào", "từng bước", "lần lại", "go wrong", "goes wrong", "went wrong", "breaks",
    ),
    "search": (
        "log", "logs", "dòng log", "show me", "cho xem", "cho tôi xem", "liệt kê", "list", "find", "tìm", "search",
    ),
    "trace_code": ("hành trình", "đi qua đâu", "đi tới đâu", "đi đến đâu", "history of"),
    # not intents of their own: "why" about the whole system asks for the root cause, about one thing for its flow
    "why": ("tại sao", "vì sao", "sao lại", "why"),
    "whole_system": ("hệ thống", "toàn bộ", "system", "everything"),
}  # fmt: skip
# other words for an environment, read when one of the two is the name of a configured one
ENVIRONMENT_WORDS = (("prod", "production"), ("dev", "development"), ("staging", "stg", "stage"))


# what of a question on an instance may be handed to a provider of ask, the strictest first
PROVIDER_DATA = ("none", "question_only", "question_and_logs")
PROVIDER_TASKS = ("understand", "score")
# where a part of ask's reading came from when no provider gave it: read by rule, a rule's guess, given by the
# caller, the default, or named in the question but not placed
ASK_OWN_SOURCES = ("rules", "guess", "caller", "default", "unread")


@dataclass(frozen=True)
class ProviderConfig:
    """A model ``ask`` may ask for what its rules could not read (see graylog_mcp.ask.providers)."""

    name: str
    kind: str  # "jev" (TypeSafe System One), "openai" (a compatible endpoint) or "command" (a program on this machine)
    can: tuple[str, ...] = PROVIDER_TASKS
    base_url: str = ""
    model: str = ""
    api_key_env: str = ""
    api_key: str | None = field(default=None, repr=False)
    command: tuple[str, ...] = ()
    timeout: float = 30.0  # seconds


@dataclass(frozen=True)
class AskConfig:
    """The ``ask`` tool: a plain-language question read by rule, and by the providers listed here for the rest.

    ``api_key`` to ``base_url`` are the settings of the TypeSafe Jev provider, kept where they always were."""

    api_key: str | None = field(default=None, repr=False)
    api_key_env: str = "TYPESAFE_API_KEY"
    model: str = "jev-latest"
    base_url: str = "https://api.typesafe.ai"
    providers: tuple[ProviderConfig, ...] = ()  # in the order they are asked; none: the rules alone
    min_confidence: float = 0.6  # below this, ask returns a clarifying question instead of guessing
    relevance: float = 0.5  # an error group scoring lower than this is not what the user described
    max_candidates: int = 30  # error groups scored in one request to a provider
    send_chars: int = 250  # characters of each group's sample sent to a provider
    language: str = "en"  # "en" or "vi": the language of the summary text
    code_patterns: tuple[str, ...] = ()  # regexes finding order or transaction codes in a question
    time: TimeSettings = TimeSettings()
    # words of a question that say what it asks for, by intent (see graylog_mcp.ask.intent)
    intent_words: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: dict(INTENT_WORDS))


@dataclass(frozen=True)
class Focus:
    """What tools search by default (see graylog_mcp.focus)."""

    services: tuple[str, ...] = ()  # values of the service field
    auto: bool = False  # guess the service from repo_names
    field: str | None = None  # service field; default: the first service field present
    streams: tuple[str, ...] = ()  # stream titles or ids
    repo_names: tuple[str, ...] = ()

    @property
    def active(self) -> bool:
        return bool(self.services or self.streams or (self.auto and self.repo_names))


@dataclass(frozen=True)
class GroupInfo:
    name: str
    description: str = ""
    default_environment: str | None = None
    repos: tuple[str, ...] = ()  # repositories whose logs live in this group (git URLs or names)


@dataclass(frozen=True)
class Config:
    instances: dict[str, InstanceConfig]
    default_instance: str
    limits: Limits = Limits()
    redaction: RedactionConfig = RedactionConfig()
    stacktrace: StacktraceConfig = StacktraceConfig()
    presets: dict[str, Preset] = field(default_factory=dict)
    prompts: dict[str, TeamPrompt] = field(default_factory=dict)
    http: HttpConfig = HttpConfig()
    source: str = "env"
    groups: dict[str, GroupInfo] = field(default_factory=dict)
    default_group: str | None = None
    default_environment: str | None = None
    environments: dict[str, str] = field(default_factory=dict)  # declared environments -> description
    current_repo: str | None = None  # the repository the server runs in (normalized remote or folder name)
    repo_group: str | None = None  # the group listing that repository
    scope: tuple[str, ...] | None = None  # groups this server loads; None = every group
    scope_reason: str | None = None  # 'repository' (run inside a group's repository) or 'only_groups'
    out_of_scope: dict[str, str] = field(default_factory=dict)  # instance left out -> its group
    focus: Focus = Focus()
    ask: AskConfig = AskConfig()
    glossary: Glossary = Glossary()
    scan: ScanConfig = field(default_factory=lambda: _parse_scan({}))
    ui_links: bool = True  # results link to the admin page's log explorer while one runs on this machine

    def instance(self, name: str | None) -> InstanceConfig:
        """Resolve 'payment/prod', 'payment prod', 'payment' (its default environment), 'prod' (in the
        default group) or a plain instance name, case-insensitively."""
        if not name:
            return self.instances[self.default_instance]
        if name in self.instances:
            return self.instances[name]
        key = name.strip().lower()
        by_lower = {n.lower(): n for n in self.instances}
        if key in by_lower:
            return self.instances[by_lower[key]]
        parts = [p for p in re.split(r"[/:\s]+", key) if p]
        if len(parts) == 2:
            found = self._pick(parts[0], parts[1])
            if found:
                return found
        if len(parts) == 1:
            groups = {g.lower(): g for g in self.groups}
            if key in groups:  # a group alone: its default environment
                group = groups[key]
                env = self.groups[group].default_environment or self.default_environment
                members = [i for i in self.instances.values() if i.group == group]
                chosen = next((i for i in members if env and (i.environment or "").lower() == env.lower()), None)
                if chosen or len(members) == 1:
                    return chosen or members[0]
                envs = ", ".join(sorted(f"{i.group}/{i.environment}" for i in members))
                raise ConfigError(f"group {group!r} has several environments; name one: {envs}")
            matches = [i for i in self.instances.values() if (i.environment or "").lower() == key]
            if self.default_group:
                in_default = [i for i in matches if i.group == self.default_group]
                if in_default:
                    return in_default[0]
            if len(matches) == 1:
                return matches[0]
            if matches:
                options = ", ".join(sorted(i.name for i in matches))
                raise ConfigError(f"environment {name!r} exists in several groups; name one: {options}")
        self._check_scope(name.strip(), key, parts)
        known = ", ".join(sorted(self.instances))
        close = difflib.get_close_matches(key, list(by_lower), n=3, cutoff=0.5)
        hint = f" Did you mean: {', '.join(by_lower[c] for c in close)}?" if close else ""
        raise ConfigError(f"unknown instance {name!r}; configured instances: {known}.{hint}")

    def _check_scope(self, name: str, key: str, parts: list[str]) -> None:
        """A clear error when the name points to an instance this server leaves out on purpose."""
        hidden_groups = {g.lower(): g for g in self.out_of_scope.values() if g}
        hidden = next((g for n, g in self.out_of_scope.items() if n.lower() == key), None)
        hidden = hidden or next((hidden_groups[p] for p in parts if p in hidden_groups), None)
        if hidden is None:
            return
        scope = ", ".join(self.scope or ())
        why = (
            f"this server runs in repository {self.current_repo}, which belongs to group {self.repo_group}"
            if self.scope_reason == "repository"
            else f"only_groups limits it to {scope}"
        )
        raise ConfigError(
            f"{name!r} is in group {hidden!r}, which this server does not load: {why}. To query other groups, set "
            f'only_groups = ["{self.repo_group or scope}", "{hidden}"] (or "*") in the project config, or '
            "GRAYLOG_MCP_GROUPS for the MCP server."
        )

    def _pick(self, group: str, env: str) -> InstanceConfig | None:
        for inst in self.instances.values():
            if (inst.group or "").lower() == group and (inst.environment or "").lower() == env:
                return inst
        return None


# --------------------------------------------------------------------------- helpers

_TOP_KEYS = {
    "ui_links",
    "default_instance",
    "default_group",
    "only_groups",
    "focus",
    "default_environment",
    "groups",
    "environments",
    "include",
    "timezone",
    "limits",
    "redaction",
    "stacktrace",
    "investigation",
    "instances",
    "presets",
    "scan",
    "http",
    "ask",
    "glossary",
    "prompts",
    "repos",
}
# what [repos."<repository>"] may set for one repository (a central config naming repositories it cannot read)
_REPO_KEYS = {"focus", "default_group", "default_environment", "default_instance", "only_groups", "scan", "presets"}
_INVESTIGATION_KEYS = {
    "trace_fields",
    "service_fields",
    "error_query",
    "group_fields",
    "default_fields",
    "message_lookup_range",
    "version_fields",
    "latency_fields",
    "change_query",
    "endpoint_fields",
    "status_fields",
    "business_error_query",
    "technical_error_query",
    "slow_ms",
    "latency_unit",
}
_INSTANCE_KEYS = {
    "url",
    "description",
    "group",
    "environment",
    "auth",
    "token_env",
    "username",
    "username_env",
    "password_env",
    "verify_tls",
    "ca_bundle",
    "proxy",
    "timeout",
    "max_concurrency",
    "retries",
    "timezone",
    "message_api",
    "aggregation_api",
    "aliases",
    "provider_data",
    "remote_access",
    "workloads",
    "monitors",
} | _INVESTIGATION_KEYS
_SECRET_KEYS = {"token", "password", "auth_token", "secret"}
_REDACTION_KEYS = {"profile", "packs", "vn_cmnd", "sensitive_fields", "exclude_fields", "allow", "patterns"}
_STACKTRACE_KEYS = {"app_packages", "max_frames", "max_app_frames"}
_HTTP_KEYS = {"host", "port", "path", "auth_token_env", "allowed_hosts", "repo_paths", "oauth"}
_OAUTH_KEYS = {"enabled", "public_url", "host", "port", "allowed_redirects", "access_minutes", "refresh_days"}
_PRESET_KEYS = {"description", "tool", "args"}
_SCAN_KEYS = {"disable", "exclude", "rules"}
_GLOSSARY_KEYS = {"terms", "codes", "error_words"}
_ERROR_WORD_KEYS = {"either", "technical", "business"}
_TERM_KEYS = {"aliases", "description", "query", "keywords", "preset", "instances"}
_CODE_KEYS = {"pattern", "fields", "description", "instances"}
_ASK_KEYS = {
    "api_key_env", "model", "base_url", "min_confidence", "relevance", "max_candidates", "send_chars", "language",
    "code_patterns", "time", "intent_words", "providers", "provider_order",
}  # fmt: skip
_PROVIDER_KEYS = {
    "jev": {"kind", "can", "base_url", "model", "api_key_env", "timeout"},
    "openai": {"kind", "can", "base_url", "model", "api_key_env", "timeout"},
    "command": {"kind", "can", "command", "timeout"},
}
_LOOPBACK = ("127.0.0.1", "localhost", "::1")
_TIME_PARTS = ("morning", "noon", "afternoon", "evening", "night")
_TIME_KEYS = {*_TIME_PARTS, "week_start", "date_order"}
_WEEK_STARTS = {"monday": 0, "sunday": 6}
MAX_BASELINE_PERIODS = 10
_SCAN_RULE_KEYS = {f for f in ScanRule.__dataclass_fields__ if f not in ("name", "builtin")}


def _check_keys(where: str, data: dict[str, Any], allowed: set[str]) -> None:
    leaked = _SECRET_KEYS & data.keys()
    if leaked:
        key = sorted(leaked)[0]
        raise ConfigError(
            f"{where}: {key!r} must not be written in the config file; "
            f"put the secret in an environment variable and reference it with '{key}_env'"
        )
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}")


def _str_list(where: str, value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{where}: expected a list of non-empty strings")
    return tuple(value)


def _positive_int(where: str, value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ConfigError(f"{where}: expected a positive integer, got {value!r}")
    return value


ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def check_env_name(name: Any, where: str) -> str:
    """A *_env setting must name a variable. Anything else is most likely the secret itself, typed into the
    wrong field: refuse it without echoing it."""
    if not isinstance(name, str) or not ENV_NAME.match(name):
        raise ConfigError(
            f"{where} must be the NAME of an environment variable (letters, digits and '_', e.g. "
            "GRAYLOG_PROD_TOKEN), not the token or password itself. If you typed the secret here, remove it from "
            "the config file and change it in Graylog, since it may have been saved or shared"
        )
    return name


def _env(name: Any, where: str) -> str:
    from graylog_mcp import secrets  # local import: secrets uses check_env_name

    check_env_name(name, where)
    value = secrets.get(name)
    if not value:
        raise MissingSecret(
            f"{where}: {name} is not set; run 'graylog-mcp login' to save it on this machine, or export it"
        )
    return value


def _bool_env(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return None
    if raw.lower() in {"1", "true", "yes", "on"}:
        return True
    if raw.lower() in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name}: expected true/false, got {raw!r}")


def normalize_url(where: str, raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{where}: url is required")
    url = raw.strip().rstrip("/")
    if url.endswith("/api"):
        url = url[: -len("/api")]
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigError(f"{where}: url must look like https://graylog.example.com, got {raw!r}")
    if parsed.username or parsed.password:
        raise ConfigError(f"{where}: do not embed credentials in the url; use token_env or password_env")
    return url


def _check_timezone(where: str, tz: Any) -> str:
    if not isinstance(tz, str):
        raise ConfigError(f"{where}: timezone must be a string")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(
            f"{where}: unknown timezone {tz!r} (use an IANA name such as 'Asia/Ho_Chi_Minh'; "
            "on Windows install the 'tzdata' package)"
        ) from None
    return tz


def _check_query(where: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: expected a non-empty Lucene query string")
    return value


def _compile(where: str, pattern: Any) -> re.Pattern[str]:
    if not isinstance(pattern, str) or not pattern:
        raise ConfigError(f"{where}: expected a regex string")
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ConfigError(f"{where}: invalid regex {pattern!r}: {exc}") from None


# --------------------------------------------------------------------------- sections


def _investigation(where: str, data: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    if "trace_fields" in data:
        out["trace_fields"] = _str_list(f"{where}.trace_fields", data["trace_fields"])
    if "service_fields" in data:
        out["service_fields"] = _str_list(f"{where}.service_fields", data["service_fields"])
    if "default_fields" in data:
        out["default_fields"] = _str_list(f"{where}.default_fields", data["default_fields"])
    if "error_query" in data:
        out["error_query"] = _check_query(f"{where}.error_query", data["error_query"])
    if "change_query" in data:
        out["change_query"] = _check_query(f"{where}.change_query", data["change_query"])
    for key in ("version_fields", "latency_fields", "endpoint_fields", "status_fields"):
        if key in data:
            out[key] = _str_list(f"{where}.{key}", data[key])
    for key in ("business_error_query", "technical_error_query"):
        if key in data:  # "" goes back to the default made from the status field
            value = data[key]
            out[key] = value if value == "" else _check_query(f"{where}.{key}", value)
    if "slow_ms" in data:
        slow = data["slow_ms"]
        if (
            not isinstance(slow, list)
            or not 1 <= len(slow) <= 5
            or not all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in slow)
        ):
            raise ConfigError(f"{where}.slow_ms: expected 1 to 5 positive whole numbers of milliseconds")
        out["slow_ms"] = tuple(sorted(set(slow)))
    if "latency_unit" in data:
        if data["latency_unit"] not in LATENCY_UNITS:
            raise ConfigError(f"{where}.latency_unit: expected one of {', '.join(LATENCY_UNITS)}")
        out["latency_unit"] = data["latency_unit"]
    if "message_lookup_range" in data:
        from graylog_mcp.timerange import parse_duration  # local import: avoid a cycle

        try:
            parse_duration(data["message_lookup_range"])
        except ValueError as exc:
            raise ConfigError(f"{where}.message_lookup_range: {exc}") from None
        out["message_lookup_range"] = data["message_lookup_range"]
    if "group_fields" in data:
        gf = data["group_fields"]
        if not isinstance(gf, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in gf.items()):
            raise ConfigError(f'{where}.group_fields: expected a table of name = "field"')
        merged = dict(out.get("group_fields", DEFAULT_GROUP_FIELDS))
        merged.update(gf)
        out["group_fields"] = merged
    return out


def _parse_instance(name: str, data: dict[str, Any], defaults: dict[str, Any]) -> InstanceConfig:
    where = f"instances.{name}"
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: expected a table")
    _check_keys(where, data, _INSTANCE_KEYS)
    url = normalize_url(where, data.get("url"))

    auth = data.get("auth")
    if auth is None:
        auth = "basic" if ("password_env" in data or "username" in data or "username_env" in data) else "token"
    if auth not in ("token", "basic"):  # a tuple: a list given here is refused, not a TypeError
        raise ConfigError(f"{where}.auth: expected 'token' or 'basic'")
    token = username = password = None
    unavailable = None
    for key in ("token_env", "password_env", "username_env"):
        if key in data:
            check_env_name(data[key], f"{where}.{key}")
    secret_env = data.get("token_env", "GRAYLOG_TOKEN") if auth == "token" else data.get("password_env")
    # A missing secret only disables this instance: a developer without a prod token can still
    # use dev and staging. Structural mistakes stay fatal.
    try:
        if auth == "token":
            token = _env(data.get("token_env", "GRAYLOG_TOKEN"), f"{where}.token_env")
        else:
            if "username_env" in data:
                username = _env(data["username_env"], f"{where}.username_env")
            else:
                username = data.get("username")
            if "password_env" not in data:
                raise ConfigError(f"{where}: basic auth needs 'password_env'")
            password = _env(data["password_env"], f"{where}.password_env")
    except MissingSecret as exc:
        unavailable = str(exc)
    if auth == "basic" and unavailable is None and (not isinstance(username, str) or not username):
        raise ConfigError(f"{where}: basic auth needs 'username' or 'username_env'")

    verify = data.get("verify_tls", True)
    if not isinstance(verify, bool):
        raise ConfigError(f"{where}.verify_tls: expected true/false")
    ca_bundle = data.get("ca_bundle")
    if ca_bundle is not None:
        if not isinstance(ca_bundle, str) or not Path(ca_bundle).expanduser().is_file():
            raise ConfigError(f"{where}.ca_bundle: file not found: {ca_bundle!r}")
        ca_bundle = str(Path(ca_bundle).expanduser())
    proxy = data.get("proxy")
    if proxy is not None and (not isinstance(proxy, str) or urlparse(proxy).scheme not in {"http", "https", "socks5"}):
        raise ConfigError(f"{where}.proxy: expected a proxy url such as http://proxy:3128")
    timeout = data.get("timeout", 30)
    if not isinstance(timeout, int | float) or isinstance(timeout, bool) or timeout <= 0:
        raise ConfigError(f"{where}.timeout: expected a positive number of seconds")
    max_concurrency = _positive_int(f"{where}.max_concurrency", data.get("max_concurrency", 16))
    retries = data.get("retries", 2)
    if not isinstance(retries, int) or isinstance(retries, bool) or not 0 <= retries <= 10:
        raise ConfigError(f"{where}.retries: expected a whole number from 0 to 10")

    inv = _investigation(where, data, defaults)
    tz = _check_timezone(f"{where}.timezone", data.get("timezone", defaults["timezone"]))

    apis = {}
    for key, choices in API_CHOICES.items():
        value = data.get(key, "auto")
        if value not in choices:
            raise ConfigError(f"{where}.{key}: expected one of {', '.join(sorted(choices))}")
        apis[key] = value

    description = data.get("description", "")
    if not isinstance(description, str):
        raise ConfigError(f"{where}.description: expected a string")
    labels = {}
    for key in ("group", "environment"):
        value = data.get(key)
        if value is not None and (not isinstance(value, str) or not re.fullmatch(_LABEL, value)):
            raise ConfigError(f"{where}.{key}: use letters, digits, '_', '-' or '.'")
        labels[key] = value
    if not isinstance(data.get("aliases", []), list):
        raise ConfigError(f"{where}.aliases: expected a list of words")
    aliases = _str_list(f"{where}.aliases", data.get("aliases", []))
    provider_data = data.get("provider_data", InstanceConfig.provider_data)
    if provider_data not in PROVIDER_DATA:
        raise ConfigError(f"{where}.provider_data: expected one of {', '.join(PROVIDER_DATA)}")
    remote_access = data.get("remote_access", False)
    if not isinstance(remote_access, bool):
        raise ConfigError(f"{where}.remote_access: expected true or false")
    return InstanceConfig(
        name=name,
        url=url,
        description=description,
        unavailable=unavailable,
        secret_env=secret_env if isinstance(secret_env, str) else None,
        group=labels["group"],
        environment=labels["environment"],
        auth=auth,
        token=token,
        username=username,
        username_env=data["username_env"] if auth == "basic" and "username_env" in data else None,
        password=password,
        verify_tls=verify,
        ca_bundle=ca_bundle,
        proxy=proxy,
        timeout=float(timeout),
        max_concurrency=max_concurrency,
        retries=retries,
        timezone=tz,
        trace_fields=inv["trace_fields"],
        service_fields=inv["service_fields"],
        error_query=inv["error_query"],
        group_fields=inv["group_fields"],
        default_fields=inv["default_fields"],
        message_lookup_range=inv["message_lookup_range"],
        version_fields=inv["version_fields"],
        latency_fields=inv["latency_fields"],
        change_query=inv["change_query"],
        endpoint_fields=inv["endpoint_fields"],
        status_fields=inv["status_fields"],
        business_error_query=inv["business_error_query"],
        technical_error_query=inv["technical_error_query"],
        slow_ms=inv["slow_ms"],
        latency_unit=inv["latency_unit"],
        aliases=aliases,
        provider_data=provider_data,
        remote_access=remote_access,
        workloads=parse_workloads(data.get("workloads", []), f"{where}.workloads"),
        monitors=parse_monitors(data.get("monitors", []), f"{where}.monitors"),
        **apis,
    )


def _parse_limits(data: Any) -> Limits:
    if not isinstance(data, dict):
        raise ConfigError("limits: expected a table")
    allowed = set(Limits.__dataclass_fields__)
    _check_keys("limits", data, allowed)
    values = {k: _positive_int(f"limits.{k}", v) for k, v in data.items()}
    limits = Limits(**values)
    if limits.default_limit > limits.max_limit:
        raise ConfigError("limits: default_limit must not exceed max_limit")
    for name in ("max_output_chars", "search_output_chars", "message_output_chars", "context_output_chars"):
        if getattr(limits, name) < 2000:
            raise ConfigError(f"limits.{name}: must be at least 2000")
    if limits.max_extract_lines > MAX_RESULT_WINDOW:
        raise ConfigError(f"limits.max_extract_lines: must be at most {MAX_RESULT_WINDOW}, all Graylog can page to")
    return limits


def _parse_redaction(data: Any) -> RedactionConfig:
    from graylog_mcp.redact import PACKS, PROFILES  # local import: avoid a cycle

    if not isinstance(data, dict):
        raise ConfigError("redaction: expected a table")
    _check_keys("redaction", data, _REDACTION_KEYS)
    profile_name = data.get("profile", "basic")
    if not isinstance(profile_name, str) or profile_name not in PROFILES:
        raise ConfigError(f"redaction.profile: unknown profile {profile_name!r}; available: {', '.join(PROFILES)}")
    profile = PROFILES[profile_name]
    # the profile is the base; what the file lists is added on top
    packs = tuple(dict.fromkeys((*profile.packs, *_str_list("redaction.packs", data.get("packs", [])))))
    for pack in packs:
        if pack not in PACKS:
            raise ConfigError(f"redaction.packs: unknown pack {pack!r}; available: {', '.join(sorted(PACKS))}")
    vn_cmnd = data.get("vn_cmnd", False)
    if not isinstance(vn_cmnd, bool):
        raise ConfigError("redaction.vn_cmnd: expected true/false")
    if vn_cmnd and "vn" not in packs:
        raise ConfigError("redaction.vn_cmnd: needs the 'vn' pack in redaction.packs")
    allow_list = _str_list("redaction.allow", data.get("allow", []))
    allow = tuple(_compile(f"redaction.allow[{i}]", p) for i, p in enumerate(allow_list))
    patterns = []
    raw_patterns = data.get("patterns", [])
    if not isinstance(raw_patterns, list):
        raise ConfigError("redaction.patterns: expected an array of tables ([[redaction.patterns]])")
    for i, item in enumerate(raw_patterns):
        where = f"redaction.patterns[{i}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{where}: expected a table")
        _check_keys(where, item, {"name", "pattern", "replacement"})
        name = item.get("name") or f"custom{i}"
        patterns.append(
            CustomPattern(
                name=str(name),
                pattern=_compile(f"{where}.pattern", item.get("pattern")),
                replacement=str(item.get("replacement", f"[{str(name).upper()}]")),
            )
        )
    from_profile = [CustomPattern(n, re.compile(rx), repl) for n, rx, repl in profile.patterns]
    sensitive = (*profile.sensitive_fields, *_str_list("redaction.sensitive_fields", data.get("sensitive_fields", [])))
    return RedactionConfig(
        packs=packs,
        vn_cmnd=vn_cmnd,
        extra_sensitive_fields=tuple(dict.fromkeys(sensitive)),
        exclude_fields=_str_list("redaction.exclude_fields", data.get("exclude_fields", [])),
        allow=allow,
        patterns=(*from_profile, *patterns),
    )


def _parse_stacktrace(data: Any) -> StacktraceConfig:
    if not isinstance(data, dict):
        raise ConfigError("stacktrace: expected a table")
    _check_keys("stacktrace", data, _STACKTRACE_KEYS)
    return StacktraceConfig(
        app_packages=_str_list("stacktrace.app_packages", data.get("app_packages", [])),
        max_frames=_positive_int("stacktrace.max_frames", data.get("max_frames", 8)),
        max_app_frames=_positive_int("stacktrace.max_app_frames", data.get("max_app_frames", 25)),
    )


def _port(value: Any) -> int:
    port = _positive_int("http.port", value)
    if port > 65535:
        raise ConfigError(f"http.port: {port} is not a valid TCP port")
    return port


_PROMPT_KEYS = {"title", "description", "text", "arguments"}


def _parse_prompts(data: Any) -> dict[str, TeamPrompt]:
    """[prompts.<name>]: text with {argument} placeholders; [prompts.<name>.arguments] names each argument with
    its description, or a table of description and default (an argument with a default may be left out)."""
    import string

    from graylog_mcp.prompts import BUILT_IN  # local import: prompts imports the server's SDK

    if not isinstance(data, dict):
        raise ConfigError("prompts: expected a table of [prompts.<name>]")
    out = {}
    for name, item in data.items():
        where = f"prompts.{name}"
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ConfigError(f"{where}: names may only contain letters, digits, '_' and '-'")
        if name in BUILT_IN:
            raise ConfigError(f"{where}: {name!r} is a built-in prompt; choose another name")
        if not isinstance(item, dict):
            raise ConfigError(f"{where}: expected a table")
        _check_keys(where, item, _PROMPT_KEYS)
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ConfigError(f"{where}.text: expected the prompt's text")
        raw_args = item.get("arguments", {})
        if not isinstance(raw_args, dict):
            raise ConfigError(f'{where}.arguments: expected a table of <argument> = "description"')
        arguments = []
        for arg, spec in raw_args.items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", arg):
                raise ConfigError(f"{where}.arguments.{arg}: names may only contain letters, digits and '_'")
            if isinstance(spec, str):
                arguments.append(PromptArgument(arg, spec))
            elif isinstance(spec, dict) and set(spec) <= {"description", "default"}:
                default = spec.get("default")
                default = None if default is None else str(default)
                arguments.append(PromptArgument(arg, str(spec.get("description", "")), default))
            else:
                raise ConfigError(f"{where}.arguments.{arg}: expected a description, or {{ description, default }}")
        declared = {a.name for a in arguments}
        try:
            fields = [(f, spec, conv) for _, f, spec, conv in string.Formatter().parse(text) if f is not None]
        except ValueError as exc:
            raise ConfigError(f"{where}.text: {exc} (write {{{{ and }}}} for a literal brace)") from None
        known = ", ".join(sorted(declared)) or "none"
        for placeholder, spec, conv in fields:
            if placeholder not in declared or spec or conv:
                raise ConfigError(
                    f"{where}.text: {{{placeholder}}} is not one of its arguments ({known}); "
                    "write {{ and }} for a literal brace"
                )
        out[name] = TeamPrompt(
            name, text, str(item.get("title", "")), str(item.get("description", "")), tuple(arguments)
        )
    return out


def _parse_presets(data: Any) -> dict[str, Preset]:
    if not isinstance(data, dict):
        raise ConfigError("presets: expected a table of [presets.<name>]")
    from graylog_mcp.operations import preset_names  # local import: operations imports tools, which imports this

    allowed = preset_names()
    out = {}
    for name, item in data.items():
        where = f"presets.{name}"
        if not isinstance(item, dict):
            raise ConfigError(f"{where}: expected a table")
        _check_keys(where, item, _PRESET_KEYS)
        tool = item.get("tool", "search_logs")
        if tool not in allowed:
            raise ConfigError(f"{where}.tool: expected one of {', '.join(sorted(allowed))}")
        args = item.get("args", {})
        if not isinstance(args, dict):
            raise ConfigError(f"{where}.args: expected a table")
        out[name] = Preset(name=name, description=str(item.get("description", "")), tool=tool, args=dict(args))
    return out


def parse_scan_rule(name: str, data: Any, base: dict[str, Any] | None = None, builtin: bool = False) -> ScanRule:
    """Validate one scan rule; ``base`` holds the built-in rule a table of the same name overrides."""
    where = f"scan.rules.{name}"
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: expected a table")
    _check_keys(where, data, _SCAN_RULE_KEYS)
    if not re.fullmatch(_LABEL, name):
        raise ConfigError(f"{where}: rule names may only contain letters, digits, '_', '-', '.'")
    merged = {**(base or {}), **data}
    out: dict[str, Any] = {"name": name, "builtin": builtin}
    for key in ("description", "group_by"):
        if key in merged:
            if not isinstance(merged[key], str):
                raise ConfigError(f"{where}.{key}: expected a string")
            out[key] = merged[key]
    for key in ("query", "exclude", "traffic_query"):
        if key in merged:
            out[key] = _check_query(f"{where}.{key}", merged[key])
    for key in ("errors_only", "new_groups", "per_traffic"):
        if key in merged:
            if not isinstance(merged[key], bool):
                raise ConfigError(f"{where}.{key}: expected true or false")
            out[key] = merged[key]
    severity = merged.get("severity", "medium")
    if severity not in SEVERITIES:
        raise ConfigError(f"{where}.severity: expected one of {', '.join(SEVERITIES)}")
    out["severity"] = severity
    if "threshold" in merged:
        t = merged["threshold"]
        if not isinstance(t, int) or isinstance(t, bool) or t < 0:
            raise ConfigError(f"{where}.threshold: expected an integer >= 0 (fires when the count is above it)")
        out["threshold"] = t
    if "growth" in merged:
        g = merged["growth"]
        if not isinstance(g, int | float) or isinstance(g, bool) or g <= 1:
            raise ConfigError(f"{where}.growth: expected a number above 1 (e.g. 2.0 = the rate doubled)")
        out["growth"] = float(g)
    if "min_count" in merged:
        out["min_count"] = _positive_int(f"{where}.min_count", merged["min_count"])
    for key in ("baseline", "baseline_shift"):
        if key in merged:
            from graylog_mcp.timerange import parse_duration  # local import: avoid a cycle

            try:
                parse_duration(merged[key])
            except ValueError as exc:
                raise ConfigError(f"{where}.{key}: {exc}") from None
            out[key] = merged[key]
    if "baseline" in data and "baseline_shift" in data:
        raise ConfigError(f"{where}: set baseline (the period right before) or baseline_shift (seasonal), not both")
    if "baseline_shift" in data:
        out.pop("baseline", None)  # a seasonal override replaces the built-in's contiguous baseline
    elif "baseline" in data:
        out.pop("baseline_shift", None)
    if "baseline_periods" in merged:
        n = _positive_int(f"{where}.baseline_periods", merged["baseline_periods"])
        if n > MAX_BASELINE_PERIODS:
            raise ConfigError(f"{where}.baseline_periods: at most {MAX_BASELINE_PERIODS}")
        out["baseline_periods"] = n
    if "confidence" in merged:
        c = merged["confidence"]
        if not isinstance(c, int | float) or isinstance(c, bool) or not 0.5 <= c < 1:
            raise ConfigError(f"{where}.confidence: expected a number from 0.5 to below 1 (e.g. 0.99)")
        out["confidence"] = float(c)
    for key in ("requires", "instances", "tags"):
        if key in merged:
            out[key] = _str_list(f"{where}.{key}", merged[key])
    if out.get("per_traffic") and "growth" not in out:
        raise ConfigError(f"{where}: per_traffic compares growth; set growth (e.g. growth = 2.0)")
    if out.get("new_groups") and not out.get("group_by"):
        raise ConfigError(f'{where}: new_groups needs group_by (e.g. group_by = "exception")')
    if "threshold" not in out and "growth" not in out and not out.get("new_groups"):
        out["threshold"] = 0  # a plain query: any match is a finding
    if out.get("query", "*").strip() == "*" and not out.get("errors_only") and "growth" not in out:
        raise ConfigError(
            f"{where}: a rule matching every message needs errors_only = true or a growth condition; "
            "otherwise it fires on all traffic"
        )
    return ScanRule(**out)


def _tables(where: str, data: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise ConfigError(f"{where}: expected a table of [{where}.<name>]")
    return data


def _parse_glossary(data: Any, presets: dict[str, Preset], legacy_patterns: tuple[str, ...]) -> Glossary:
    """``legacy_patterns``: ``ask.code_patterns``, the older place for the shapes of codes."""
    if not isinstance(data, dict):
        raise ConfigError("glossary: expected a table")
    _check_keys("glossary", data, _GLOSSARY_KEYS)
    terms = {}
    for name, item in _tables("glossary.terms", data.get("terms", {})).items():
        where = f"glossary.terms.{name}"
        _check_keys(where, item, _TERM_KEYS)
        aliases = _str_list(f"{where}.aliases", item.get("aliases", []))
        if not aliases:
            raise ConfigError(f"{where}.aliases: expected at least one alias")
        for alias in aliases:
            if not any(c.isalnum() for c in alias):
                raise ConfigError(f"{where}.aliases: {alias!r} has no letter or digit")
        query = _check_query(f"{where}.query", item["query"]) if "query" in item else ""
        keywords = _str_list(f"{where}.keywords", item.get("keywords", []))
        preset = item.get("preset")
        if preset is not None and preset not in presets:
            known = ", ".join(sorted(presets)) or "none configured"
            raise ConfigError(f"{where}.preset: unknown preset {preset!r}; available: {known}")
        if not (query or keywords or preset):
            raise ConfigError(f"{where}: set query, keywords or preset (a term with none of them does nothing)")
        terms[name] = GlossaryTerm(
            name=name,
            aliases=aliases,
            description=str(item.get("description", "")),
            query=query,
            keywords=keywords,
            preset=preset,
            instances=_str_list(f"{where}.instances", item.get("instances", [])),
        )
    codes = {}
    for name, item in _tables("glossary.codes", data.get("codes", {})).items():
        where = f"glossary.codes.{name}"
        _check_keys(where, item, _CODE_KEYS)
        pattern = item.get("pattern")
        if not isinstance(pattern, str):
            raise ConfigError(f"{where}.pattern: expected a regular expression")
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            raise ConfigError(f"{where}.pattern: {pattern!r} is not a regular expression ({exc})") from None
        if compiled.search(""):
            raise ConfigError(f"{where}.pattern: {pattern!r} matches empty text")
        codes[name] = CodeKind(
            name=name,
            pattern=pattern,
            fields=_str_list(f"{where}.fields", item.get("fields", [])),
            description=str(item.get("description", "")),
            instances=_str_list(f"{where}.instances", item.get("instances", [])),
        )
    for n, pattern in enumerate(legacy_patterns, 1):
        codes.setdefault(f"ask_code_{n}", CodeKind(name=f"ask_code_{n}", pattern=pattern))
    said = data.get("error_words", {})
    if not isinstance(said, dict):
        raise ConfigError("glossary.error_words: expected a table")
    _check_keys("glossary.error_words", said, _ERROR_WORD_KEYS)
    for key, value in said.items():
        if not isinstance(value, list):
            raise ConfigError(f"glossary.error_words.{key}: expected a list of words")
    error_words = ErrorWords(**{key: _str_list(f"glossary.error_words.{key}", value) for key, value in said.items()})
    return Glossary(terms=terms, codes=codes, error_words=error_words)


def _check_aliases(glossary: Glossary, instances: dict[str, InstanceConfig]) -> None:
    """One alias means one term wherever both apply: the same words must not read as two things."""
    for inst in instances.values():
        owner: dict[str, str] = {}
        for term in glossary.terms_for(inst):
            for alias in term.aliases:
                other = owner.setdefault(alias_key(alias), term.name)
                if other != term.name:
                    raise ConfigError(
                        f"glossary: alias {alias!r} belongs to both terms {other!r} and {term.name!r} on instance "
                        f"{inst.name!r}; give each alias to one term, or limit the terms with instances"
                    )


def _parse_scan(data: Any) -> ScanConfig:
    if not isinstance(data, dict):
        raise ConfigError("scan: expected a table")
    _check_keys("scan", data, _SCAN_KEYS)
    disabled = _str_list("scan.disable", data.get("disable", []))
    unknown = sorted(set(disabled) - set(BUILTIN_SCAN_RULES) - set(data.get("rules") or {}))
    if unknown:
        raise ConfigError(
            f"scan.disable: unknown rule(s) {', '.join(unknown)}; built-in rules: {', '.join(BUILTIN_SCAN_RULES)}"
        )
    exclude = _check_query("scan.exclude", data["exclude"]) if "exclude" in data else None
    raw = data.get("rules") or {}
    if not isinstance(raw, dict):
        raise ConfigError("scan.rules: expected a table of [scan.rules.<name>]")
    rules: dict[str, ScanRule] = {}
    for name, base in BUILTIN_SCAN_RULES.items():
        if name not in raw:
            rules[name] = parse_scan_rule(name, {}, base, builtin=True)
    for name, item in raw.items():
        builtin = BUILTIN_SCAN_RULES.get(name)
        rules[name] = parse_scan_rule(name, item, builtin, builtin=builtin is not None)
    for name in disabled:
        rules.pop(name, None)
    return ScanConfig(rules=rules, exclude=exclude, disabled=disabled)


ASK_MODEL_VAR = "GRAYLOG_MCP_ASK_MODEL"
ASK_BASE_URL_VAR = "GRAYLOG_MCP_ASK_BASE_URL"


def _unit_float(where: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise ConfigError(f"{where}: expected a number from 0 to 1, got {value!r}")
    return float(value)


def _repo_files(source: Path, root: Path | None) -> list[dict[str, Any]]:
    """What a repository's own files hold: the config file when it is one, and what it includes from inside
    the repository. A user or central file it includes from outside is not the repository's, and neither is a
    file outside that includes one."""
    source = source.resolve()
    root = root.resolve() if root is not None else None
    # outside any git repository (an unpacked archive) a project config still speaks for the folder it lies in
    folder = source.parent if source.name in PROJECT_CONFIG_NAMES else None

    def owned(path: Path) -> bool:
        inside = [base for base in (root, folder) if base is not None]
        return path.name in PROJECT_CONFIG_NAMES or any(path.is_relative_to(base) for base in inside)

    tables: list[dict[str, Any]] = []
    pending, seen = [source], {source}
    while pending:
        path = pending.pop()
        try:
            with path.open("rb") as fh:
                data = tomllib.load(fh)
        except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
            continue  # read_config_file has already said what is wrong with it
        if owned(path):
            tables.append(data)
        includes = data.get("include", [])
        for item in [includes] if isinstance(includes, str) else includes if isinstance(includes, list) else []:
            try:
                inner = (path.parent / Path(item).expanduser()).resolve()
            except (RuntimeError, ValueError, TypeError):
                continue
            if inner not in seen and inner.is_file():
                seen.add(inner)
                pending.append(inner)
    return tables


def _has_key(data: Any, key: str) -> bool:
    if isinstance(data, dict):
        return key in data or any(_has_key(v, key) for v in data.values())
    return False


def _refuse_remote_in_repo(files: Sequence[dict[str, Any]]) -> None:
    """A repository's own file must not open an environment to the internet: cloning one is not consenting."""
    for data in files:
        http = data.get("http")
        if isinstance(http, dict) and "oauth" in http:
            raise ConfigError(
                "http.oauth: not allowed in a repository's own config file (it opens a channel from the "
                "internet); set it in your user config"
            )
        if _has_key({k: v for k, v in data.items() if k in ("instances", "groups")}, "remote_access"):
            raise ConfigError(
                "remote_access: not allowed in a repository's own config file (it offers an environment to "
                "clients on the internet); set it in your user config"
            )


def check_repository_files(files: Sequence[dict[str, Any]]) -> None:
    """What a repository's own files may not set: where the API key and the questions are sent, which
    environment variable is sent as the key, which program runs, and the channel from the internet. Turning
    every provider off is theirs to ask for: it only keeps things on the machine."""
    _refuse_remote_in_repo(files)
    for data in files:
        table = data.get("ask")
        if not isinstance(table, dict):
            continue
        for name in ("base_url", "api_key_env", "providers", "provider_order"):
            if name in table and not (name == "provider_order" and table[name] == []):
                raise ConfigError(
                    f"ask.{name}: not allowed in a repository's own config file (it would decide where the API "
                    "key and the questions go, or which program runs); set it in your user config or a central "
                    "config instead"
                )


def _parse_ask(data: Any) -> AskConfig:
    if not isinstance(data, dict):
        raise ConfigError("ask: expected a table")
    _check_keys("ask", data, _ASK_KEYS)
    from graylog_mcp import secrets  # local import: secrets uses check_env_name

    env = check_env_name(data.get("api_key_env", "TYPESAFE_API_KEY"), "ask.api_key_env")
    # the user's own choice (graylog-mcp login --ask, or the environment) when the config says nothing
    base_url = data["base_url"] if "base_url" in data else secrets.get(ASK_BASE_URL_VAR) or AskConfig.base_url
    if not isinstance(base_url, str) or not base_url.startswith("https://"):
        raise ConfigError("ask.base_url: must start with https://")
    language = data.get("language", "en")
    if language not in ("en", "vi"):
        raise ConfigError("ask.language: expected 'en' or 'vi'")
    patterns = _str_list("ask.code_patterns", data.get("code_patterns", []))
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ConfigError(f"ask.code_patterns: {pattern!r} is not a regular expression ({exc})") from None
    model = data["model"] if "model" in data else secrets.get(ASK_MODEL_VAR) or AskConfig.model
    if not isinstance(model, str) or not model:
        raise ConfigError("ask.model: expected a model name")
    jev = ProviderConfig("jev", "jev", base_url=base_url.rstrip("/"), model=model, api_key_env=env)
    return AskConfig(
        api_key=secrets.get(env),
        api_key_env=env,
        model=model,
        base_url=base_url.rstrip("/"),
        providers=_parse_providers(data, jev),
        min_confidence=_unit_float("ask.min_confidence", data.get("min_confidence", AskConfig.min_confidence)),
        relevance=_unit_float("ask.relevance", data.get("relevance", AskConfig.relevance)),
        max_candidates=_positive_int("ask.max_candidates", data.get("max_candidates", AskConfig.max_candidates)),
        send_chars=_positive_int("ask.send_chars", data.get("send_chars", AskConfig.send_chars)),
        language=language,
        code_patterns=patterns,
        time=_parse_time(data.get("time", {})),
        intent_words=_parse_intent_words(data.get("intent_words", {})),
    )


def _parse_providers(ask: dict[str, Any], jev: ProviderConfig) -> tuple[ProviderConfig, ...]:
    """The providers in the order they are asked. ``jev``: the TypeSafe settings of ``[ask]`` itself, which a
    provider of kind "jev" starts from and which alone, with a key, are the provider when none is listed."""
    from graylog_mcp import secrets

    declared = ask.get("providers", {})
    if not isinstance(declared, dict):
        raise ConfigError("ask.providers: expected a table of [ask.providers.<name>]")
    if "provider_order" not in ask:
        if declared:
            raise ConfigError(
                f"ask.providers declares {', '.join(declared)} but ask.provider_order is missing: list the "
                "providers to use in the order to ask them, or [] for none"
            )
        key = secrets.get(jev.api_key_env)
        return (replace(jev, api_key=key),) if key else ()
    order = ask["provider_order"]
    if not isinstance(order, list) or not all(isinstance(name, str) for name in order):
        raise ConfigError("ask.provider_order: expected a list of provider names, e.g. ['jev']")
    providers = []
    for name in order:
        if order.count(name) > 1:
            raise ConfigError(f"ask.provider_order: {name!r} is listed twice")
        if name not in declared:
            known = ", ".join(declared) or "none"
            raise ConfigError(f"ask.provider_order: {name!r} is not declared in [ask.providers] (declared: {known})")
        providers.append(_parse_provider(name, declared[name], jev))
    return tuple(providers)


def _parse_provider(name: str, data: Any, jev: ProviderConfig) -> ProviderConfig:
    from graylog_mcp import secrets

    where = f"ask.providers.{name}"
    if not re.fullmatch(_LABEL, name):
        raise ConfigError(f"{where}: a provider's name may only contain letters, digits, '_', '-', '.'")
    if name in ASK_OWN_SOURCES:
        # an answer says where each part of its reading came from: a provider so named would pass for the rules
        raise ConfigError(f"{where}: the name {name!r} is reserved; choose another, e.g. 'gateway'")
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: expected a table")
    kind = data.get("kind")
    if kind not in _PROVIDER_KEYS:
        raise ConfigError(f"{where}.kind: expected one of {', '.join(_PROVIDER_KEYS)}")
    _check_keys(where, data, _PROVIDER_KEYS[kind])
    can = data.get("can", list(PROVIDER_TASKS))
    if not isinstance(can, list) or not can or not set(can) <= set(PROVIDER_TASKS):
        raise ConfigError(f"{where}.can: expected a list of {' and/or '.join(PROVIDER_TASKS)}")
    timeout = data.get("timeout", 60 if kind == "command" else 30)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 300:
        raise ConfigError(f"{where}.timeout: expected seconds from 1 to 300")
    common: dict[str, Any] = {"name": name, "kind": kind, "can": tuple(t for t in PROVIDER_TASKS if t in can)}
    common["timeout"] = float(timeout)
    if kind == "command":
        command = data.get("command")
        if not isinstance(command, list) or not command or not all(isinstance(a, str) and a for a in command):
            raise ConfigError(
                f"{where}.command: expected the program and its arguments as a list, e.g. ['acme-llm', '--json']"
            )
        return ProviderConfig(command=tuple(command), **common)
    defaults = jev if kind == "jev" else ProviderConfig(name, kind)
    base_url, model = data.get("base_url", defaults.base_url), data.get("model", defaults.model)
    if not isinstance(base_url, str) or not base_url:
        raise ConfigError(f"{where}.base_url: expected the URL of the endpoint, e.g. https://llm.example.com/v1")
    url = urlparse(base_url)
    local = kind == "openai" and url.scheme == "http" and url.hostname in _LOOPBACK
    if url.scheme != "https" and not local:
        allowed = "https://, or http:// on this machine (127.0.0.1, localhost)" if kind == "openai" else "https://"
        raise ConfigError(f"{where}.base_url: must start with {allowed}")
    if not isinstance(model, str) or not model:
        raise ConfigError(f"{where}.model: expected a model name")
    env = data.get("api_key_env", defaults.api_key_env)
    if env:
        env = check_env_name(env, f"{where}.api_key_env")
    return ProviderConfig(
        base_url=base_url.rstrip("/"), model=model, api_key_env=env, api_key=secrets.get(env) if env else None, **common
    )


def _parse_intent_words(data: Any) -> dict[str, tuple[str, ...]]:
    """The built-in words, each list replaced by the one the config gives for it."""
    if not isinstance(data, dict):
        raise ConfigError("ask.intent_words: expected a table")
    _check_keys("ask.intent_words", data, set(INTENT_WORDS))
    words = dict(INTENT_WORDS)
    for key, value in data.items():
        if not isinstance(value, list):
            raise ConfigError(f"ask.intent_words.{key}: expected a list of words")
        words[key] = _str_list(f"ask.intent_words.{key}", value)
    return words


def _parse_time(data: Any) -> TimeSettings:
    if not isinstance(data, dict):
        raise ConfigError("ask.time: expected a table")
    _check_keys("ask.time", data, _TIME_KEYS)
    values: dict[str, Any] = {}
    for part in _TIME_PARTS:
        if part not in data:
            continue
        hours = data[part]
        whole = isinstance(hours, list) and len(hours) == 2 and all(type(h) is int and 0 <= h <= 24 for h in hours)
        # only the night runs past midnight
        if not whole or hours[0] == hours[1] or (part != "night" and hours[0] > hours[1]):
            raise ConfigError(f"ask.time.{part}: expected [first hour, last hour] from 0 to 24, e.g. [6, 12]")
        values[part] = (hours[0], hours[1])
    if "week_start" in data:
        if data["week_start"] not in _WEEK_STARTS:
            raise ConfigError("ask.time.week_start: expected 'monday' or 'sunday'")
        values["week_start"] = _WEEK_STARTS[data["week_start"]]
    if "date_order" in data:
        if data["date_order"] not in ("DMY", "MDY"):
            raise ConfigError("ask.time.date_order: expected 'DMY' or 'MDY'")
        values["day_first"] = data["date_order"] == "DMY"
    return TimeSettings(**values)


def _parse_http(data: Any) -> HttpConfig:
    if not isinstance(data, dict):
        raise ConfigError("http: expected a table")
    _check_keys("http", data, _HTTP_KEYS)
    token = None
    if "auth_token_env" in data:
        token = _env(data["auth_token_env"], "http.auth_token_env")
    path = data.get("path", "/mcp")
    if not isinstance(path, str) or not path.startswith("/"):
        raise ConfigError("http.path: must start with '/'")
    repo_paths = data.get("repo_paths")
    if repo_paths is not None and not isinstance(repo_paths, bool):
        raise ConfigError("http.repo_paths: expected true or false")
    return HttpConfig(
        host=str(data.get("host", "127.0.0.1")),
        port=_port(data.get("port", 8000)),
        path=path,
        auth_token=token,
        allowed_hosts=_str_list("http.allowed_hosts", data.get("allowed_hosts", [])),
        repo_paths=repo_paths,
        oauth=_parse_oauth(data.get("oauth", {})),
    )


def _redirect_ok(url: str) -> bool:
    parts = urlsplit(url)
    local = parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1")
    return (parts.scheme == "https" or local) and bool(parts.hostname) and not parts.fragment


def _parse_oauth(data: Any) -> OAuthConfig:
    where = "http.oauth"
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: expected a table")
    _check_keys(where, data, _OAUTH_KEYS)
    enabled = data.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{where}.enabled: expected true or false")
    public_url = data.get("public_url", "")
    if not isinstance(public_url, str):
        raise ConfigError(f"{where}.public_url: expected a string")
    public_url = public_url.strip().rstrip("/")
    parts = urlsplit(public_url)
    if public_url and (parts.scheme != "https" or not parts.hostname or parts.path or parts.query or parts.fragment):
        raise ConfigError(
            f"{where}.public_url: expected the tunnel's https address alone, e.g. https://logs.example.com"
        )
    if enabled and not public_url:
        raise ConfigError(f"{where}.public_url: required when enabled: the https address your tunnel forwards")
    redirects = _str_list(f"{where}.allowed_redirects", data.get("allowed_redirects", [CHATGPT_REDIRECT]))
    for url in redirects:
        if not _redirect_ok(url):
            raise ConfigError(f"{where}.allowed_redirects: {url!r} is not an https address")
    access = _positive_int(f"{where}.access_minutes", data.get("access_minutes", OAuthConfig.access_minutes))
    refresh = _positive_int(f"{where}.refresh_days", data.get("refresh_days", OAuthConfig.refresh_days))
    if access > 1440 or refresh > 90:
        raise ConfigError(f"{where}: access_minutes is at most 1440 (a day), refresh_days at most 90")
    host = data.get("host", OAuthConfig.host)
    if not isinstance(host, str) or not host:
        raise ConfigError(f"{where}.host: expected an address")
    return OAuthConfig(
        enabled=enabled,
        public_url=public_url,
        host=host,
        port=_port(data.get("port", OAuthConfig.port)),
        allowed_redirects=redirects,
        access_minutes=access,
        refresh_days=refresh,
    )


_LABEL = r"[A-Za-z0-9_.-]+"
# keys a group may set for all of its environments; remote_access is decided per environment (dev is not prod)
_GROUP_SHARED_KEYS = (_INSTANCE_KEYS - {"url", "description", "group", "environment", "token_env", "username_env",
                      "password_env", "username", "remote_access"})  # fmt: skip
_GROUP_KEYS = _GROUP_SHARED_KEYS | {"description", "default_environment", "environments", "repos"}
_ENVIRONMENT_KEYS = _GROUP_SHARED_KEYS | {"description"}


def _parse_environments(raw: Any) -> dict[str, dict[str, Any]]:
    """[environments.<env>]: user-defined environments and the settings every group inherits for them."""
    if not isinstance(raw, dict):
        raise ConfigError("environments: expected a table of [environments.<name>]")
    for env, data in raw.items():
        where = f"environments.{env}"
        if not re.fullmatch(_LABEL, env):
            raise ConfigError(f"{where}: names may only contain letters, digits, '_', '-', '.'")
        if not isinstance(data, dict):
            raise ConfigError(f"{where}: expected a table")
        _check_keys(where, data, _ENVIRONMENT_KEYS)
    return raw


def _with_env_defaults(inst: dict[str, Any], env_defaults: dict[str, dict[str, Any]], env: str | None) -> dict:
    shared = {k: v for k, v in (env_defaults.get(env or "") or {}).items() if k != "description"}
    merged = {**shared, **inst}
    if isinstance(shared.get("group_fields"), dict) and isinstance(inst.get("group_fields"), dict):
        merged["group_fields"] = {**shared["group_fields"], **inst["group_fields"]}
    _add_aliases(merged, shared, inst)
    return merged


def _add_aliases(merged: dict[str, Any], *levels: dict[str, Any]) -> None:
    """Words for an environment, for a group and for one instance are all words for that instance: unlike the
    other settings, a narrower level adds to them instead of replacing them."""
    said = [level["aliases"] for level in levels if isinstance(level.get("aliases"), list)]
    if len(said) > 1:
        merged["aliases"] = list(dict.fromkeys(word for words in said for word in words))


def _expand_groups(
    raw: Any, env_defaults: dict[str, dict[str, Any]] | None = None
) -> tuple[dict[str, GroupInfo], dict[str, dict[str, Any]]]:
    """[groups.<g>] with [groups.<g>.environments.<e>] -> instances named '<g>/<e>'.

    Settings are layered: [environments.<e>] < [groups.<g>] < [groups.<g>.environments.<e>].
    """
    env_defaults = env_defaults or {}
    if not isinstance(raw, dict):
        raise ConfigError("groups: expected a table of [groups.<name>]")
    groups: dict[str, GroupInfo] = {}
    instances: dict[str, dict[str, Any]] = {}
    for group, gdata in raw.items():
        where = f"groups.{group}"
        if not re.fullmatch(_LABEL, group):
            raise ConfigError(f"{where}: names may only contain letters, digits, '_', '-', '.'")
        if not isinstance(gdata, dict):
            raise ConfigError(f"{where}: expected a table")
        _check_keys(where, gdata, _GROUP_KEYS)
        envs = gdata.get("environments") or {}
        if not isinstance(envs, dict) or not envs:
            raise ConfigError(f"{where}: add at least one [{where}.environments.<env>] with a url")
        desc = str(gdata.get("description", ""))
        default_env = gdata.get("default_environment")
        if default_env is not None and default_env not in envs:
            raise ConfigError(f"{where}.default_environment: {default_env!r} is not one of {', '.join(envs)}")
        repos = _str_list(f"{where}.repos", gdata.get("repos", [])) if "repos" in gdata else ()
        groups[group] = GroupInfo(group, desc, default_env, repos)
        shared = {k: v for k, v in gdata.items() if k in _GROUP_SHARED_KEYS}
        for env, edata in envs.items():
            if not re.fullmatch(_LABEL, env):
                raise ConfigError(f"{where}.environments.{env}: names may only contain letters, digits, '_', '-', '.'")
            if not isinstance(edata, dict):
                raise ConfigError(f"{where}.environments.{env}: expected a table")
            merged = {**shared, **edata}
            if isinstance(shared.get("group_fields"), dict) and isinstance(edata.get("group_fields"), dict):
                merged["group_fields"] = {**shared["group_fields"], **edata["group_fields"]}
            _add_aliases(merged, shared, edata)
            merged = _with_env_defaults(merged, env_defaults, env)
            env_label = str((env_defaults.get(env) or {}).get("description") or env)
            merged.setdefault("description", f"{desc} ({env_label})" if desc else f"{group} {env_label}")
            merged["group"], merged["environment"] = group, env
            instances[f"{group}/{env}"] = merged
    return groups, instances


def normalize_repo(value: str) -> str:
    """'git@github.com:Acme/payment-api.git', 'https://github.com/acme/payment-api' -> 'github.com/acme/payment-api'"""
    text = value.strip().lower()
    text = re.sub(r"^[a-z+]+://", "", text)  # https://, ssh://, git://
    text = re.sub(r"^[^@/]+@", "", text)  # git@, user:token@
    text = re.sub(r"^([^/:]+):(?!\d+/)", r"\1/", text)  # host:org/repo (scp-like), not host:port/
    text = re.sub(r":\d+/", "/", text)  # drop ports
    return text.removesuffix("/").removesuffix(".git").strip("/")


@dataclass(frozen=True)
class RepoInfo:
    cwd: Path | None = None  # None: a repository known by its identity only (on another machine)
    root: Path | None = None  # git work tree root
    remote: str | None = None  # normalized 'origin' URL
    name: str | None = None  # folder name, when neither the folder nor the remote is known

    @property
    def label(self) -> str:
        return self.remote or str(self.root or self.cwd or self.name)

    @property
    def folder_name(self) -> str | None:
        if self.root is not None:
            return self.root.name
        if self.name:
            return self.name
        return self.remote.rsplit("/", 1)[-1] if self.remote else None


_IDENTITY = re.compile(r"\w(?:[\w .@:~/+-]{0,198}[\w.~/-])?")  # letters of any script; never used as a path


def repo_from_identity(value: str) -> RepoInfo:
    """A repository a client names without the server reading its folder: a git remote ('github.com/org/repo',
    'org/repo', any git URL) or a bare repository name."""
    text = value.strip()
    if not _IDENTITY.fullmatch(text):
        raise ConfigError(f"invalid repository {value!r}: expected a git remote such as github.com/org/repo or a name")
    if "/" in text or ":" in text:
        remote = normalize_repo(text)
        return RepoInfo(remote=remote, name=remote.rsplit("/", 1)[-1])
    return RepoInfo(name=text)


def detect_repo(start: Path | None = None) -> RepoInfo:
    """The git repository containing ``start``: its root and normalized 'origin' remote."""
    current = (start or Path.cwd()).resolve()
    for directory in (current, *current.parents):
        git = directory / ".git"
        if not git.exists():
            continue
        git_dir = git
        if git.is_file():  # worktrees and submodules: "gitdir: <path>"
            text = git.read_text(encoding="utf-8", errors="replace").strip()
            if text.startswith("gitdir:"):
                git_dir = (directory / text.split(":", 1)[1].strip()).resolve()
                common = git_dir / "commondir"
                if common.is_file():
                    git_dir = (git_dir / common.read_text().strip()).resolve()
        remote = None
        config_file = git_dir / "config"
        if config_file.is_file():
            urls: dict[str, str] = {}
            section = None
            for line in config_file.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                m = re.match(r'^\[remote "([^"]+)"\]$', line)
                if m:
                    section = m.group(1)
                elif line.startswith("["):
                    section = None
                elif section and re.match(r"^url\s*=", line):
                    urls.setdefault(section, line.split("=", 1)[1].strip())
            raw = urls.get("origin") or next(iter(urls.values()), None)
            remote = normalize_repo(raw) if raw else None
        return RepoInfo(cwd=current, root=directory, remote=remote)
    return RepoInfo(cwd=current)


def is_repo_path(entry: str) -> bool:
    return entry.startswith(("/", "~", "./", "../", ".\\", "..\\", "\\")) or bool(re.match(r"^[A-Za-z]:[\\/]", entry))


def resolve_repo_path(entry: str, base_dir: Path) -> Path:
    path = Path(entry).expanduser()
    return (path if path.is_absolute() else base_dir / path).resolve()


def repo_matches(entry: str, repo: RepoInfo, base_dir: Path) -> bool:
    """Whether a repository entry names this repository: a local path (this folder or a parent of it), a git
    URL, an 'org/repo' suffix of the remote, or the bare repository name."""
    if is_repo_path(entry):
        if repo.cwd is None:
            return False
        target = resolve_repo_path(entry, base_dir)
        return repo.cwd == target or target in repo.cwd.parents
    want = normalize_repo(entry)
    if repo.remote and (repo.remote == want or repo.remote.endswith("/" + want)):
        return True
    return "/" not in want and (repo.folder_name or "").lower() == want


def match_repo(groups: dict[str, GroupInfo], repo: RepoInfo, base_dir: Path) -> str | None:
    """The group whose ``repos`` lists this repository (see ``repo_matches``)."""
    for group in groups.values():
        if any(repo_matches(entry, repo, base_dir) for entry in group.repos):
            return group.name
    return None


def _repo_settings(
    data: dict[str, Any], repo: RepoInfo | None, base_dir: Path, own_file: bool
) -> tuple[dict[str, Any], str | None]:
    """``data`` with the settings of the [repos."<repository>"] entry naming this repository, and that entry's
    name. The most specific entry wins (the longest name). The entry overrides the rest of a shared config, but
    a repository's own file (``own_file``) overrides the entry."""
    raw = data.get("repos")
    if raw is None:
        return data, None
    if not isinstance(raw, dict):
        raise ConfigError('repos: expected tables such as [repos."github.com/org/payment-api"]')
    for key, value in raw.items():
        if not isinstance(value, dict):
            raise ConfigError(f"repos.{key}: expected a table")
        _check_keys(f'repos."{key}"', value, _REPO_KEYS)
    if repo is None:
        return data, None
    found = sorted((k for k in raw if repo_matches(k, repo, base_dir)), key=len, reverse=True)
    if not found:
        return data, None
    entry = raw[found[0]]
    return (_deep_merge(entry, data) if own_file else _deep_merge(data, entry)), found[0]


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def resolve_includes(data: dict[str, Any], base_dir: Path, seen: tuple[Path, ...] = ()) -> dict[str, Any]:
    """Apply ``include = "path"`` (or a list): included files first, this file on top. A file with a ``[bundle]``
    table is a team bundle, checked again here so that one edited by hand still sets shared settings only."""
    data = dict(data)
    if "bundle" in data:
        from graylog_mcp.bundle import check_bundle

        check_bundle(data, str(seen[-1]) if seen else "config")
        del data["bundle"]
    includes = data.pop("include", [])
    if isinstance(includes, str):
        includes = [includes]
    if not isinstance(includes, list) or not all(isinstance(i, str) for i in includes):
        raise ConfigError("include: expected a path or a list of paths")
    merged: dict[str, Any] = {}
    for item in includes:
        try:
            path = (base_dir / Path(item).expanduser()).resolve()
        except (RuntimeError, ValueError):  # ~name of a user this machine does not have; a NUL byte in the path
            raise ConfigError(f"include: cannot read the path {item!r}") from None
        if path in seen:
            raise ConfigError(f"include cycle: {' -> '.join(str(p) for p in (*seen, path))}")
        if not path.is_file():
            raise ConfigError(f"include: file not found: {path}")
        try:
            with path.open("rb") as fh:
                inner = tomllib.load(fh)
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise ConfigError(f"{path}: invalid TOML: {exc}") from None
        merged = _deep_merge(merged, resolve_includes(inner, path.parent, (*seen, path)))
    return _deep_merge(merged, data)


def read_config_file(path: Path) -> dict[str, Any]:
    """A config file with its includes applied."""
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from None
    return resolve_includes(data, path.parent, (path.resolve(),))


# --------------------------------------------------------------------------- entry points


def _env_overrides(data: dict[str, Any]) -> dict[str, Any]:
    """Apply GRAYLOG_* environment variables on top of (possibly empty) file data."""
    data = dict(data)
    if os.environ.get("GRAYLOG_TIMEZONE"):
        data["timezone"] = os.environ["GRAYLOG_TIMEZONE"]
    if os.environ.get("GRAYLOG_REDACTION_PACKS"):
        red = dict(data.get("redaction", {}))
        red["packs"] = [p.strip() for p in os.environ["GRAYLOG_REDACTION_PACKS"].split(",") if p.strip()]
        data["redaction"] = red
    if os.environ.get("GRAYLOG_REDACTION_PROFILE"):
        data["redaction"] = {**data.get("redaction", {}), "profile": os.environ["GRAYLOG_REDACTION_PROFILE"].strip()}
    if os.environ.get("GRAYLOG_APP_PACKAGES"):
        st = dict(data.get("stacktrace", {}))
        st["app_packages"] = [p.strip() for p in os.environ["GRAYLOG_APP_PACKAGES"].split(",") if p.strip()]
        data["stacktrace"] = st
    if os.environ.get("GRAYLOG_MCP_SERVICE"):
        focus = dict(data.get("focus") or {})
        value = os.environ["GRAYLOG_MCP_SERVICE"].strip()
        focus["service"] = False if value.lower() in ("off", "none", "false") else value
        data["focus"] = focus
    if os.environ.get("GRAYLOG_MCP_GROUPS"):
        data["only_groups"] = [g.strip() for g in os.environ["GRAYLOG_MCP_GROUPS"].split(",") if g.strip()]
    if os.environ.get("GRAYLOG_MCP_HTTP_TOKEN"):
        http = dict(data.get("http", {}))
        http.setdefault("auth_token_env", "GRAYLOG_MCP_HTTP_TOKEN")
        data["http"] = http

    if not data.get("instances") and not data.get("groups") and os.environ.get("GRAYLOG_URL"):
        inst: dict[str, Any] = {"url": os.environ["GRAYLOG_URL"]}
        if os.environ.get("GRAYLOG_TOKEN"):
            inst["token_env"] = "GRAYLOG_TOKEN"
        elif os.environ.get("GRAYLOG_USERNAME"):
            inst.update(auth="basic", username_env="GRAYLOG_USERNAME", password_env="GRAYLOG_PASSWORD")
        verify = _bool_env("GRAYLOG_VERIFY_TLS")
        if verify is not None:
            inst["verify_tls"] = verify
        if os.environ.get("GRAYLOG_CA_BUNDLE"):
            inst["ca_bundle"] = os.environ["GRAYLOG_CA_BUNDLE"]
        if os.environ.get("GRAYLOG_PROXY"):
            inst["proxy"] = os.environ["GRAYLOG_PROXY"]
        data["instances"] = {"default": inst}
    return data


PROJECT_CONFIG_NAMES = (".graylog-mcp.toml", "graylog-mcp.toml")


def find_project_config(start: Path | None = None) -> Path | None:
    """A config committed in the project: the current directory or a parent, up to the repo root."""
    current = (start or Path.cwd()).resolve()
    for directory in (current, *current.parents):
        for name in PROJECT_CONFIG_NAMES:
            candidate = directory / name
            if candidate.is_file():
                return candidate
        if (directory / ".git").exists():
            break  # do not leave the repository
    return None


def default_config_path(start: Path | None = None) -> Path | None:
    """GRAYLOG_MCP_CONFIG, else a project config (.graylog-mcp.toml from ``start`` or the current directory up
    to the repository root), else the user config."""
    env = os.environ.get("GRAYLOG_MCP_CONFIG")
    if env:
        return Path(env).expanduser()
    project = find_project_config(start)
    if project is not None:
        return project
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    candidate = base / "graylog-mcp" / "config.toml"
    return candidate if candidate.is_file() else None


def load_config(
    path: str | os.PathLike[str] | None = None,
    require_usable: bool = True,
    repo_dir: Path | None = None,
    repo: RepoInfo | None = None,
) -> Config:
    """Load and validate the configuration. Raises ``ConfigError`` on any problem. ``repo``: a repository
    known by its identity only (its folder is not read)."""
    file_path = Path(path).expanduser() if path else default_config_path(repo_dir)
    data: dict[str, Any] = {}
    source = "env"
    if file_path is not None:
        if not file_path.is_file():
            raise ConfigError(f"config file not found: {file_path}")
        data = read_config_file(file_path)
        source = str(file_path)
    if repo is not None:
        return parse_config(data, source=source, require_usable=require_usable, repo=repo)
    return parse_config(data, source=source, require_usable=require_usable, repo_dir=repo_dir or Path.cwd())


def _repo_names(repo: RepoInfo | None) -> tuple[str, ...]:
    if repo is None or repo.folder_name is None:
        return ()
    names = [repo.folder_name]
    if repo.remote:
        names.append(repo.remote.rsplit("/", 1)[-1])
    return tuple(dict.fromkeys(n for n in names if n))


def _parse_focus(raw: Any, repo: RepoInfo | None) -> Focus:
    """[focus] service = "name" | ["a", "b"] | "auto" (default inside a repository) | false; field; streams."""
    names = _repo_names(repo)
    if raw is None:
        return Focus(auto=True, repo_names=names)
    if not isinstance(raw, dict):
        raise ConfigError("focus: expected a table")
    _check_keys("focus", raw, {"service", "field", "streams"})
    service = raw.get("service", "auto")
    services: tuple[str, ...] = ()
    auto = False
    if service == "auto":
        auto = True
    elif isinstance(service, str) and service.strip():
        services = (service.strip(),)
    elif isinstance(service, list) and service and all(isinstance(v, str) and v.strip() for v in service):
        services = tuple(v.strip() for v in service)
    elif service not in (False, ""):
        raise ConfigError('focus.service: expected a service name, a list of names, "auto" or false')
    field_name = raw.get("field")
    if field_name is not None and (not isinstance(field_name, str) or not field_name.strip()):
        raise ConfigError("focus.field: expected a field name")
    streams = raw.get("streams", [])
    if isinstance(streams, str):
        streams = [streams]
    if not isinstance(streams, list) or not all(isinstance(v, str) and v.strip() for v in streams):
        raise ConfigError("focus.streams: expected a list of stream names or ids")
    return Focus(services, auto, field_name.strip() if field_name else None, tuple(streams), names)


def _only_groups(value: Any, groups: dict[str, GroupInfo]) -> tuple[str, ...] | None:
    """``only_groups``: a group, a list of groups, or "*" for every group (None)."""
    names = [value] if isinstance(value, str) else value
    if not isinstance(names, list) or not all(isinstance(n, str) and n.strip() for n in names) or not names:
        raise ConfigError('only_groups: expected a group name, a list of group names or "*"')
    if "*" in names:
        return None
    by_lower = {g.lower(): g for g in groups}
    unknown = [n for n in names if n.strip().lower() not in by_lower]
    if unknown:
        raise ConfigError(f"only_groups: unknown group {unknown[0]!r} (groups: {', '.join(groups) or 'none'})")
    return tuple(dict.fromkeys(by_lower[n.strip().lower()] for n in names))


def parse_config(
    data: dict[str, Any],
    source: str = "env",
    require_usable: bool = True,
    repo_dir: Path | None = None,
    scoped: bool = True,
    repo: RepoInfo | None = None,
) -> Config:
    """Validate configuration data. ``require_usable=False`` accepts a config whose secrets are not set
    in this environment (used when editing a config file for others). ``scoped=False`` keeps every group
    even when ``only_groups`` or the current repository would narrow them (used by the editors). The
    repository is ``repo`` (known by its identity, on another machine) or the one holding ``repo_dir``."""
    data = _env_overrides(data)
    _check_keys("config", data, _TOP_KEYS)
    if "include" in data:
        raise ConfigError("include only works in a config file (paths are relative to that file)")
    if repo is None and repo_dir is not None:
        repo = detect_repo(repo_dir)
    from_file = source not in ("env", "test", "editor") and Path(source).is_file()
    base_dir = (Path(source).parent if from_file else repo_dir or Path.cwd()).resolve()
    own_file = from_file and repo is not None and repo.root is not None and base_dir.is_relative_to(repo.root)
    data, repo_entry = _repo_settings(data, repo, base_dir, own_file)

    timezone = _check_timezone("timezone", data.get("timezone", "UTC"))
    inv_data = data.get("investigation", {})
    if not isinstance(inv_data, dict):
        raise ConfigError("investigation: expected a table")
    _check_keys("investigation", inv_data, _INVESTIGATION_KEYS)
    defaults = _investigation(
        "investigation",
        inv_data,
        {
            "timezone": timezone,
            "trace_fields": tuple(DEFAULT_TRACE_FIELDS),
            "service_fields": tuple(DEFAULT_SERVICE_FIELDS),
            "default_fields": tuple(DEFAULT_FIELDS),
            "error_query": DEFAULT_ERROR_QUERY,
            "group_fields": dict(DEFAULT_GROUP_FIELDS),
            "message_lookup_range": "30d",
            "version_fields": tuple(DEFAULT_VERSION_FIELDS),
            "latency_fields": tuple(DEFAULT_LATENCY_FIELDS),
            "change_query": DEFAULT_CHANGE_QUERY,
            "endpoint_fields": tuple(DEFAULT_ENDPOINT_FIELDS),
            "status_fields": tuple(DEFAULT_STATUS_FIELDS),
            "business_error_query": "",
            "technical_error_query": "",
            "slow_ms": DEFAULT_SLOW_MS,
            "latency_unit": "auto",
        },
    )

    raw_instances = data.get("instances") or {}
    if not isinstance(raw_instances, dict):
        raise ConfigError("instances: expected a table of [instances.<name>]")
    env_defaults = _parse_environments(data.get("environments") or {})
    groups, grouped = _expand_groups(data.get("groups") or {}, env_defaults)
    raw_instances = {
        name: _with_env_defaults(inst, env_defaults, inst.get("environment")) if isinstance(inst, dict) else inst
        for name, inst in raw_instances.items()
    }
    for name in grouped:
        if name in raw_instances:
            raise ConfigError(f"instance {name!r} is defined both under [instances] and [groups]")
    all_raw = {**raw_instances, **grouped}
    if not all_raw:
        raise ConfigError(
            "no Graylog instance configured: set GRAYLOG_URL and GRAYLOG_TOKEN, define [instances.<name>] or "
            "[groups.<group>.environments.<env>] in a config file, or run 'graylog-mcp init'"
        )
    instances = {}
    for name, inst in all_raw.items():
        if not re.fullmatch(rf"{_LABEL}(/{_LABEL})?", name):
            raise ConfigError(f"instances.{name}: names may only contain letters, digits, '_', '-', '.'")
        instances[name] = _parse_instance(name, inst, defaults)
    for inst in instances.values():
        if inst.group and inst.group not in groups:
            groups[inst.group] = GroupInfo(inst.group)
    presets = _parse_presets(data.get("presets", {}))
    repo_root = repo.root if repo is not None else None
    if from_file:
        check_repository_files(_repo_files(Path(source), repo_root))
    ask = _parse_ask(data.get("ask", {}))
    glossary = _parse_glossary(data.get("glossary", {}), presets, ask.code_patterns)
    _check_aliases(glossary, instances)  # before the scope narrows them: a clash is a mistake wherever it runs

    default_group = data.get("default_group")
    default_environment = data.get("default_environment")
    current_repo = repo_group = None
    if repo is not None and (any(g.repos for g in groups.values()) or repo_entry or repo.cwd is None):
        current_repo = repo.label
        repo_group = match_repo(groups, repo, base_dir)
        if default_group is None and not data.get("default_instance"):
            default_group = repo_group  # run inside a listed repository: its group is the default
    if default_group is not None and default_group not in groups:
        raise ConfigError(f"default_group {default_group!r} is not a configured group ({', '.join(groups) or 'none'})")
    default_instance = data.get("default_instance")

    # Inside a group's repository, or with only_groups, the server loads only those groups: a repository of
    # one system never reaches the logs of another by mistake.
    scope = scope_reason = None
    if "only_groups" in data:
        scope = _only_groups(data["only_groups"], groups)
        scope_reason = "only_groups" if scope else None
    elif repo_group:
        scope, scope_reason = (repo_group,), "repository"
    out_of_scope: dict[str, str] = {}
    if scope and scoped:
        out_of_scope = {n: i.group or "" for n, i in instances.items() if i.group not in scope}
        instances = {n: i for n, i in instances.items() if i.group in scope}
        groups = {g: info for g, info in groups.items() if g in scope}
        if default_group not in scope:
            default_group = repo_group if repo_group in scope else scope[0]
        if default_instance in out_of_scope:
            default_instance = None
        if not instances:
            raise ConfigError(f"no instance in {', '.join(scope)}: add an environment to the group first")
    elif not scoped:
        scope = scope_reason = None
    usable = [i for i in instances.values() if i.unavailable is None]
    if not usable and require_usable:
        raise ConfigError("; ".join(str(i.unavailable) for i in instances.values()))
    if not default_instance and default_group:
        env = groups[default_group].default_environment or default_environment
        members = [i for i in instances.values() if i.group == default_group]
        pick = next((i for i in members if env and i.environment == env), None) or next(
            (i for i in members if i.unavailable is None), members[0]
        )
        default_instance = pick.name
    if not default_instance and default_environment:
        match = [i for i in instances.values() if i.environment == default_environment]
        default_instance = match[0].name if match else None
    default_instance = default_instance or (usable[0] if usable else next(iter(instances.values()))).name
    if default_instance not in instances:
        raise ConfigError(f"default_instance {default_instance!r} is not a configured instance")

    return Config(
        instances=instances,
        default_instance=default_instance,
        groups=groups,
        default_group=default_group,
        default_environment=default_environment,
        environments={e: str(d.get("description", "")) for e, d in env_defaults.items()},
        current_repo=current_repo,
        repo_group=repo_group,
        scope=scope,
        scope_reason=scope_reason,
        out_of_scope=out_of_scope,
        focus=_parse_focus(data.get("focus"), repo),
        limits=_parse_limits(data.get("limits", {})),
        redaction=_parse_redaction(data.get("redaction", {})),
        stacktrace=_parse_stacktrace(data.get("stacktrace", {})),
        presets=presets,
        prompts=_parse_prompts(data.get("prompts", {})),
        scan=_parse_scan(data.get("scan", {})),
        http=_parse_http(data.get("http", {})),
        ask=ask,
        glossary=glossary,
        source=source,
        ui_links=_parse_ui_links(data.get("ui_links", "auto")),
    )


def _parse_ui_links(value: Any) -> bool:
    if value not in ("auto", "off"):
        raise ConfigError('ui_links: expected "auto" (a link while the admin page runs) or "off"')
    return value == "auto"
