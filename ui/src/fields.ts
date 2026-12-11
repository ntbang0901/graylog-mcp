import type { Proposal } from "./operations";

export const SETTING_META: Record<string, readonly [string, string, string]> = {
    description: ["Description", "text", "shown to the model, e.g. Production"],
    trace_fields: [
        "Trace / correlation id fields",
        "list",
        "used by trace_request and the service map",
    ],
    service_fields: [
        "Service name fields",
        "list",
        "the first one present names the service",
    ],
    version_fields: ["Version fields", "list", "a new value marks a deploy"],
    latency_fields: [
        "Latency fields",
        "list",
        "used by root_cause and the log explorer",
    ],
    endpoint_fields: [
        "API fields",
        "list",
        "the first one present names the API; a route template beats a path with ids",
    ],
    status_fields: [
        "HTTP status fields",
        "list",
        "the first one present holds the status code",
    ],
    business_error_query: [
        "Business error query",
        "text",
        "empty: a status from 400 to 499",
    ],
    technical_error_query: [
        "Technical error query",
        "text",
        "empty: a status from 500 to 599, or the error query",
    ],
    slow_ms: ["Slow call thresholds (ms)", "list", "e.g. 1000, 3000, 10000"],
    latency_unit: [
        "Latency unit",
        "select:auto,ms,s",
        "auto: ms, but seconds for request_time",
    ],
    default_fields: ["Fields shown in search results", "list", ""],
    error_query: [
        "Error query",
        "text",
        "Lucene, e.g. level:<=3 or level:(ERROR OR FATAL)",
    ],
    change_query: [
        "Start / stop lines",
        "text",
        "lines that mark a restart or config reload",
    ],
    message_lookup_range: ["get_message lookup range", "text", "e.g. 30d"],
    "group_fields.exception": [
        "Exception class field",
        "text",
        "error_summary group_by=exception",
    ],
    "group_fields.logger": [
        "Logger field",
        "text",
        "error_summary group_by=logger",
    ],
    timezone: ["Timezone", "text", "IANA name, e.g. Asia/Ho_Chi_Minh"],
    verify_tls: ["Verify TLS certificate", "bool", ""],
    ca_bundle: ["CA bundle path", "text", "for internal certificates"],
    proxy: ["Proxy", "text", "e.g. http://proxy:3128"],
    timeout: ["Timeout (seconds)", "number", ""],
    max_concurrency: [
        "Max concurrent requests",
        "number",
        "to this Graylog, across every session",
    ],
    retries: [
        "Retries",
        "number",
        "after connection errors, 429 and 502/503/504",
    ],
    message_api: [
        "Message API",
        "select:auto,universal,views,scripting",
        "auto picks by Graylog version",
    ],
    aggregation_api: [
        "Aggregation API",
        "select:auto,views,scripting",
        "auto picks by Graylog version",
    ],
    default_group: [
        "Default group",
        "groups",
        "when a question names no system",
    ],
    default_environment: [
        "Default environment",
        "text",
        "when only a system is named",
    ],
    default_instance: [
        "Default instance",
        "instances",
        "overrides the two above",
    ],
    app_packages: [
        "Application packages",
        "list",
        "stack frames from these are kept, e.g. com.acme",
    ],
    group_fields: ["Exception / logger fields", "text", ""],
};
export const SETTING_SECTIONS: [string, string, string[]][] = [
    [
        "Field names in your logs",
        "Leave empty to use what the parent level uses",
        [
            "service_fields",
            "trace_fields",
            "version_fields",
            "latency_fields",
            "group_fields.exception",
            "group_fields.logger",
            "default_fields",
            "app_packages",
        ],
    ],
    ["Queries", "", ["error_query", "change_query", "message_lookup_range"]],
    [
        "Log explorer",
        "How the API table reads your request logs",
        [
            "endpoint_fields",
            "status_fields",
            "latency_unit",
            "slow_ms",
            "business_error_query",
            "technical_error_query",
        ],
    ],
    [
        "General",
        "Defaults and display",
        [
            "description",
            "timezone",
            "default_group",
            "default_environment",
            "default_instance",
        ],
    ],
    [
        "Connection",
        "",
        [
            "verify_tls",
            "ca_bundle",
            "proxy",
            "timeout",
            "max_concurrency",
            "retries",
            "message_api",
            "aggregation_api",
        ],
    ],
];

