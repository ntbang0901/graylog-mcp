"""One model tool for local operations and field setup, and approval."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from graylog_mcp.toolspecs.spec import Instance, ToolSpec, single


class ConfigureArgs(BaseModel):
    action: Literal[
        "status",
        "check",
        "detect_fields",
        "propose_fields",
        "propose_operations",
        "propose_monitor",
        "approve",
        "reject",
        "undo",
    ] = "status"
    instance: Instance = None
    settings: Annotated[
        dict[str, Any] | None,
        Field(
            description="propose_fields: only the keys to change; '' or [] removes one here so it is inherited. "
            "service_fields, trace_fields, version_fields, latency_fields, endpoint_fields, status_fields, "
            "default_fields (lists); latency_unit=auto|ms|s; error_query, business_error_query, "
            "technical_error_query, change_query (Lucene); group_fields.exception, group_fields.logger (a field); "
            "slow_ms (ms thresholds)"
        ),
    ] = None
    scope: Annotated[
        Literal["instance", "group"],
        Field(description="propose_fields: this instance, or every environment of its group (checked on each)"),
    ] = "instance"
    sources: Annotated[
        list[dict[str, Any]] | None,
        Field(
            description="Complete replacement sources: name, kind, query, "
            "fields {operation, service?, method?, latency?, status?|ok?, code?, parent?, child?, parent_function?}, "
            "latency_unit=ms|s, normalize, failure? {class: Lucene query} for failures the status misses, "
            "e.g. {business: 'result:REJECTED'}, links? [{to: source it calls, by: route|trace, route only: "
            "from_field?, to_field?, service_from? + service_to?}]"
        ),
    ] = None
    operation: Annotated[str, Field(description="service + method + normalized operation")] = ""
    source: Annotated[str, Field(description="Approved source name; omitted only when unambiguous")] = ""
    rules: Annotated[
        list[str] | None, Field(description="Monitor rules: p95 > 1000ms, err > 2%, traffic < 50%, new error code")
    ] = None
    window: str = "10m"
    baseline: Literal["1d", "7d"] = "1d"
    evidence: Annotated[
        list[dict[str, Any]] | None,
        Field(description="Per-source or per-setting coverage, redacted samples and what confirmed it"),
    ] = None
    steps: Annotated[
        list[dict[str, Any]] | None,
        Field(description="Read-only calls that led here, up to 30: {tool, arguments, result}, one short line each"),
    ] = None
    id: str = ""
    range: str = "24h"


CONFIGURE = ToolSpec(
    "configure",
    "Configure fields and operations",
    "Propose local field settings, operation sources or monitors; pending until approved. status shows the field "
    "settings in use and where each comes from, active sources, pending proposals and history; check tests approved "
    "ones against the logs; detect_fields suggests field settings from field names as a starting point. "
    "Local clients only. Call approve ONLY after explicit user approval. "
    "A proposal goes stale, and undo is refused, only when the settings it changes were edited since. "
    "propose_fields checks each value on the logs: an absent field, a non-numeric latency, a status without HTTP "
    "codes or an invalid query refuses it. A proposed source validates as ready, partial (no latency) "
    "or needs_extractor (operation only in message text); approving a proposal with the latter is refused. "
    "Monitor rules=[] proposes removal; window sustains breaches, baseline=1d|7d is seasonal. Never writes Graylog.",
    ConfigureArgs,
    single("configure"),
    read_only=False,
)
