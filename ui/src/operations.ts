import { signal } from "@preact/signals";
import { api } from "./api";
import { currentEnv, instances, navigate } from "./store";
import { pathOf, registerScreen, setAddress } from "./router";
import type { LogsView } from "./scripts/types";
import { windowMinutes } from "./heavy";
import { SETTING_META } from "./fields";

// The log lines of one operation over the window its figures cover. The failure switch reads the source's own
// failure rule, the one its error count used, never the instance's error level: a gateway logs every status at info.
export function operationLogs(
    row: OperationRow,
    instance: string,
    range: string,
    title = row.key,
): LogsView {
    return {
        instance,
        range,
        query: row.query || "*",
        title,
        errorQuery: row.failure_query || undefined,
        failureQueries: row.failure_queries,
        failures: true,
    };
}

export interface Source {
    name: string;
    kind: string;
    query: string;
    fields: Record<string, string>;
    latency_unit: string;
    normalize: boolean;
    // Lucene query per failure class; absent when only the status or ok rule counts
    failure?: Record<string, string>;
    // The sources this one calls
    links?: SourceLink[];
}
export interface SourceLink {
    to: string;
    by: "route" | "trace";
    from_field?: string;
    to_field?: string;
    service_from?: string;
    service_to?: string;
}
// One link of one operation: the operations of the other source it is joined to
export interface PathPart {
    direction: "upstream" | "downstream";
    by: "route" | "trace";
    source: string;
    kind: string;
    rows: (OperationRow & { calls_per_request?: number })[];
    more: boolean;
    note: string | null;
    // A trace link's figures cover these requests only
    sampled_traces?: number;
}
export interface PathAnswer {
    links: PathPart[];
    failed_trace: string | null;
    note: string | null;
    range?: { from: string; to: string };
}
// "Called by gateway · by route", "Calls billing · by trace id, 50 requests sampled"
export function pathHeading(part: PathPart) {
    const how =
        part.by === "route"
            ? "by route"
            : part.sampled_traces
              ? `by trace id, ${part.sampled_traces} ${part.sampled_traces === 1 ? "request" : "requests"} sampled`
              : "by trace id";
    return {
        lead: part.direction === "upstream" ? "Called by" : "Calls",
        source: part.source,
        how,
    };
}
// A link of a proposed source and what validation found of it
export interface LinkCheck {
    to: string;
    by: "route" | "trace";
    // The fields a route link joins on; "" when it uses the operation fields as they are
    fields: string;
    // What was found on a sample; "" when validation did not report it
    found: string;
}
export function linkChecks(source: Source, result: Entry): LinkCheck[] {
    const matches = Array.isArray(result.link_matches)
        ? result.link_matches.filter(isEntry)
        : [];
    return (source.links ?? []).map((link, i) => {
        const pair = (a?: string, b?: string) =>
            a || b ? `${a || "operation"} = ${b || "operation"}` : "";
        const m: Entry = matches[i] ?? {},
            sampled = typeof m.sampled === "number" ? m.sampled : null,
            what = link.by === "route" ? "routes" : "trace ids";
        return {
            to: link.to,
            by: link.by,
            fields: [
                pair(link.from_field, link.to_field),
                pair(link.service_from, link.service_to),
            ]
                .filter(Boolean)
                .join(", "),
            found:
                sampled === null || typeof m.matched !== "number"
                    ? ""
                    : sampled
                      ? `${m.matched} of ${sampled} sampled ${what} found there`
                      : `no ${what} to check yet`,
        };
    });
}
export interface Monitor {
    operation: string;
    source: string;
    rules: string[];
    for: string;
    baseline: string;
}
export interface Proposal {
    id: string;
    instance: string;
    created: number;
    author: string;
    kind: string;
    status: string;
    // Approved, and the config is still as that approval left it
    undoable?: boolean;
    // "instance:<name>" or "group:<g>"; absent from servers that predate group proposals
    scope?: string;
    // Field settings: {setting: value}, where "" or [] removes the setting at the scope so it is inherited
    payload: Source[] | Monitor[] | Record<string, unknown>;
    evidence: unknown;
    // The read-only calls the agent made before proposing; absent from servers that predate it
    steps?: unknown;
}
export interface AgentStep {
    tool: string;
    arguments: string;
    result: string;
}
export interface MonitorState {
    operation: string;
    state: string;
    checked_at: number;
    count?: number;
    baseline_count?: number | null;
    checks: {
        rule: string;
        state: string;
        value: unknown;
        note?: string | null;
        since?: number | null;
    }[];
}
// A field setting the instance uses and the layer it comes from: instance, group, environment, global, default, or
// loaded when the server runs without a config file
export interface FieldInUse {
    value: unknown;
    from: string;
}
export interface OperationStatus {
    instance: string;
    // Absent from servers that predate field proposals
    fields?: Record<string, FieldInUse>;
    workloads: Source[];
    monitors: Monitor[];
    proposals: Proposal[];
    states: MonitorState[];
    writable: boolean;
}
export interface OperationRow {
    key: string;
    service: string;
    method: string;
    operation: string;
    function?: string;
    query: string | null;
    count: number;
    errors?: number | null;
    error_pct?: number | null;
    // Only when the source defines more than one failure class ("technical", "business", ...)
    errors_by_class?: Record<string, number | null>;
    error_pct_by_class?: Record<string, number | null>;
    // The lines behind errors: AND it with query. Null when the source has no failure rule.
    failure_query?: string | null;
    failure_queries?: Record<string, string>;
    latency_ms?: { p50: number | null; p95: number | null; p99: number | null };
    sum_ms?: number;
    raw_values: string[];
    // Only in the answer for one operation: null when the source maps no status or code field
    status_mix?: StatusMix | null;
    // `classes`: the failed requests of the code per failure class, only when the source defines several
    error_codes?:
        | { code: string; count: number; classes?: Record<string, number> }[]
        | null;
    error_codes_more?: boolean;
    // Only in a function answer: the caller (null at the top of the tree), depth in the call tree (0 when the source
    // maps no caller field), calls per request (null when the operation's requests are unknown) and whether the p95
    // is at least half of the operation's
    caller?: string | null;
    depth?: number;
    calls_per_request?: number | null;
    hot?: boolean;
    // Only with trend=1: null when the values of the row could not be searched (redacted)
    trend?: RowTrend | null;
}
// Requests per time bucket of the window, requests in the same window before it, and the change in percent
export interface RowTrend {
    spark: number[];
    before: number;
    change_pct: number | null;
    // Whether the change is more than chance, by the test scan uses for two rates
    significant: boolean;
}
// What a trend compares with: "yesterday" for a window up to a day, else "previous period"; `capped` when the
// baseline counted only the busiest raw values of a source
export interface TrendMeta {
    interval_s: number;
    against: string;
    capped?: boolean;
}
// Requests per status class; `other` has no status in 2xx to 5xx (missing, textual or rare values)
export interface StatusMix {
    "2xx": number;
    "3xx": number;
    "4xx": number;
    "5xx": number;
    other: number;
}
export interface SeriesBucket {
    t: number;
    count: number;
    errors: number | null;
    latency_ms: {
        p50: number | null;
        p95: number | null;
        p99: number | null;
    } | null;
}
// The answer for one operation (series=1): its own figures for the window and its buckets over time
export interface OperationSeries {
    source: string;
    kind: string;
    interval_s: number;
    buckets: SeriesBucket[];
    operation: OperationRow | null;
    note: string | null;
}
export interface OperationAnswer {
    configured: boolean;
    sources: {
        source: string;
        kind: string;
        rows: OperationRow[];
        more: boolean;
        raw_values_capped?: boolean;
        note?: string | null;
        trend?: TrendMeta;
        // Function answers only: the operation's own requests and p95 (null when it was not found in any source)
        parent?: {
            source: string;
            count: number;
            p95_ms: number | null;
        } | null;
    }[];
}
export const operationStatuses = signal<Record<string, OperationStatus>>({});
// The windows the Operations screen offers; one longer than a day asks before it loads (heavy.ts)
export const OPERATION_WINDOWS: [string, string][] = [
    ["15m", "15 minutes"],
    ["1h", "1 hour"],
    ["6h", "6 hours"],
    ["24h", "24 hours"],
    ["7d", "7 days"],
];
export const operationPick = signal({
    instance: "",
    service: "",
    parent: "",
    method: "",
    source: "",
    range: "1h",
    sort: "" as OperationSort,
});
// The monitor dialog, opened for an operation key and the source it belongs to; both empty when
// adding a monitor from scratch. One dialog (MonitorDialog.tsx) serves every page that opens it.
export const monitorDialog = signal<{
    instance: string;
    operation: string;
    source: string;
} | null>(null);
export function openMonitor(instance: string, operation = "", source = "") {
    monitorDialog.value = { instance, operation, source };
}
export const operationsRefresh = signal(0);
const generations = new Map<string, number>();
export function operationInstance() {
    return (
        currentEnv.value ||
        instances.value.find((e) => e.default)?.name ||
        instances.value[0]?.name ||
        ""
    );
}
export function operationSetupPrompt(
    instance: string,
    service = "",
    range = "24h",
) {
    if (!instance) return "";
    const target = JSON.stringify(instance);
    return [
        `Set up the Operations breakdown for Graylog environment ${target} using my local Graylog MCP server.`,
        ...(service
            ? [`Focus discovery on service ${JSON.stringify(service)}.`]
            : []),
        "",
        `Start with configure(action="status", instance=${target}). Review approved sources and pending proposals; reuse a suitable pending proposal.`,
        `Explore the last ${range} with describe, aggregate and search_logs. Inspect each log type separately and confirm which fields coexist on its messages.`,
        "Map the observed service, operation/path, method, latency and numeric HTTP status or boolean success fields. Confirm latency units and normalize API routes where appropriate. For function logs, identify the parent route that joins them to an operation. Explain any missing structured fields or required Graylog extractors.",
        "",
        `Save a pending proposal with configure(action="propose_operations", instance=${target}, sources=[...], evidence=[...], steps=[...]). Submit the complete source list, preserving existing sources that are still useful. Include per-source coverage, redacted samples and a one-line reason. In steps send the read-only calls that led here as {tool, arguments, result} with one short line each, then show me the validation results and proposal ID.`,
        "Wait for my explicit approval before calling approve. I can review and approve the proposal on the Operation sources page. Never write to Graylog.",
        "After the sources are approved, ask which operations and thresholds I want monitored before proposing Watchlist rules. Bind each monitor to its approved source.",
    ].join("\n");
}
// Asks the agent to change the approved sources, not to set them up again
export function operationUpdatePrompt(instance: string, range = "24h") {
    if (!instance) return "";
    const target = JSON.stringify(instance);
    return [
        `Update the operation sources of Graylog environment ${target} using my local Graylog MCP server. They are already set up: change only what needs changing.`,
        "",
        `Start with configure(action="status", instance=${target}) for the approved sources, monitors and pending proposals, then configure(action="check", instance=${target}, range=${JSON.stringify(range)}) to see what no longer fits the logs.`,
        "For each problem or warning, find the cause with describe, aggregate and search_logs. For every uncounted_codes value, look at its lines and ask me whether it is a failure; read this project's code for new error codes or rules if you have it. Ask me what else changed in what counts as a failure, and whether new services or layers should be added or linked.",
        "",
        `Propose with configure(action="propose_operations", instance=${target}, sources=[...], evidence=[...], steps=[...]): the complete list, every source and setting that still works sent exactly as status shows it, masked values included. Keep source names; monitors are bound to them. Show me what changes and why, then wait for my explicit approval before calling approve. Never write to Graylog.`,
    ].join("\n");
}
export interface SourceCheck {
    name: string;
    kind: string;
    messages: number;
    state: "ok" | "warning" | "broken" | "unchecked";
    problems: string[];
    warnings: string[];
    // Why a source could not be checked
    unchecked?: string;
    uncounted_codes?: { value: string; requests: number }[];
}
export interface ConfigCheck {
    ok: boolean;
    monitors_checked: number;
    sources: SourceCheck[];
    monitors: {
        operation: string;
        source: string;
        problem?: string;
        warning?: string;
    }[];
    truncated?: boolean;
}
export const checkConfiguration = (instance: string) =>
    api<ConfigCheck>("/api/operations", "POST", { action: "check", instance });