// The environment whose proposals a level shows: the instance itself, or the first environment of a group, whose
// status lists the group's proposals too. Global and shared-environment levels are written directly: none.
export function fieldsInstance(
    scope: string,
    instances: { name: string; group: string | null }[],
) {
    const found = scope.startsWith("instance:")
        ? instances.find((e) => e.name === scope.slice(9))
        : scope.startsWith("group:")
          ? instances.find((e) => e.group === scope.slice(6))
          : undefined;
    return found?.name || "";
}
// The field proposals shown at a level: at a group only the group's own; at an environment its own and its
// group's, since both change what it uses.
export function fieldProposals(proposals: Proposal[], scope: string) {
    const shown = proposals.filter(
        (p) =>
            p.kind === "fields" &&
            (!scope.startsWith("group:") || p.scope === scope),
    );
    return {
        pending: shown.filter((p) => p.status === "pending"),
        history: shown.filter((p) => p.status !== "pending"),
    };
}
// Asks the agent to set up the field settings of one environment, or with scope "group" of every environment of
// its group, and to propose them for approval
export function fieldSetupPrompt(
    instance: string,
    scope: "instance" | "group",
    group: string | null = null,
) {
    if (!instance) return "";
    const target = JSON.stringify(instance);
    const where =
        scope === "group" && group
            ? `Set up the log fields of every environment of Graylog group ${JSON.stringify(group)} using my local Graylog MCP server. Check them on environment ${target}, which belongs to it.`
            : `Set up the log fields of Graylog environment ${target} using my local Graylog MCP server.`;
    return [
        where,
        "",
        `Start with configure(action="detect_fields", instance=${target}). It suggests settings from field names, checks each against the logs and shows the current values and where they come from. Its suggestions are only a starting point.`,
        "Confirm each setting from the values with describe, aggregate kind='top' and trace_request on a sample id: a service field names a handful of services, a trace id reaches a second service, a latency field is numeric in the unit set, a status field holds HTTP codes. Read this project's logging code when you have it (log format, MDC keys, error codes). Ask me only what the logs and code cannot answer, such as which errors are business failures.",
        "",
        `Propose with configure(action="propose_fields", instance=${target}, settings={only the keys to change}, scope="${scope}", evidence=[...], steps=[...]). "" or [] removes a setting at this scope so it is inherited. In evidence send one {setting, reason} per setting with what confirmed it and redacted samples. In steps send the read-only calls that led here as {tool, arguments, result} with one short line each. Then show me the validation results, every warning and the proposal ID.`,
        ...(scope === "instance" && group
            ? [
                  `Use scope="group" instead only if I confirm that every environment of group ${JSON.stringify(group)} logs the same way.`,
              ]
            : []),
        "Never approve without my explicit yes. I can also review and approve the proposal on the Log fields page. Never write to Graylog.",
    ].join("\n");
}
export interface DetectApplyAnswer {
    ok?: boolean;
    // Present when the level is an environment or a group: the settings wait for approval
    proposal?: { id: string; status: string };
}
// What Apply on Detect sends: the suggestions the reader kept, and the window they were read from, over which the
// server checks a proposal again
export function detectApplyBody(
    detection: { suggested?: Record<string, unknown>; app_packages?: string[] },
    selected: Set<string>,
    scope: string,
    range: string,
) {
    return {
        suggested: Object.fromEntries(
            Object.entries(detection.suggested || {}).filter(([k]) =>
                selected.has(k),
            ),
        ),
        scope,
        app_packages: selected.has("__app_packages")
            ? detection.app_packages || []
            : [],
        range,
    };
}
// Applied directly, or saved as a proposal: then nothing has changed yet and the page must not say it has
export function detectApplied(answer: DetectApplyAnswer, where: string) {
    const proposal = answer.proposal?.id || "";
    return {
        proposal,
        message: proposal
            ? "Proposed: waiting for approval"
            : `Applied to ${where}`,
    };
}