// "1 source broken · 2 to look at · 1 monitor needs attention"
export function checkSummary(check: ConfigCheck) {
    const count = (state: SourceCheck["state"]) =>
        check.sources.filter((s) => s.state === state).length;
    const sources = (n: number) => `${n} ${n === 1 ? "source" : "sources"}`;
    const broken = count("broken"),
        warned = count("warning"),
        unchecked = count("unchecked"),
        monitors = check.monitors.length;
    const parts = [
        broken && `${sources(broken)} broken`,
        warned && `${sources(warned)} to look at`,
        unchecked && `${sources(unchecked)} not checked`,
        monitors &&
            `${monitors} ${monitors === 1 ? "monitor needs" : "monitors need"} attention`,
    ].filter(Boolean);
    return parts.length
        ? parts.join(" · ")
        : "The approved settings still fit the logs";
}
export async function loadOperationStatus(instance: string) {
    const generation = (generations.get(instance) || 0) + 1;
    generations.set(instance, generation);
    const data = await api<OperationStatus>(
        `/api/operations?instance=${encodeURIComponent(instance)}`,
    );
    if (generations.get(instance) === generation)
        operationStatuses.value = {
            ...operationStatuses.value,
            [instance]: data,
        };
    return data;
}
export function configPreviewPath(instance: string, id: string) {
    return `/api/operations/preview?${new URLSearchParams({ instance, id })}`;
}
// The TOML that approving a pending proposal writes, rendered by the server the way approval renders it.
export async function loadConfigPreview(instance: string, id: string) {
    return (await api<{ toml: string }>(configPreviewPath(instance, id))).toml;
}
export async function configureOperation(
    instance: string,
    body: Record<string, unknown>,
) {
    const result = await api<{ id: string; status: string }>(
        "/api/operations",
        "POST",
        { ...body, instance },
    );
    await loadOperationStatus(instance);
    operationsRefresh.value++;
    return result;
}
export function showOperations(instance: string, service = "") {
    operationPick.value = {
        instance,
        service,
        parent: "",
        method: "",
        source: "",
        range: "1h",
        sort: "",
    };
    void navigate("operations");
}
// The detail page of one operation: the address keeps the service, method, route and source it is read from
export function showOperation(
    instance: string,
    target: {
        service: string;
        method: string;
        operation: string;
        source: string;
    },
) {
    operationPick.value = {
        instance,
        service: target.service,
        parent: target.operation,
        method: target.method,
        source: target.source,
        range: "1h",
        sort: "",
    };
    void navigate("operations");
}
export function pickOperation(patch: Partial<typeof operationPick.value>) {
    operationPick.value = { ...operationPick.value, ...patch };
    setAddress(operationPath());
}
function operationPath() {
    return pathOf(
        "operations",
        [],
        new URLSearchParams(
            Object.entries(operationPick.value).filter(([, v]) => !!v),
        ),
    );
}
registerScreen("operations", {
    path: operationPath,
    apply: (r) => {
        operationPick.value = {
            instance: r.query.get("instance") || "",
            service: r.query.get("service") || "",
            parent: r.query.get("parent") || "",
            method: r.query.get("method") || "",
            source: r.query.get("source") || "",
            range: OPERATION_WINDOWS.some(([w]) => w === r.query.get("range"))
                ? r.query.get("range")!
                : "1h",
            sort: (["err", "p95"].includes(r.query.get("sort") || "")
                ? r.query.get("sort")
                : "") as OperationSort,
        };
    },
});
export const monitorStateLabel = (s?: MonitorState) =>
    !s
        ? "Awaiting first check"
        : Date.now() / 1000 - s.checked_at > STALE_SECONDS
          ? "Stale · check unavailable"
          : {
                ok: "Within limits",
                pending: "Breach pending",
                breached: "Breached",
                unknown: "Data unavailable",
            }[s.state] || s.state;

type Entry = Record<string, unknown>;
const isEntry = (v: unknown): v is Entry =>
    typeof v === "object" && v !== null && !Array.isArray(v);
const isScalar = (v: unknown): v is string | number =>
    typeof v === "string" || typeof v === "number";
const strings = (v: unknown) =>
    Array.isArray(v) ? v.filter((s): s is string => typeof s === "string") : [];
const REASON_KEYS = ["reason", "why", "summary", "note"];
export interface SourceRole {
    role: string;
    field: string;
    unit: string;
    pct: number | null;
}
// What validation found out about a source: usable, usable without latency, or only after a Graylog extractor
export type SourceStatus =
    | "ready"
    | "partial"
    | "needs_extractor"
    // Carried over as approved although it could not be checked
    | "unverified";
export interface SourceCard {
    source: Source;
    status: SourceStatus;
    // Why a source is partial or needs an extractor; "" when ready
    note: string;
    // Fields an extractor or pipeline rule should set, named by the server
    extractorFields: string[];
    change: "new" | "changed" | "";
    reason: string;
    coverage: string;
    samples: string[];
    messages: number | null;
    roles: SourceRole[];
    preview: { raw: string; operation: string }[];
    failures: FailureClass[];
    links: LinkCheck[];
    raw: string;
}
// One failure class of a proposed source: its query, what it matched in the validation window and one such line
export interface FailureClass {
    name: string;
    query: string;
    // Null for the status or ok rule, which validation does not count
    count: number | null;
    sample: string;
}
export interface MonitorCard {
    monitor: Monitor;
    change: "new" | "changed" | "";
    reason: string;
}
// One environment's check of a proposed field setting, as validation ran it on that environment's logs
export interface FieldCheck {
    instance: string;
    status: "ready" | "warning" | "unchecked" | "refused";
    // What the environment would use after approval: the inherited value when the proposal removes the setting
    value: string;
    coverage: { field: string; pct: number }[];
    // "field: a, b, c" per field, redacted by the server
    samples: string[];
    // Distinct values, medians, query matches and sampled trace ids, in words
    facts: string[];
    warnings: string[];
    problems: string[];
    // Why it was not checked, or how an empty query is read
    note: string;
}
export interface FieldCard {
    setting: string;
    label: string;
    current: string;
    // Where the current value comes from; "" when the server did not say
    from: string;
    proposed: string;
    // "" or []: the setting is removed at the proposal's scope and inherited
    removes: boolean;
    reason: string;
    checks: FieldCheck[];
}
export interface ProposalView {
    sources: SourceCard[];
    monitors: MonitorCard[];
    fields: FieldCard[];
    removedSources: Source[];
    removedMonitors: Monitor[];
    reason: string;
    range: string;
    raw: string;
}
// The agent's read-only calls on a proposal; anything that is not a {tool, arguments, result} line is dropped.
export function agentSteps(p: Proposal): AgentStep[] {
    if (!Array.isArray(p.steps)) return [];
    return p.steps.flatMap((s) =>
        isEntry(s) && typeof s.tool === "string" && s.tool
            ? [
                  {
                      tool: s.tool,
                      arguments:
                          typeof s.arguments === "string" ? s.arguments : "",
                      result: typeof s.result === "string" ? s.result : "",
                  },
              ]
            : [],
    );
}
export function agentSummary(count: number, author: string, when: string) {
    const calls = `${count} read-only ${count === 1 ? "call" : "calls"}`;
    return `${calls}, then one proposal · ${author} · ${when}`;
}
// Pretty JSON of what the cards did not recognise; "" when nothing is left over.
export function rawEvidenceText(value: unknown) {
    const empty =
        value === undefined ||
        value === null ||
        (Array.isArray(value) && !value.length) ||
        (isEntry(value) && !Object.keys(value).length);
    return empty ? "" : JSON.stringify(value, null, 2);
}
// Removes the reason the card shows from `rest` so it is not repeated as raw evidence.
function takeReason(rest: Entry) {
    for (const key of REASON_KEYS)
        if (typeof rest[key] === "string" && rest[key]) {
            const text = rest[key] as string;
            delete rest[key];
            return text;
        }
    return "";
}
const failureText = (s: Source) =>
    JSON.stringify(Object.entries(s.failure ?? {}).sort());
// The classes a source counts, as the server does: its own, and the status or ok rule as "technical" unless set
function failureClasses(source: Source, result: Entry): FailureClass[] {
    const own = Object.entries(source.failure ?? {});
    if (!own.length) return [];
    const counts: Entry = isEntry(result.failure_counts)
            ? result.failure_counts
            : {},
        samples: Entry = isEntry(result.failure_samples)
            ? result.failure_samples
            : {};
    const rows = own.map(([name, query]) => ({
        name,
        query,
        count: typeof counts[name] === "number" ? counts[name] : null,
        sample: typeof samples[name] === "string" ? samples[name] : "",
    }));
    const { status, ok } = source.fields;
    const rule = status ? `${status} 500 to 599` : ok ? `${ok} false` : "";
    return rule && !own.some(([name]) => name === "technical")
        ? [{ name: "technical", query: rule, count: null, sample: "" }, ...rows]
        : rows;
}
function sameSource(a: Source, b: Source) {
    const fields = (s: Source) =>
        JSON.stringify(Object.entries(s.fields).sort());
    return (
        a.kind === b.kind &&
        a.query === b.query &&
        a.latency_unit === b.latency_unit &&
        a.normalize === b.normalize &&
        failureText(a) === failureText(b) &&
        JSON.stringify(a.links ?? []) === JSON.stringify(b.links ?? []) &&
        fields(a) === fields(b)
    );
}
const sameMonitor = (a: Monitor, b: Monitor) =>
    a.source === b.source &&
    a.for === b.for &&
    a.baseline === b.baseline &&
    JSON.stringify(a.rules) === JSON.stringify(b.rules);
// What approving a pending proposal does to one item: adds it, changes it, or leaves it as it is.
function changeOf(
    pending: boolean,
    found: unknown,
    same: boolean,
): "new" | "changed" | "" {
    return !pending ? "" : !found ? "new" : same ? "" : "changed";
}
// A server that predates validation statuses says nothing: the source is ready
export function sourceStatus(value: unknown): SourceStatus {
    return value === "partial" ||
        value === "needs_extractor" ||
        value === "unverified"
        ? value
        : "ready";
}
export function sourceStatusLabel(status: SourceStatus) {
    return status === "needs_extractor"
        ? "needs an extractor"
        : status === "partial"
          ? "partial"
          : status === "unverified"
            ? "not checked"
            : "";
}
// Why Approve is disabled for a proposal: "" when nothing blocks it. The server refuses it as well.
// A proposal holds the whole source list, so one source that needs an extractor blocks all of it.
export function approveBlocker(p: Proposal) {
    if (!isEntry(p.evidence)) return "";
    const validation = Array.isArray(p.evidence.validation)
        ? p.evidence.validation
        : [];
    if (p.kind === "fields") {
        // The server refuses such a proposal when it is made; one stored by an older server is held back here
        const problems = validation.flatMap((v) =>
            isEntry(v) && Array.isArray(v.settings)
                ? v.settings.flatMap((s) =>
                      isEntry(s)
                          ? strings(s.problems).map(
                                (problem) =>
                                    `${String(v.instance)} ${String(s.setting)}: ${problem}`,
                            )
                          : [],
                  )
                : [],
        );
        return problems.length
            ? `validation found problems: ${problems.join("; ")}. Propose again with values these logs carry.`
            : "";
    }
    if (p.kind !== "workloads") return "";
    const names = validation.flatMap((v) =>
        isEntry(v) &&
        v.status === "needs_extractor" &&
        isEntry(v.source) &&
        typeof v.source.name === "string"
            ? [v.source.name]
            : [],
    );
    return names.length
        ? `${names.join(", ")} ${names.length === 1 ? "needs" : "need"} a Graylog extractor first. Propose again without ${names.length === 1 ? "it" : "them"}, or once the extractor sets a field and the source maps it.`
        : "";
}
function sourceCard(
    source: Source,
    index: number,
    authored: unknown[],
    validation: unknown[],
    active: Source[],
    pending: boolean,
): SourceCard {
    const rest: Entry = isEntry(authored[index]) ? { ...authored[index] } : {};
    const reason = takeReason(rest);
    let coverage = "";
    if (isScalar(rest.coverage)) {
        coverage = String(rest.coverage);
        delete rest.coverage;
    }
    let samples: string[] = [];
    if (Array.isArray(rest.samples) && rest.samples.every(isScalar)) {
        samples = rest.samples.map(String);
        delete rest.samples;
    }
    const checked =
        validation.find(
            (v) =>
                isEntry(v) &&
                isEntry(v.source) &&
                v.source.name === source.name,
        ) ?? validation[index];
    const result: Entry = isEntry(checked) ? checked : {};
    const pcts: Entry = isEntry(result.coverage_pct) ? result.coverage_pct : {};
    const found = active.find((s) => s.name === source.name);
    return {
        source,
        status: sourceStatus(result.status),
        note: typeof result.note === "string" ? result.note : "",
        extractorFields: Array.isArray(result.extractor_fields)
            ? result.extractor_fields.filter(
                  (f): f is string => typeof f === "string",
              )
            : [],
        change: changeOf(pending, found, !!found && sameSource(found, source)),
        reason,
        coverage,
        samples,
        messages: typeof result.messages === "number" ? result.messages : null,
        roles: Object.entries(source.fields).map(([role, field]) => ({
            role,
            field,
            unit: role === "latency" ? source.latency_unit : "",
            pct: typeof pcts[role] === "number" ? pcts[role] : null,
        })),
        preview: Array.isArray(result.preview)
            ? result.preview.flatMap((r) =>
                  isEntry(r) && isScalar(r.raw) && isScalar(r.operation)
                      ? [{ raw: String(r.raw), operation: String(r.operation) }]
                      : [],
              )
            : [],
        failures: failureClasses(source, result),
        links: linkChecks(source, result),
        raw: rawEvidenceText(rest),
    };
}
// A setting's value as a card shows it: a list joined by commas, "" when not set
export function settingText(value: unknown): string {
    if (Array.isArray(value)) return value.map(settingText).join(", ");
    if (value === null || value === undefined) return "";
    return typeof value === "object" ? JSON.stringify(value) : String(value);
}
// As the server reads a field proposal: an empty value removes the setting at the scope
const removesSetting = (value: unknown) =>
    value === null ||
    value === undefined ||
    value === "" ||
    (Array.isArray(value) && !value.length);
const FIELD_STATES: FieldCheck["status"][] = [
    "ready",
    "warning",
    "unchecked",
    "refused",
];
function fieldCheck(instance: string, result: Entry): FieldCheck {
    const problems = strings(result.problems),
        warnings = strings(result.warnings);
    const status = FIELD_STATES.find((s) => s === result.status);
    const facts: string[] = [];
    if (isScalar(result.distinct_values))
        facts.push(`${result.distinct_values} distinct values`);
    if (isEntry(result.median))
        for (const [field, median] of Object.entries(result.median))
            if (typeof median === "number")
                facts.push(`median of ${field} ${median}`);
    if (typeof result.matches === "number")
        facts.push(
            `matches ${result.matches} lines` +
                (typeof result.matches_pct === "number"
                    ? ` (${result.matches_pct}%)`
                    : ""),
        );
    if (
        typeof result.sampled_ids === "number" &&
        typeof result.ids_across_services === "number"
    )
        facts.push(
            `${result.ids_across_services} of ${result.sampled_ids} sampled ids reach a second service`,
        );
    return {
        instance,
        // Derived as the server's verdict when a server leaves it out
        status:
            status ??
            (problems.length
                ? "refused"
                : "unchecked" in result
                  ? "unchecked"
                  : warnings.length
                    ? "warning"
                    : "ready"),
        value: settingText(result.value),
        coverage: Array.isArray(result.fields)
            ? result.fields.flatMap((f) =>
                  isEntry(f) &&
                  typeof f.field === "string" &&
                  typeof f.coverage_pct === "number"
                      ? [{ field: f.field, pct: f.coverage_pct }]
                      : [],
              )
            : [],
        samples: isEntry(result.samples)
            ? Object.entries(result.samples).flatMap(([field, values]) =>
                  Array.isArray(values) && values.length
                      ? [`${field}: ${values.map(settingText).join(", ")}`]
                      : [],
              )
            : [],
        facts,
        warnings,
        problems,
        note:
            typeof result.unchecked === "string"
                ? result.unchecked
                : typeof result.note === "string"
                  ? result.note
                  : "",
    };
}
// One card per proposed field setting: its value now and where it comes from, what the proposal sets, the agent's
// reason for it (an evidence entry naming the setting) and how it checked on each environment the scope covers.
function fieldsView(
    p: Proposal,
    fields: Record<string, FieldInUse>,
    view: ProposalView,
) {
    const payload = isEntry(p.payload) ? p.payload : {};
    const ev: Entry = isEntry(p.evidence) ? { ...p.evidence } : {};
    const validation = Array.isArray(ev.validation) ? ev.validation : [];
    if (typeof ev.range === "string") view.range = ev.range;
    const authored = ev.author_evidence;
    for (const key of ["author_evidence", "validation", "range"])
        delete ev[key];
    const left: unknown[] = [];
    const reasons = new Map<string, string>();
    for (const item of Array.isArray(authored)
        ? authored
        : authored
          ? [authored]
          : []) {
        const setting =
            isEntry(item) && typeof item.setting === "string"
                ? item.setting
                : "";
        // An entry about a setting the proposal does not hold is not its reason
        if (!isEntry(item) || (setting && !Object.hasOwn(payload, setting))) {
            left.push(item);
            continue;
        }
        const rest = { ...item };
        if (setting) {
            delete rest.setting;
            reasons.set(setting, takeReason(rest));
        } else if (!view.reason) view.reason = takeReason(rest);
        if (Object.keys(rest).length) left.push(rest);
    }
    view.fields = Object.entries(payload).map(([setting, value]) => ({
        setting,
        label: SETTING_META[setting]?.[0] || setting,
        current: settingText(fields[setting]?.value),
        from: fields[setting]?.from || "",
        proposed: settingText(value),
        removes: removesSetting(value),
        reason: reasons.get(setting) || "",
        checks: validation.flatMap((v) => {
            if (!isEntry(v)) return [];
            const instance = String(v.instance ?? "");
            if (typeof v.unchecked === "string")
                return [fieldCheck(instance, { unchecked: v.unchecked })];
            const found = Array.isArray(v.settings)
                ? v.settings.find((s) => isEntry(s) && s.setting === setting)
                : undefined;
            return isEntry(found) ? [fieldCheck(instance, found)] : [];
        }),
    }));
    if (left.length) ev.author_evidence = left;
    view.raw = rawEvidenceText(ev);
    return view;
}
// What a proposal is about, as its card is titled
export function proposalTitle(kind: string) {
    return kind === "workloads"
        ? "Operation sources"
        : kind === "fields"
          ? "Log fields"
          : "Watchlist";
}
// Which environments approving a proposal changes
export function proposalScopeText(p: Proposal) {
    return p.scope?.startsWith("group:")
        ? `all environments of group ${p.scope.slice(6)}`
        : "this environment";
}
// What a reviewer needs from a proposal: one card per item, what it adds or changes against the
// active list, what approval removes, and whatever evidence the cards do not know.
export function proposalView(
    p: Proposal,
    active: {
        workloads: Source[];
        monitors: Monitor[];
        fields?: Record<string, FieldInUse>;
    },
): ProposalView {
    const pending = p.status === "pending";
    const view: ProposalView = {
        sources: [],
        monitors: [],
        fields: [],
        removedSources: [],
        removedMonitors: [],
        reason: "",
        range: "",
        raw: "",
    };
    if (p.kind === "fields") return fieldsView(p, active.fields ?? {}, view);
    if (p.kind === "workloads") {
        const sources = p.payload as Source[];
        const ev: Entry = isEntry(p.evidence) ? { ...p.evidence } : {};
        const authored = Array.isArray(ev.author_evidence)
            ? ev.author_evidence
            : [];
        const validation = Array.isArray(ev.validation) ? ev.validation : [];
        if (typeof ev.range === "string") view.range = ev.range;
        for (const key of [
            "author_evidence",
            "validation",
            "range",
            "heuristic",
        ])
            delete ev[key];
        view.sources = sources.map((s, i) =>
            sourceCard(s, i, authored, validation, active.workloads, pending),
        );
        if (pending)
            view.removedSources = active.workloads.filter(
                (a) => !sources.some((s) => s.name === a.name),
            );
        view.raw = rawEvidenceText(ev);
        return view;
    }
    const monitors = p.payload as Monitor[];
    const left: unknown[] = [];
    const reasons = new Map<string, string>();
    for (const item of Array.isArray(p.evidence)
        ? p.evidence
        : p.evidence
          ? [p.evidence]
          : []) {
        if (!isEntry(item)) {
            left.push(item);
            continue;
        }
        const rest = { ...item };
        const reason = takeReason(rest);
        const operation =
            typeof rest.operation === "string" ? rest.operation : "";
        if (operation && monitors.some((m) => m.operation === operation)) {
            delete rest.operation;
            reasons.set(operation, reason);
        } else if (reason) view.reason = reason;
        if (Object.keys(rest).length) left.push(rest);
    }
    view.monitors = monitors.map((m) => {
        const found = active.monitors.find((a) => a.operation === m.operation);
        return {
            monitor: m,
            change: changeOf(pending, found, !!found && sameMonitor(found, m)),
            reason: reasons.get(m.operation) || "",
        };
    });
    if (pending)
        view.removedMonitors = active.monitors.filter(
            (a) => !monitors.some((m) => m.operation === a.operation),
        );
    view.raw = rawEvidenceText(left);
    return view;
}
export interface PendingBanner {
    count: number;
    text: string;
    target: Proposal;
    // Other pending proposals that approving the target makes stale
    replaces: number;
}
// Operation source proposals each hold the complete list, so only one of them can be approved: the
// server refuses the others once the config has changed. The banner approves the newest.
export function pendingBanner(
    proposals: Proposal[],
    kind = "workloads",
): PendingBanner | null {
    const pending = proposals.filter(
        (p) => p.kind === kind && p.status === "pending",
    );
    if (!pending.length) return null;
    const target = pending.reduce((a, b) => (b.created >= a.created ? b : a));
    return {
        count: pending.length,
        text: `${pending.length} ${pending.length === 1 ? "proposal" : "proposals"} waiting · nothing takes effect until approved`,
        target,
        replaces: pending.length - 1,
    };
}

// The three parts of an operation key (workloads.operation_key): service and method come first when
// the source maps those roles, and the rest is the route, which may contain spaces.
export interface OperationParts {
    service: string;
    method: string;
    route: string;
}
function leadingWord(text: string): [string, string] {
    const quoted = /^"(?:[^"\\]|\\.)*"/.exec(text);
    if (quoted)
        try {
            return [JSON.parse(quoted[0]), text.slice(quoted[0].length).trim()];
        } catch {
            // not valid JSON: read it as a plain word
        }
    const [word, ...rest] = text.split(/\s+/);
    return [word, rest.join(" ")];
}
export function splitOperation(key: string, source?: Source): OperationParts {
    let rest = key.trim();
    // Monitors resolved from matching logs have no bound source, so guess from the shape of the key:
    // two words before the route are service and method; one is a method when written in capitals.
    const words = rest.split(/\s+/).length - 1;
    const roles: ("service" | "method")[] = source
        ? (["service", "method"] as const).filter((r) => r in source.fields)
        : words >= 2
          ? ["service", "method"]
          : words === 1
            ? [/^[A-Z]+\s/.test(rest) ? "method" : "service"]
            : [];
    const parts: OperationParts = { service: "", method: "", route: "" };
    for (const role of roles) {
        if (!rest) break;
        [parts[role], rest] = leadingWord(rest);
    }
    parts.route = rest;
    return parts;
}

export type WatchGroup = "breaching" | "pending" | "nodata" | "ok";
export const WATCH_LABEL: Record<WatchGroup, string> = {
    breaching: "breaching",
    pending: "breach pending",
    nodata: "no data",
    ok: "ok",
};
export const WATCH_GLYPH: Record<WatchGroup, string> = {
    breaching: "!",
    pending: "!",
    nodata: "?",
    ok: "✓",
};
const WATCH_ORDER: WatchGroup[] = ["breaching", "pending", "nodata", "ok"];
export const STALE_SECONDS = 600;
export interface WatchRule {
    text: string;
    hit: boolean;
}
export interface WatchRow {
    monitor: Monitor;
    group: WatchGroup;
    // "METHOD /route" and the service it belongs to; method and route are read from the key
    // (a guess when the monitor has no source)
    title: string;
    service: string;
    method: string;
    route: string;
    rules: WatchRule[];
    // The failing or unreadable checks in words; empty while every rule is within its limit
    findings: string[];
    baseline: string;
    checkedAt: number | null;
    // A pending proposal would remove this monitor
    removal: boolean;
}
export interface WatchStatus {
    breaching: number;
    pending: number;
    ok: number;
    noData: number;
    lastCheck: number | null;
}
export interface ProposedMonitorRow {
    change: "new" | "changed" | "removed";
    monitor: Monitor;
    title: string;
    service: string;
    reason: string;
}
export interface MonitorProposal {
    proposal: Proposal;
    reason: string;
    rows: ProposedMonitorRow[];
}

export function fmtLatency(ms: number) {
    return ms < 1000 ? `${Math.round(ms)}ms` : `${+(ms / 1000).toFixed(1)}s`;
}
const fmtPct = (v: number) => `${+v.toFixed(1)}%`;
// How long a rule has been above its limit: "45s", "18m", "2h 5m", "3d".
export function fmtSpan(seconds: number) {
    const s = Math.max(0, Math.floor(seconds));
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m`;
    if (s < 86400) {
        const m = Math.floor((s % 3600) / 60);
        return `${Math.floor(s / 3600)}h${m ? ` ${m}m` : ""}`;
    }
    return `${Math.floor(s / 86400)}d`;
}
const RULE_TEXT =
    /^\s*(p95|err|traffic)\s*[><]\s*(\d+(?:\.\d+)?)\s*(ms|s|%)\s*$/;
// One check result in words: "p95 2.4s > 1s for 18m", "err 0.4% ≤ 2%", "traffic 12% of baseline < 50%",
// "new error code E42". `now` is in seconds.
export function checkText(check: MonitorState["checks"][number], now: number) {
    const rule = RULE_TEXT.exec(check.rule);
    const kind = rule
        ? rule[1]
        : check.rule.trim() === "new error code"
          ? "code"
          : "";
    const value = check.value;
    const ok = check.state === "ok";
    const known =
        check.state !== "unknown" && value !== null && value !== undefined;
    if (!kind || !known) return `${check.rule}: ${check.note || "no data"}`;
    const span = !ok && check.since ? ` for ${fmtSpan(now - check.since)}` : "";
    if (kind === "code") {
        const codes = Array.isArray(value) ? value.map(String) : [];
        if (!codes.length) return "no new error code";
        const shown = codes.slice(0, 5).join(", ");
        const more = codes.length > 5 ? ` and ${codes.length - 5} more` : "";
        return `new error code ${shown}${more}${span}`;
    }
    if (typeof value !== "number") return `${check.rule}: ${check.state}`;
    const limit = Number(rule![2]) * (rule![3] === "s" ? 1000 : 1);
    if (kind === "p95")
        return `p95 ${fmtLatency(value)} ${ok ? "≤" : ">"} ${fmtLatency(limit)}${span}`;
    if (kind === "err")
        return `err ${fmtPct(value)} ${ok ? "≤" : ">"} ${fmtPct(limit)}${span}`;
    return `traffic ${fmtPct(value)} of baseline ${ok ? "≥" : "<"} ${fmtPct(limit)}${span}`;
}
export function baselineText(monitor: Monitor, state?: MonitorState) {
    const label =
        {
            "1d": "same time yesterday",
            "7d": "same time last week",
        }[monitor.baseline] || monitor.baseline;
    return typeof state?.baseline_count === "number"
        ? `${label} · ${state.baseline_count} requests`
        : label;
}
function watchGroup(state: MonitorState | undefined, now: number): WatchGroup {
    if (!state || now - state.checked_at > STALE_SECONDS) return "nodata";
    return (
        ({ breached: "breaching", pending: "pending", ok: "ok" } as const)[
            state.state as "ok"
        ] ?? "nodata"
    );
}
function operationLabel(
    key: string,
    sources: Source[],
    source = "",
): { title: string; service: string; method: string; route: string } {
    const parts = splitOperation(
        key,
        sources.find((s) => s.name === source),
    );
    return {
        title: [parts.method, parts.route].filter(Boolean).join(" "),
        service: parts.service,
        method: parts.method,
        route: parts.route,
    };
}
// The monitors changes that pending proposals hold, as rows to approve or reject one proposal at a
// time. Proposals hold the whole list, so only what differs from the active monitors is listed.
export function monitorProposals(data: {
    workloads: Source[];
    monitors: Monitor[];
    proposals: Proposal[];
}): MonitorProposal[] {
    return data.proposals
        .filter((p) => p.kind === "monitors" && p.status === "pending")
        .map((proposal) => {
            const view = proposalView(proposal, data);
            const row = (
                change: ProposedMonitorRow["change"],
                monitor: Monitor,
                reason = "",
            ): ProposedMonitorRow => ({
                change,
                monitor,
                reason,
                ...(({ title, service }) => ({ title, service }))(
                    operationLabel(
                        monitor.operation,
                        data.workloads,
                        monitor.source,
                    ),
                ),
            });
            const changed = (c: "new" | "changed") =>
                view.monitors
                    .filter((m) => m.change === c)
                    .map((m) => row(c, m.monitor, m.reason));
            return {
                proposal,
                reason: view.reason,
                rows: [
                    ...changed("new"),
                    ...changed("changed"),
                    ...view.removedMonitors.map((m) => row("removed", m)),
                ],
            };
        });
}
// The operations a pending proposal would stop watching
export function removingOperations(proposals: MonitorProposal[]) {
    return new Set(
        proposals.flatMap((p) =>
            p.rows
                .filter((r) => r.change === "removed")
                .map((r) => r.monitor.operation),
        ),
    );
}
// A monitor belongs to an operation row when the keys are equal and the sources agree; a monitor
// resolved from matching logs has no source and matches whichever source lists the key.
export function watches(monitor: Monitor, key: string, source = "") {
    return (
        monitor.operation === key &&
        (!monitor.source || !source || monitor.source === source)
    );
}
// Whether a pending proposal would stop watching this operation
export function isRemoving(
    proposals: MonitorProposal[],
    key: string,
    source = "",
) {
    return proposals.some((p) =>
        p.rows.some(
            (r) => r.change === "removed" && watches(r.monitor, key, source),
        ),
    );
}
// The newest pending proposal that adds or changes the monitor of an operation. `alone` is true when
// it touches no other operation, so replacing it with a new proposal loses nothing.
export interface PendingEdit {
    proposal: Proposal;
    row: ProposedMonitorRow;
    alone: boolean;
}
export function pendingEdit(
    proposals: MonitorProposal[],
    key: string,
    source = "",
): PendingEdit | undefined {
    const found = proposals
        .flatMap((p) =>
            p.rows
                .filter(
                    (r) =>
                        r.change !== "removed" &&
                        watches(r.monitor, key, source),
                )
                .map((row) => ({
                    proposal: p.proposal,
                    row,
                    alone: p.rows.every((r) => watches(r.monitor, key, source)),
                })),
        )
        .sort((a, b) => b.proposal.created - a.proposal.created);
    return found[0];
}
// The monitor the dialog starts from for an operation: what a pending proposal would make it, else
// the active monitor, else none (defaults).
export function dialogMonitor(
    monitors: Monitor[],
    proposals: MonitorProposal[],
    key: string,
    source = "",
): { monitor?: Monitor; active?: Monitor; pending?: PendingEdit } {
    const active = monitors.find((m) => watches(m, key, source)),
        pending = pendingEdit(proposals, key, source);
    return { monitor: pending?.row.monitor ?? active, active, pending };
}
export type PinState = "on" | "pending" | "off";
// What the pin of an operation row shows: watched by an active monitor, proposed but not yet
// approved, or not watched. `removal` and `edit` mark an active monitor whose removal or change
// waits for approval.
export function pinState(
    monitors: Monitor[],
    proposals: MonitorProposal[],
    key: string,
    source = "",
): { state: PinState; removal: boolean; edit: boolean; text: string } {
    const none = { removal: false, edit: false };
    if (monitors.some((m) => watches(m, key, source))) {
        const removal = isRemoving(proposals, key, source),
            edit = !removal && !!pendingEdit(proposals, key, source);
        return {
            state: "on",
            removal,
            edit,
            text: removal
                ? "Monitored, removal waiting for approval: edit monitor"
                : edit
                  ? "Monitored, edit waiting for approval: edit monitor"
                  : "Monitored: edit monitor",
        };
    }
    return pendingEdit(proposals, key, source)
        ? {
              state: "pending",
              ...none,
              text: "Monitor waiting for approval: edit the proposal",
          }
        : { state: "off", ...none, text: "Not monitored: add monitor" };
}
// The p95 an operation shows in the breakdown, for the source it is read from (any source when none is given)
export function operationP95(
    answer: OperationAnswer | null,
    key: string,
    source = "",
) {
    return answer?.sources
        .filter((s) => !source || s.source === source)
        .flatMap((s) => s.rows)
        .find((r) => r.key === key)?.latency_ms?.p95;
}
// True when the named source maps no latency field, so a p95 rule cannot be judged there. A source that is not
// named (resolved from the logs) or not listed is not known to lack one.
export function lacksLatency(sources: Source[], name: string) {
    const source = sources.find((s) => s.name === name);
    return !!source && !source.fields.latency;
}
// What the backtest of a monitor answers (POST /api/operations/backtest): the periods it would have fired, from the
// check that fired it (`start`, ms) and for how long (`duration_s`), the first `fired.length` of `fired_count`.
export interface BacktestPeriod {
    start: number;
    duration_s: number;
    // Still firing at the newest check
    ongoing?: boolean;
}
export interface Backtest {
    windows: number;
    window_s: number;
    // The instance's time zone (an IANA name)
    timezone?: string;
    fired: BacktestPeriod[];
    fired_count: number;
    still_firing?: boolean;
    // Windows without a single request
    no_data_windows: number;
    // Rules the source cannot answer, left out of the test
    skipped: { rule: string; reason: string }[];
}
export function loadBacktest(instance: string, body: Record<string, unknown>) {
    return api<Backtest>("/api/operations/backtest", "POST", {
        ...body,
        instance,
    });
}
// The preview line of the monitor dialog: "would have fired 2 times (09:40 for 18m, yesterday 13:05 for 31m)" or
// "would not have fired", notes on what the test could not judge, and `basis`, how far to trust the times. Times are
// in the instance's time zone when the answer names a usable one, else in the browser's; `now` is in ms.
export function backtestSummary(
    result: Backtest,
    now = Date.now(),
): { fired: boolean; text: string; notes: string[]; basis: string } {
    let timeZone: string | undefined = result.timezone;
    try {
        if (timeZone) new Intl.DateTimeFormat("en-GB", { timeZone });
        else timeZone = undefined;
    } catch {
        timeZone = undefined;
    }
    const day = (ms: number) =>
        new Date(ms).toLocaleDateString("en-CA", { timeZone });
    const clock = (ms: number) =>
        new Date(ms).toLocaleTimeString("en-GB", {
            timeZone,
            hour: "2-digit",
            minute: "2-digit",
        });
    const periods = result.fired.map(
        (p) =>
            `${day(p.start) === day(now) ? "" : "yesterday "}${clock(p.start)} for ${fmtSpan(p.duration_s)}${p.ongoing ? ", still firing" : ""}`,
    );
    const more = result.fired_count - result.fired.length;
    const unlisted =
        more > 0
            ? `, and ${more} more${result.still_firing ? ", the last still firing" : ""}`
            : "";
    const notes = result.skipped.map(
        (s) => `${s.rule} was not tested: ${s.reason}.`,
    );
    if (result.no_data_windows)
        notes.push(
            `${result.no_data_windows} of ${result.windows} ${fmtSpan(result.window_s)} windows had no requests.`,
        );
    return {
        fired: result.fired_count > 0,
        text: result.fired_count
            ? `would have fired ${result.fired_count} ${result.fired_count === 1 ? "time" : "times"} (${periods.join(", ")}${unlisted})`
            : "would not have fired",
        notes,
        basis: `Windows are ${fmtSpan(result.window_s)} on the clock, so a live check may differ slightly. A time is when it would have fired, after the monitor's "for" delay; a duration counts the checks that fired. Times are in ${timeZone ? `${timeZone} time` : "your browser's time zone"}.`,
    };
}
// One row per active monitor, breaching first, then no data, then ok; `now` is in seconds.
export function watchRows(
    data: {
        workloads: Source[];
        monitors: Monitor[];
        states: MonitorState[];
        proposals: Proposal[];
    },
    now: number,
    proposals: MonitorProposal[] = monitorProposals(data),
): WatchRow[] {
    const removing = removingOperations(proposals);
    return data.monitors
        .map((monitor): WatchRow => {
            const state = data.states.find(
                (s) => s.operation === monitor.operation,
            );
            const group = watchGroup(state, now);
            // Checks older than the stale limit say nothing about now
            const checks =
                state && now - state.checked_at <= STALE_SECONDS
                    ? state.checks
                    : [];
            const failing = checks.filter((c) => c.state !== "ok");
            return {
                monitor,
                group,
                ...operationLabel(
                    monitor.operation,
                    data.workloads,
                    monitor.source,
                ),
                rules: monitor.rules.map((text) => ({
                    text,
                    hit: checks.some(
                        (c) =>
                            c.rule === text &&
                            (c.state === "breached" || c.state === "pending"),
                    ),
                })),
                findings: !state
                    ? ["awaiting the first check"]
                    : group === "nodata" &&
                        now - state.checked_at > STALE_SECONDS
                      ? ["the last check is stale; the checker may be stopped"]
                      : failing.map((c) => checkText(c, now)),
                baseline: baselineText(monitor, state),
                checkedAt: state?.checked_at ?? null,
                removal: removing.has(monitor.operation),
            };
        })
        .sort(
            (a, b) =>
                WATCH_ORDER.indexOf(a.group) - WATCH_ORDER.indexOf(b.group) ||
                a.monitor.operation.localeCompare(b.monitor.operation),
        );
}
export function watchStatus(rows: WatchRow[]): WatchStatus {
    const count = (g: WatchGroup) => rows.filter((r) => r.group === g).length;
    const times = rows.flatMap((r) =>
        r.checkedAt === null ? [] : [r.checkedAt],
    );
    return {
        breaching: count("breaching"),
        pending: count("pending"),
        ok: count("ok"),
        noData: count("nodata"),
        lastCheck: times.length ? Math.max(...times) : null,
    };
}
// The monitor numbers of the overview card over the environments it covers: monitors by how their last check
// reads, and what pending proposals would add (`proposed`) or edit and remove (`changes`)
export function monitorOverview(
    data: {
        workloads: Source[];
        monitors: Monitor[];
        states: MonitorState[];
        proposals: Proposal[];
    }[],
    now: number,
) {
    const total = {
        breaching: 0,
        pending: 0,
        ok: 0,
        noData: 0,
        proposed: 0,
        changes: 0,
    };
    for (const d of data) {
        const proposals = monitorProposals(d),
            status = watchStatus(watchRows(d, now, proposals));
        total.breaching += status.breaching;
        total.pending += status.pending;
        total.ok += status.ok;
        total.noData += status.noData;
        for (const row of proposals.flatMap((p) => p.rows))
            total[row.change === "new" ? "proposed" : "changes"]++;
    }
    return total;
}
// The line under the number of the Monitors card; `proposed` counts new monitors, `changes` edits and removals
export function monitorOverviewText(m: ReturnType<typeof monitorOverview>) {
    return [
        ...(m.pending ? [`${m.pending} breach pending`] : []),
        `${m.ok} ok`,
        `${m.noData} no data`,
        ...(m.proposed || !m.changes ? [`${m.proposed} proposed`] : []),
        ...(m.changes
            ? [
                  `${m.changes} ${m.changes === 1 ? "change" : "changes"} proposed`,
              ]
            : []),
    ].join(" · ");
}
// What the detail page of a monitor's operation is opened with; null when the key cannot be read as a route
export function monitorTarget(
    monitor: Monitor,
    sources: Source[],
): {
    service: string;
    method: string;
    operation: string;
    source: string;
} | null {
    const { service, method, route } = operationLabel(
        monitor.operation,
        sources,
        monitor.source,
    );
    return route
        ? { service, method, operation: route, source: monitor.source }
        : null;
}

// The monitor dialog: one row per rule type, each a checkbox and a number as text so it can be edited.
export interface RuleField {
    on: boolean;
    value: string;
}
export interface MonitorForm {
    p95: RuleField;
    err: RuleField;
    traffic: RuleField;
    newCode: boolean;
    // Minutes a rule must stay above its limit
    minutes: string;
    // The stored window when the form cannot show it as minutes; it is sent back unchanged until
    // minutes are typed
    keepWindow: string;
    baseline: "1d" | "7d";
}
// A p95 limit a little above what the operation does now: 1.5 times, rounded to 100ms, at least 100ms.
export function suggestP95(p95: number | null | undefined) {
    return p95 ? Math.max(100, Math.round((p95 * 1.5) / 100) * 100) : 1000;
}
// "10m" -> "10", "1h30m" -> "90"; empty when the window is not a whole number of minutes from 1 to
// 1440 written as plain parts ("45s", "2 hours", "90" and "2d" are not)
function durationMinutes(text: string) {
    const parts = [...text.matchAll(/(\d+)\s*([smhd])/g)];
    if (
        !parts.length ||
        parts
            .map((m) => m[0])
            .join("")
            .replace(/\s/g, "") !== text.replace(/\s/g, "")
    )
        return "";
    const seconds = parts.reduce(
        (sum, m) =>
            sum +
            Number(m[1]) * { s: 1, m: 60, h: 3600, d: 86400 }[m[2] as "s"],
        0,
    );
    return seconds % 60 || seconds < 60 || seconds > 86400
        ? ""
        : String(seconds / 60);
}
// The form for an operation: the stored rules of its monitor, or the defaults for a new one.
// `p95` is the current p95 of the operation, used to suggest a limit.
// `latency` is false for a source that maps no latency field: a new monitor does not start with p95 there.
export function monitorForm(
    monitor?: Monitor,
    p95?: number | null,
    latency = true,
): MonitorForm {
    const form: MonitorForm = {
        p95: { on: !monitor && latency, value: String(suggestP95(p95)) },
        err: { on: !monitor, value: "2" },
        traffic: { on: false, value: "50" },
        newCode: false,
        minutes: "10",
        keepWindow: "",
        baseline: "1d",
    };
    if (!monitor) return form;
    for (const text of monitor.rules) {
        if (text.trim() === "new error code") form.newCode = true;
        const m = RULE_TEXT.exec(text);
        if (!m) continue;
        const kind = m[1] as "p95" | "err" | "traffic";
        const value = Number(m[2]) * (m[3] === "s" ? 1000 : 1);
        form[kind] = { on: true, value: String(+value.toFixed(3)) };
    }
    const minutes = durationMinutes(monitor.for);
    if (minutes) form.minutes = minutes;
    else form.keepWindow = monitor.for;
    if (monitor.baseline === "7d") form.baseline = "7d";
    return form;
}
const parsedNumber = (field: RuleField) =>
    /^\s*\d+(?:\.\d+)?\s*$/.test(field.value) ? Number(field.value) : NaN;
// The rule strings the server accepts for a form, or what is wrong with it.
export function formRules(form: MonitorForm): {
    rules: string[];
    window: string;
    error: string;
} {
    const rules: string[] = [];
    const p95 = parsedNumber(form.p95),
        err = parsedNumber(form.err),
        traffic = parsedNumber(form.traffic);
    let error = "";
    if (form.p95.on) {
        if (p95 > 0) rules.push(`p95 > ${p95}ms`);
        else error = "p95 needs a limit above 0 ms.";
    }
    if (form.err.on) {
        if (err > 0 && err <= 100) rules.push(`err > ${err}%`);
        else error ||= "The error rate needs a limit from 0 to 100 %.";
    }
    if (form.traffic.on) {
        if (traffic > 0 && traffic <= 100) rules.push(`traffic < ${traffic}%`);
        else error ||= "Traffic needs a limit from 0 to 100 % of baseline.";
    }
    if (form.newCode) rules.push("new error code");
    const minutes = /^\s*\d+\s*$/.test(form.minutes) ? Number(form.minutes) : 0;
    if (!error && !rules.length) error = "Choose at least one rule.";
    if (!error && !form.keepWindow && (minutes < 1 || minutes > 1440))
        error = "The window must be from 1 to 1440 minutes.";
    return {
        rules,
        window: form.keepWindow || `${minutes}m`,
        error,
    };
}

export interface OperationChoice {
    key: string;
    source: string;
    // "METHOD /route"
    title: string;
    p95: number | null;
}
export interface ServiceChoices {
    service: string;
    operations: OperationChoice[];
}
// The operations of a breakdown, grouped by service, for the monitor dialog. `current` is added when
// the breakdown does not list it (a monitored operation with no traffic in the window).
export function operationChoices(
    answer: OperationAnswer | null,
    sources: Source[],
    current?: { operation: string; source: string },
): ServiceChoices[] {
    const groups = new Map<string, OperationChoice[]>();
    const add = (key: string, source: string, p95: number | null) => {
        const parts = splitOperation(
            key,
            sources.find((s) => s.name === source),
        );
        const list = groups.get(parts.service) ?? [];
        if (!list.some((o) => o.key === key))
            list.push({
                key,
                source,
                title: [parts.method, parts.route].filter(Boolean).join(" "),
                p95,
            });
        groups.set(parts.service, list);
    };
    for (const part of answer?.sources ?? [])
        for (const row of part.rows)
            add(row.key, part.source, row.latency_ms?.p95 ?? null);
    if (current?.operation) add(current.operation, current.source, null);
    return [...groups]
        .map(([service, operations]) => ({
            service,
            operations: operations.sort((a, b) =>
                a.title.localeCompare(b.title),
            ),
        }))
        .sort((a, b) => a.service.localeCompare(b.service));
}

// The operations table of a service: one line per operation and source, busiest first unless sorted otherwise
export type OperationSort = "" | "rpm" | "err" | "p95";
export interface OperationLine {
    source: string;
    kind: string;
    row: OperationRow;
}
export function operationLines(
    answer: OperationAnswer | null,
): OperationLine[] {
    return (answer?.sources ?? []).flatMap((part) =>
        part.rows.map((row) => ({ source: part.source, kind: part.kind, row })),
    );
}
export { windowMinutes };
// "last hour", "last 15 minutes", "last 7 days" for a window such as "1h", "15m" or "7d"
export function windowName(range: string) {
    const match = /^(\d+)([mhd])$/.exec(range);
    if (!match) return `last ${range}`;
    const [n, unit] = [Number(match[1]), match[2]],
        word = { m: "minute", h: "hour", d: "day" }[unit as "m" | "h" | "d"];
    return n === 1 ? `last ${word}` : `last ${n} ${word}s`;
}
// The trend of an operation answer: from the first source that has one
export function operationTrend(answer: OperationAnswer | null) {
    return answer?.sources.find((part) => part.trend)?.trend ?? null;
}
export const trendHeading = (trend: TrendMeta) => `vs ${trend.against}`;
// A change of the requests is worth showing when it is more than chance and half or more
export const TREND_MIN_CHANGE = 50;
export function trendMeaningful(trend: RowTrend | null | undefined) {
    if (!trend || trend.change_pct == null) return false;
    return trend.significant && Math.abs(trend.change_pct) >= TREND_MIN_CHANGE;
}
// The change column of a row: its text, a tone, and what it compares. A change not worth showing reads "–";
// the title always gives the counts. `capped`: the earlier window was counted over the busiest routes only, so a row
// without earlier requests may just have been below the cut ("—", unknown, never "new") and a change is approximate.
export function trendChange(
    trend: RowTrend | null | undefined,
    count: number,
    against: string,
    capped = false,
) {
    if (!trend || (!count && !trend.before))
        return { text: "—", tone: "", title: "" };
    const title = `${trend.before} requests ${against === "yesterday" ? "in the same window yesterday" : "in the window before"}, ${count} now`,
        pct = trend.change_pct,
        note = capped
            ? "; the earlier window was counted over the busiest routes only, so this is approximate"
            : "";
    if (pct == null) {
        if (capped)
            return {
                text: "—",
                tone: "",
                title: "Not among the busiest routes of the earlier window, so the change is unknown",
            };
        return {
            text: trend.significant ? "new" : "–",
            tone: "",
            title,
        };
    }
    if (!trendMeaningful(trend))
        return { text: "–", tone: "", title: `${title}${note}` };
    return {
        text: `${pct > 0 ? "+" : ""}${Math.round(pct)}%`,
        tone: "warn",
        title: `${title}${note}`,
    };
}
export function requestsPerMinute(count: number, range: string) {
    const minutes = windowMinutes(range);
    return minutes ? count / minutes : null;
}
export function fmtRate(rate: number | null) {
    return rate == null
        ? "—"
        : rate >= 100
          ? String(Math.round(rate))
          : rate >= 10
            ? rate.toFixed(1)
            : rate === 0
              ? "0"
              : rate < 0.01
                ? "<0.01"
                : rate.toFixed(2);
}
// Colour of an error percentage and of a p95 in milliseconds: "bad", "warn" or none
export const errorTone = (pct?: number | null) =>
    pct == null ? "" : pct >= 2 ? "bad" : pct >= 1 ? "warn" : "";
export const p95Tone = (ms?: number | null) =>
    ms == null ? "" : ms >= 1000 ? "bad" : ms >= 500 ? "warn" : "";
// Largest first; a line without the value goes last, ties keep the busiest first
export function sortOperations(lines: OperationLine[], sort: OperationSort) {
    const value = ({ row }: OperationLine) =>
        sort === "err"
            ? row.error_pct
            : sort === "p95"
              ? row.latency_ms?.p95
              : row.count;
    return [...lines].sort((a, b) => {
        const x = value(a),
            y = value(b);
        if (x == null || y == null) {
            if (x != null || y != null) return x == null ? 1 : -1;
        } else if (x !== y) return y - x;
        return b.row.count - a.row.count || a.row.key.localeCompare(b.row.key);
    });
}
// The route without the name of its service: "/orders/{id}" of service "orders" reads "/{id}". A route that starts
// with another name is kept whole, and so is one that is only the service's name ("/orders" reads "/").
export function routeWithin(service: string, route: string) {
    const match = /^\/([^/]+)(\/.*)?$/.exec(route);
    return service && match && match[1] === service ? match[2] || "/" : route;
}
// The failure classes the rows report: "technical" first, the others by name
export function errorClasses(lines: OperationLine[]) {
    const names = lines.flatMap(({ row }) =>
        Object.keys(row.error_pct_by_class ?? {}),
    );
    const rank = (name: string) => (name === "technical" ? 0 : 1);
    return [...new Set(names)].sort(
        (a, b) => rank(a) - rank(b) || a.localeCompare(b),
    );
}
// "technical" reads "Technical", the heading of its column
export const classHeading = (name: string) =>
    name.charAt(0).toUpperCase() + name.slice(1);
// The share of failed requests in percent, from raw counts: a line adds its errors, or those of one class.
// Null when no line reports the figure. Percentages of lines are never averaged.
export function failureShare(lines: OperationLine[], failureClass?: string) {
    let failed = 0,
        total = 0,
        reported = false;
    for (const { row } of lines) {
        const errors =
            failureClass === undefined
                ? row.errors
                : row.errors_by_class?.[failureClass];
        if (errors == null) continue;
        reported = true;
        failed += errors;
        total += row.count;
    }
    return reported && total
        ? Math.round((10000 * failed) / total) / 100
        : null;
}
export interface OperationGroup {
    key: string;
    source: string;
    service: string;
    // Sorted as the table shows them
    lines: OperationLine[];
    count: number;
    errorPct: number | null;
    errorPctByClass: Record<string, number | null>;
    // The slowest row's p95: percentiles of rows cannot be combined into the service's
    p95: number | null;
}
// The rows of each service of each source. A group's figures come from its rows' raw counts. The groups come busiest
// first unless sorted otherwise, the same way the rows do.
export function operationGroups(
    lines: OperationLine[],
    sort: OperationSort,
    classes: string[],
): OperationGroup[] {
    const byKey = new Map<string, OperationLine[]>();
    for (const line of lines) {
        const key = `${line.source}\n${line.row.service}`;
        byKey.set(key, [...(byKey.get(key) ?? []), line]);
    }
    const groups = [...byKey].map(([key, own]): OperationGroup => {
        const p95s = own.flatMap(({ row }) =>
            row.latency_ms?.p95 == null ? [] : [row.latency_ms.p95],
        );
        return {
            key,
            source: own[0].source,
            service: own[0].row.service,
            lines: sortOperations(own, sort),
            count: own.reduce((n, { row }) => n + row.count, 0),
            errorPct: failureShare(own),
            errorPctByClass: Object.fromEntries(
                classes.map((c) => [c, failureShare(own, c)]),
            ),
            p95: p95s.length ? Math.max(...p95s) : null,
        };
    });
    const value = (g: OperationGroup) =>
        sort === "err" ? g.errorPct : sort === "p95" ? g.p95 : g.count;
    return groups.sort((a, b) => {
        const x = value(a),
            y = value(b);
        if (x == null || y == null) {
            if (x != null || y != null) return x == null ? 1 : -1;
        } else if (x !== y) return y - x;
        return (
            a.service.localeCompare(b.service) ||
            a.source.localeCompare(b.source)
        );
    });
}
export interface OperationFilter {
    text: string;
    method: string;
    service: string;
}
export const NO_OPERATION_FILTER: OperationFilter = {
    text: "",
    method: "",
    service: "",
};
// The lines whose method and route hold the filter's text, with its method and service when picked. Case is ignored
// for the text and the method; an empty filter keeps every line.
export function filterOperations(
    lines: OperationLine[],
    filter: OperationFilter,
) {
    const text = filter.text.trim().toLowerCase(),
        method = filter.method.toUpperCase();
    return lines.filter(
        ({ row }) =>
            (!text ||
                `${row.method} ${row.operation}`
                    .toLowerCase()
                    .includes(text)) &&
            (!method || (row.method || "").toUpperCase() === method) &&
            (!filter.service || row.service === filter.service),
    );
}
// The methods and services the lines carry, sorted, for the choices of the filter
export const operationMethods = (lines: OperationLine[]) =>
    [...new Set(lines.map(({ row }) => row.method).filter(Boolean))].sort();
export const operationServices = (lines: OperationLine[]) =>
    [...new Set(lines.map(({ row }) => row.service).filter(Boolean))].sort();
// The overview lists only operations with enough requests to say something: at least 5, and at least 1% of the
// busiest row's, so one failed request or one slow outlier does not lead a card
export const OVERVIEW_MIN_REQUESTS = 5;
export const OVERVIEW_MIN_SHARE = 0.01;
export function overviewFloor(lines: OperationLine[]) {
    return Math.max(
        OVERVIEW_MIN_REQUESTS,
        OVERVIEW_MIN_SHARE * Math.max(0, ...lines.map((l) => l.row.count)),
    );
}
const overviewCandidates = (lines: OperationLine[]) => {
    const floor = overviewFloor(lines);
    return lines.filter((l) => l.row.operation && l.row.count >= floor);
};
// The operations with a p95, slowest first, for the overview card
export function slowestOperations(lines: OperationLine[], limit = 4) {
    return sortOperations(
        overviewCandidates(lines).filter((l) => l.row.latency_ms?.p95 != null),
        "p95",
    ).slice(0, limit);
}
// The operations that report errors, the largest share first; operations without any error are left out
export function mostErrorOperations(lines: OperationLine[], limit = 4) {
    return sortOperations(
        overviewCandidates(lines).filter((l) => (l.row.error_pct ?? 0) > 0),
        "err",
    ).slice(0, limit);
}
// "950 req", "1.2k req", "34k req", "1.5M req"
export function fmtRequests(count: number) {
    const unit = (value: number, suffix: string) =>
        `${value < 10 ? value.toFixed(1).replace(/\.0$/, "") : Math.round(value)}${suffix} req`;
    return count < 1000
        ? `${count} req`
        : count < 1_000_000
          ? unit(count / 1000, "k")
          : unit(count / 1_000_000, "M");
}
// Names that occur more than once among the lines (the same operation read from two sources)
export function repeatedNames(lines: OperationLine[]) {
    const seen = new Set<string>(),
        repeated = new Set<string>();
    for (const line of lines) {
        const name = operationName(line);
        if (seen.has(name)) repeated.add(name);
        seen.add(name);
    }
    return repeated;
}
// An error share as the overview card writes it: "3.2%", and "<0.1%" for a smaller one
export const fmtErrorPct = (pct: number) =>
    pct < 0.1 ? "<0.1%" : `${pct.toFixed(1)}%`;
// "service METHOD /route" of an operation line
export const operationName = ({ row }: OperationLine) =>
    [row.service, row.method, row.operation].filter(Boolean).join(" ");
export interface SourceSummary {
    source: string;
    rpm: number | null;
    errorPct: number | null;
}
export interface OperationSummary {
    // One entry per source: sources may log the same requests, so there is no total across them
    sources: SourceSummary[];
    // The slowest line and the source it comes from (percentiles of different sources cannot be combined)
    p95: { value: number; source: string } | null;
    // Distinct method and route over all sources
    operations: number;
}
export function operationSummary(
    lines: OperationLine[],
    range: string,
): OperationSummary {
    const sources = [...new Set(lines.map((l) => l.source))].map((source) => {
        const own = lines.filter((l) => l.source === source);
        // The error share counts only lines that report errors
        const counted = own.filter(({ row }) => row.errors != null);
        const total = counted.reduce((n, { row }) => n + row.count, 0);
        const errors = counted.reduce((n, { row }) => n + row.errors!, 0);
        return {
            source,
            rpm: requestsPerMinute(
                own.reduce((n, { row }) => n + row.count, 0),
                range,
            ),
            errorPct: total ? Math.round((10000 * errors) / total) / 100 : null,
        };
    });
    let p95: OperationSummary["p95"] = null;
    for (const { source, row } of lines) {
        const value = row.latency_ms?.p95;
        if (value != null && (!p95 || value > p95.value))
            p95 = { value, source };
    }
    return {
        sources,
        p95,
        operations: new Set(
            lines.map((l) => `${l.row.method || ""} ${l.row.operation}`),
        ).size,
    };
}
// The active monitor of an operation and how its last check reads; null when none watches it
export function monitorGroup(
    data: { monitors: Monitor[]; states: MonitorState[] },
    key: string,
    source: string,
    now: number,
): {
    monitor: Monitor;
    state?: MonitorState;
    group: WatchGroup;
    label: string;
} | null {
    const monitor = data.monitors.find((m) => watches(m, key, source));
    if (!monitor) return null;
    const state = data.states.find((s) => s.operation === monitor.operation);
    return {
        monitor,
        state,
        group: watchGroup(state, now),
        label: monitorStateLabel(state),
    };
}
// The p95 limit of a monitor in milliseconds (the lowest when it has several p95 rules); null without one
export function p95Limit(monitor: Monitor) {
    const limits = monitor.rules.flatMap((rule) => {
        const m = RULE_TEXT.exec(rule);
        return m && m[1] === "p95" && m[3] !== "%"
            ? [Number(m[2]) * (m[3] === "s" ? 1000 : 1)]
            : [];
    });
    return limits.length ? Math.min(...limits) : null;
}
// When the rules of a monitor started failing, in epoch milliseconds: the earliest failing check that says
// since when. null while nothing fails or no check says.
export function breachStart(state: MonitorState | undefined) {
    const since = (state?.checks ?? [])
        .filter((c) => c.state !== "ok" && c.state !== "unknown" && c.since)
        .map((c) => c.since! * 1000);
    return since.length ? Math.min(...since) : null;
}
const CHART = {
    width: 640,
    height: 200,
    bars: 56,
    left: 44,
    right: 12,
    top: 12,
    bottom: 24,
};
export interface ChartPoint {
    x: number;
    bucket: SeriesBucket;
}
export interface SeriesChart {
    width: number;
    height: number;
    barsHeight: number;
    lines: { key: "p50" | "p95" | "p99"; d: string }[];
    yTicks: { y: number; label: string }[];
    xTicks: { x: number; label: string }[];
    limit: { y: number; label: string } | null;
    band: { x: number; width: number } | null;
    points: ChartPoint[];
    bars: { x: number; width: number; count: number; errors: number }[];
    // Requests of the busiest bucket: the height of the tallest bar
    barMax: number;
}
// The smallest scale at or above the largest value (with a little room) whose thirds are round numbers
function niceMax(peak: number) {
    if (peak <= 0) return 1;
    const base = 10 ** Math.floor(Math.log10(peak));
    for (const scale of [base / 10, base])
        for (const m of [3, 6, 9, 15, 30])
            if (m * scale >= peak * 1.05) return m * scale;
    return 30 * base;
}
// One segment of a polyline per run of consecutive buckets with a value; a lone bucket becomes a dot
// (a zero-length stroke with round caps).
function polyline(runs: [number, number][][]) {
    return runs
        .map((run) =>
            run.length === 1
                ? `M${run[0][0].toFixed(1)},${run[0][1].toFixed(1)}h0.01`
                : run
                      .map(
                          ([x, y], i) =>
                              `${i ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)}`,
                      )
                      .join(""),
        )
        .join("");
}
// Geometry of the latency lines, the monitor limit, the breach band and the traffic bars of one operation.
// Buckets absent from the answer had no requests: lines break there. `label` formats a time in epoch
// milliseconds for the axis (the zone is the caller's business); `breachFrom` is epoch ms.
export function seriesChart(
    buckets: SeriesBucket[],
    opts: {
        intervalS: number;
        limit: number | null;
        breachFrom: number | null;
        label: (t: number) => string;
    },
): SeriesChart {
    const { width, height, left, right, top, bottom } = CHART;
    const step = opts.intervalS * 1000;
    const sorted = [...buckets].sort((a, b) => a.t - b.t);
    const t0 = sorted.length ? sorted[0].t : 0;
    const t1 = (sorted.length ? sorted[sorted.length - 1].t : 0) + step;
    const x = (t: number) =>
        left + ((t - t0) / (t1 - t0)) * (width - left - right);
    const peak = Math.max(
        0,
        opts.limit ?? 0,
        ...sorted.map((b) => b.latency_ms?.p99 ?? b.latency_ms?.p95 ?? 0),
    );
    const max = niceMax(peak);
    const y = (v: number) =>
        height - bottom - (v / max) * (height - top - bottom);
    const points = sorted.map((bucket) => ({
        x: x(bucket.t + step / 2),
        bucket,
    }));
    const lines = (["p50", "p95", "p99"] as const).map((key) => {
        const runs: [number, number][][] = [];
        let last: SeriesBucket | null = null;
        for (const { x: px, bucket } of points) {
            const v = bucket.latency_ms?.[key];
            if (v == null) {
                last = null;
                continue;
            }
            if (last && bucket.t - last.t === step)
                runs[runs.length - 1].push([px, y(v)]);
            else runs.push([[px, y(v)]]);
            last = bucket;
        }
        return { key, d: polyline(runs) };
    });
    let band: SeriesChart["band"] = null;
    if (opts.breachFrom != null && sorted.length && opts.breachFrom < t1) {
        const from = Math.max(left, x(opts.breachFrom));
        band = { x: from, width: width - right - from };
    }
    const barMax = Math.max(1, ...sorted.map((b) => b.count));
    const slot = ((width - left - right) * step) / (t1 - t0);
    return {
        width,
        height,
        barsHeight: CHART.bars,
        lines: lines.filter((l) => l.d),
        yTicks: [0, 1, 2, 3].map((k) => ({
            y: y((max * k) / 3),
            label: fmtLatency((max * k) / 3),
        })),
        xTicks: sorted.length
            ? [0, 1, 2, 3, 4].map((k) => ({
                  x: left + (k / 4) * (width - left - right),
                  label: opts.label(t0 + (k / 4) * (t1 - t0)),
              }))
            : [],
        limit:
            opts.limit == null
                ? null
                : {
                      y: y(opts.limit),
                      label: `monitor p95 > ${fmtLatency(opts.limit)}`,
                  },
        band,
        points,
        bars: sorted.map((b) => ({
            x: x(b.t) + 0.5,
            width: Math.max(1, slot - 1),
            count: b.count,
            errors: b.errors ?? 0,
        })),
        barMax,
    };
}
// The time format of the x-axis ticks of a series: a date joins the time once the window spans more than a day
export function axisPattern(buckets: SeriesBucket[], intervalS: number) {
    if (!buckets.length) return "HH:mm";
    const ts = buckets.map((b) => b.t);
    const span = Math.max(...ts) + intervalS * 1000 - Math.min(...ts);
    return span > 86_400_000 ? "D MMM HH:mm" : "HH:mm";
}
// A share of a total for a legend: "91.8%", "<0.1%" for a rare class, "0%" for none
export function fmtShare(count: number, total: number) {
    if (!count || !total) return "0%";
    const pct = (100 * count) / total;
    if (pct < 0.1) return "<0.1%";
    return `${pct >= 99.95 ? 100 : Number(pct.toFixed(1))}%`;
}
export const STATUS_CLASSES = ["2xx", "3xx", "4xx", "5xx", "other"] as const;
// The classes of the status bar that had requests, with the width of each in percent of all requests
export function statusSegments(mix: StatusMix | null | undefined) {
    const total = mix ? STATUS_CLASSES.reduce((n, k) => n + mix[k], 0) : 0;
    return STATUS_CLASSES.filter((k) => mix?.[k]).map((key) => ({
        key,
        count: mix![key],
        width: (100 * mix![key]) / total,
        share: fmtShare(mix![key], total),
    }));
}
// The point nearest to a horizontal position in chart units; undefined for an empty chart
export function nearestPoint(chart: SeriesChart, x: number) {
    return chart.points.reduce<ChartPoint | undefined>(
        (best, p) =>
            !best || Math.abs(p.x - x) < Math.abs(best.x - x) ? p : best,
        undefined,
    );
}
// The bucket an arrow, Home or End key moves the chart's readout to; undefined for any other key
export function stepPoint(
    chart: SeriesChart,
    from: number | null,
    key: string,
) {
    const at = chart.points.findIndex((p) => p.bucket.t === from);
    const last = chart.points.length - 1;
    const to = {
        ArrowLeft: at < 0 ? last : Math.max(0, at - 1),
        ArrowRight: at < 0 ? 0 : Math.min(last, at + 1),
        Home: 0,
        End: last,
    }[key];
    return to === undefined ? undefined : chart.points[to];
}
export interface FunctionBar {
    row: OperationRow;
    // Share of the slowest function's total time, 0 to 100; 0 when the row has no total
    width: number;
    // Levels below the top of the call tree
    depth: number;
    // "2.1×"; "—" when the operation's requests are unknown
    calls: string;
    hot: boolean;
}
// Calls per request as the page shows them: one decimal at most, "<0.1×" for a rare call
export function fmtCalls(value?: number | null) {
    if (value == null) return "—";
    if (value > 0 && value < 0.1) return "<0.1×";
    return `${Number(value.toFixed(1))}×`;
}
// The function rows of one source with a bar scaled to the largest total time
export function functionBars(rows: OperationRow[]): FunctionBar[] {
    const max = Math.max(0, ...rows.map((r) => r.sum_ms ?? 0));
    return rows.map((row) => ({
        row,
        width:
            max && row.sum_ms ? Math.round((1000 * row.sum_ms) / max) / 10 : 0,
        depth: row.depth ?? 0,
        calls: fmtCalls(row.calls_per_request),
        hot: !!row.hot,
    }));
}
export interface HotFunction {
    row: OperationRow;
    // Share of the operation's p95, in percent, when it is known
    share: number | null;
}
// The hot function with the largest p95; the server marks only the deepest hot functions, so this is the leaf that
// takes most of the operation's p95. Null when nothing is hot.
export function hottestFunction(
    rows: OperationRow[],
    parentP95?: number | null,
): HotFunction | null {
    let best: OperationRow | null = null;
    for (const row of rows)
        if (
            row.hot &&
            (row.latency_ms?.p95 ?? 0) > (best?.latency_ms?.p95 ?? -1)
        )
            best = row;
    if (!best) return null;
    const p95 = best.latency_ms?.p95;
    return {
        row: best,
        share:
            p95 != null && parentP95
                ? Math.round((100 * p95) / parentP95)
                : null,
    };
}
// Ctrl or ⌘ S approves only on Operation sources, and never over unsaved edits or an open dialog
export const approveShortcut = (
    e: { ctrlKey: boolean; metaKey: boolean; key: string },
    page: string,
    busy: boolean,
) =>
    (e.ctrlKey || e.metaKey) &&
    e.key.toLowerCase() === "s" &&
    page === "sources" &&
    !busy;
// Pixels a function is indented in the call tree: deeper chains stop indenting, so the name keeps room
export const treeIndent = (depth: number) => 16 * Math.min(depth, 6);
