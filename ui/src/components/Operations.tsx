import { useEffect, useRef, useState } from "preact/hooks";
import type { ComponentChildren } from "preact";
import { api, errorText } from "../api";
import {
    currentEnv,
    currentPage,
    instances,
    label,
    navigate,
    confirmation,
    dirty,
    toast,
    state,
    setEnv,
} from "../store";
import {
    type OperationAnswer,
    type Source,
    approveBlocker,
    approveShortcut,
    pendingBanner,
    operationInstance,
    operationSetupPrompt,
    operationUpdatePrompt,
    checkConfiguration,
    type ConfigCheck,
    operationPick,
    pickOperation,
    operationStatuses,
    loadOperationStatus,
    configureOperation,
    operationsRefresh,
    type MonitorProposal,
    type WatchRow,
    WATCH_LABEL,
    monitorProposals,
    showOperations,
    showOperation,
    WATCH_GLYPH,
    openMonitor,
    operationLines,
    operationTrend,
    operationSummary,
    sortOperations,
    watchRows,
    watchStatus,
    OPERATION_WINDOWS,
    windowName,
} from "../operations";
import { heavyAllowed, trendFor } from "../heavy";
import { ConfigCheckCard } from "./ConfigCheck";
import { OperationDetail } from "./OperationDetail";
import {
    OPERATION_PAGE,
    OperationStrip,
    OperationTable,
} from "./OperationTable";
import {
    AsyncButton,
    Dialog,
    Page,
    Skeleton,
    HeavyGate,
    modKey,
    timeAgo,
} from "./UI";
import { MethodText } from "./MethodText";
import { AgentPrompt } from "./AgentPrompt";
import {
    AgentReason,
    ConfigPreview,
    ProposalCard,
    decideProposal,
} from "./ProposalCard";

const MAX_OPERATIONS = 100; // the server's own cap on a breakdown

function Environment({
    value,
    change,
}: {
    value: string;
    change: (v: string) => void;
}) {
    return (
        <label class="op-env op-field">
            Environment{" "}
            <select
                value={value}
                onChange={(e) => change(e.currentTarget.value)}
            >
                {instances.value.map((e) => (
                    <option key={e.name} value={e.name}>
                        {label(e)}
                    </option>
                ))}
            </select>
        </label>
    );
}
function useStatus(page: string, instance: string) {
    const [error, setError] = useState("");
    const refresh = operationsRefresh.value;
    useEffect(() => {
        if (currentPage.value !== page || !instance || !state.value) return;
        let live = true;
        setError("");
        const load = () =>
            void loadOperationStatus(instance).catch((e) => {
                if (live) setError(errorText(e));
            });
        load();
        const timer = setInterval(load, 60_000);
        return () => {
            live = false;
            clearInterval(timer);
        };
    }, [currentPage.value, instance, !!state.value, refresh]);
    return error;
}
function OperationSetup({
    instance,
    service = "",
    range = "24h",
    update = false,
    bare = false,
    titleId,
    children,
}: {
    instance: string;
    service?: string;
    range?: string;
    // Sources are already approved: ask for a change to them
    update?: boolean;
    // Inside a dialog: no card around it
    bare?: boolean;
    titleId?: string;
    children?: ComponentChildren;
}) {
    const prompt = update
        ? operationUpdatePrompt(instance, range)
        : operationSetupPrompt(instance, service, range);
    return (
        <div class={bare ? "op-setup" : "card op-empty op-setup"}>
            <h2 id={titleId}>
                {update ? "Update" : "Set up"} operations with your agent
            </h2>
            <p>
                Copy this prompt into Claude Code, Codex, or another agent
                connected to your local Graylog MCP server.{" "}
                {update
                    ? "It will check the approved sources against the logs, ask what changed and propose only that for you to review."
                    : "It will explore the logs and propose sources for you to review."}
            </p>
            <AgentPrompt
                prompt={prompt}
                label={`Prompt for your agent${instance ? ` · ${instance}` : ""}`}
                copy={`Copy ${update ? "update" : "setup"} prompt`}
                placeholder="Choose an environment to create its prompt."
            >
                <button class="btn" onClick={() => navigate("connect")}>
                    Connect an agent
                </button>
                {children}
            </AgentPrompt>
            <p class="muted small">
                Paste the prompt, then return to Operation sources to review the
                proposal. Changes take effect after you approve them.
            </p>
        </div>
    );
}
// One source of a breakdown: its name, kind and a link to its settings, then what the caller puts inside
function SourceCard({
    part,
    children,
}: {
    part: OperationAnswer["sources"][number];
    children: ComponentChildren;
}) {
    return (
        <div class="card">
            <div class="card-head">
                <h2>{part.source}</h2>
                <span class="badge">{part.kind}</span>
                <span class="spacer" />
                <button class="btn sm" onClick={() => navigate("sources")}>
                    Source settings
                </button>
            </div>
            {children}
        </div>
    );
}
function MoreNote({
    part,
    source = false,
}: {
    part: OperationAnswer["sources"][number];
    // Name the source: the note stands among those of other sources
    source?: boolean;
}) {
    return part.more ? (
        <p class="inline-msg">
            {source && <b>{part.source} </b>}
            Showing the busiest operations.{" "}
            {part.raw_values_capped
                ? "Raw values are capped; normalized counts cover the selected values. Narrow the service or window for more coverage."
                : "Narrow the service or window to see more."}
        </p>
    ) : null;
}
export function Operations() {
    const pick = operationPick.value,
        instance = pick.instance || operationInstance(),
        range = pick.range;
    const [data, setData] = useState<OperationAnswer | null>(null),
        [error, setError] = useState(""),
        [refresh, setRefresh] = useState(0),
        [top, setTop] = useState(OPERATION_PAGE);
    const gate = `operations:${instance}`,
        allowed = heavyAllowed(gate, range);
    const listing = `${instance}\n${pick.service}\n${range}`,
        shownListing = useRef("");
    useEffect(() => setTop(OPERATION_PAGE), [listing]);
    const loadMore = (parts: OperationAnswer["sources"]) =>
        top < MAX_OPERATIONS && parts.some((p) => p.more)
            ? () => setTop(Math.min(MAX_OPERATIONS, top + OPERATION_PAGE))
            : undefined;
    const statusError = useStatus("operations", instance),
        status = operationStatuses.value[instance],
        proposals = status ? monitorProposals(status) : [];
    const lines = operationLines(data);
    const previousEnv = useRef(currentEnv.value);
    useEffect(() => {
        const previous = previousEnv.current;
        previousEnv.current = currentEnv.value;
        if (currentPage.value === "operations" && previous !== currentEnv.value)
            pickOperation({
                instance: operationInstance(),
                service: "",
                parent: "",
                method: "",
                source: "",
            });
    }, [currentEnv.value]);
    useEffect(() => {
        if (currentPage.value !== "operations" || !instance || !state.value)
            return;
        // The detail page reads its own answers; a window longer than a day waits for the reader to agree
        if (pick.parent || !allowed) return;
        let live = true;
        // More operations of the same listing replace it in place; anything else starts from a skeleton
        const next = `${listing}\n${refresh}\n${operationsRefresh.value}`;
        if (shownListing.current !== next) setData(null);
        shownListing.current = next;
        setError("");
        const params = new URLSearchParams({
            instance,
            range,
            level: "operation",
            top: String(top),
        });
        if (trendFor(range)) params.set("trend", "1");
        if (pick.service) params.set("service", pick.service);
        void api<OperationAnswer>(`/api/explorer?${params}`)
            .then((d) => {
                if (live) setData(d);
            })
            .catch((e) => {
                if (live) setError(errorText(e));
            });
        return () => {
            live = false;
        };
    }, [
        currentPage.value,
        !!state.value,
        instance,
        pick.service,
        !!pick.parent,
        range,
        refresh,
        operationsRefresh.value,
        top,
        allowed,
    ]);
    return (
        <Page
            id="operations"
            tools={
                <>
                    <Environment
                        value={instance}
                        change={(instance) =>
                            pickOperation({
                                instance,
                                service: "",
                                parent: "",
                                method: "",
                                source: "",
                            })
                        }
                    />
                    <label class="op-field">
                        Window{" "}
                        <select
                            value={range}
                            onChange={(e) =>
                                pickOperation({ range: e.currentTarget.value })
                            }
                        >
                            {OPERATION_WINDOWS.map(([value, text]) => (
                                <option value={value}>{text}</option>
                            ))}
                        </select>
                    </label>
                    <button
                        class="btn"
                        onClick={() => setRefresh((n) => n + 1)}
                    >
                        Refresh
                    </button>
                </>
            }
        >
            <nav class="op-crumbs" aria-label="Breakdown path">
                <button
                    class="btn sm"
                    title="All operations of this environment"
                    onClick={() =>
                        pickOperation({
                            instance,
                            service: "",
                            parent: "",
                            method: "",
                            source: "",
                        })
                    }
                >
                    {instance || "Environment"}
                </button>
                {pick.service && (
                    <>
                        <span>/</span>
                        <button
                            class="btn sm"
                            onClick={() =>
                                pickOperation({
                                    parent: "",
                                    method: "",
                                    source: "",
                                })
                            }
                        >
                            {pick.service}
                        </button>
                    </>
                )}
                {pick.parent && (
                    <>
                        <span>/</span>
                        <span class="mono">
                            <MethodText text={pick.method} /> {pick.parent}
                        </span>
                    </>
                )}
            </nav>
            {statusError && (
                <p role="alert" class="inline-msg bad-text">
                    Could not read the current monitors: {statusError}
                </p>
            )}
            {!instance ? (
                <p class="inline-msg">
                    Add an environment to explore operations.
                </p>
            ) : !allowed ? (
                <HeavyGate
                    what={gate}
                    range={range}
                    period={windowName(range)}
                    where={
                        pick.parent
                            ? "This operation's figures"
                            : "The operations listing"
                    }
                />
            ) : pick.parent ? (
                <OperationDetail
                    instance={instance}
                    status={status}
                    proposals={proposals}
                    refresh={refresh + operationsRefresh.value}
                />
            ) : error ? (
                <p role="alert" class="inline-msg bad-text">
                    {error}
                </p>
            ) : !data ? (
                <Skeleton />
            ) : !data.configured ? (
                <OperationSetup
                    instance={instance}
                    service={pick.service}
                    range={range}
                >
                    <button class="btn" onClick={() => navigate("sources")}>
                        Review operation sources
                    </button>
                </OperationSetup>
            ) : !data.sources.length ? (
                <p class="inline-msg">
                    No sources for this level. Function logs need a parent field
                    that joins them to the operation.
                </p>
            ) : pick.service ? (
                <div class="card">
                    <div class="card-head">
                        <h2>{pick.service}</h2>
                        <span class="spacer" />
                        <button
                            class="btn sm"
                            onClick={() => navigate("sources")}
                        >
                            Source settings
                        </button>
                    </div>
                    {!lines.length ? (
                        <p class="inline-msg">
                            No operations matched this service and window.
                        </p>
                    ) : (
                        <>
                            <OperationStrip
                                summary={operationSummary(lines, range)}
                            />
                            <OperationTable
                                lines={sortOperations(lines, pick.sort)}
                                instance={instance}
                                range={range}
                                sort={pick.sort}
                                showSource
                                trend={operationTrend(data)}
                                monitors={status?.monitors ?? []}
                                proposals={proposals}
                                scope={listing}
                                more={loadMore(data.sources)}
                            />
                        </>
                    )}
                    {data.sources.map(
                        (part) =>
                            (part.note || part.more) && (
                                <div key={part.source}>
                                    {part.note && (
                                        <p class="inline-msg">
                                            <b>{part.source}</b> {part.note}
                                        </p>
                                    )}
                                    <MoreNote part={part} source />
                                </div>
                            ),
                    )}
                </div>
            ) : (
                data.sources.map((part) => (
                    <SourceCard key={part.source} part={part}>
                        {part.note && <p class="inline-msg">{part.note}</p>}
                        {!part.rows.length ? (
                            <p class="inline-msg">
                                No operations matched this window.
                            </p>
                        ) : (
                            <OperationTable
                                lines={sortOperations(
                                    operationLines({
                                        ...data,
                                        sources: [part],
                                    }),
                                    pick.sort,
                                )}
                                instance={instance}
                                range={range}
                                sort={pick.sort}
                                showSource={false}
                                trend={part.trend ?? null}
                                monitors={status?.monitors ?? []}
                                proposals={proposals}
                                scope={`${listing}\n${part.source}`}
                                more={loadMore([part])}
                            />
                        )}
                        <MoreNote part={part} />
                    </SourceCard>
                ))
            )}
        </Page>
    );
}
function SourceDetails({ source }: { source: Source }) {
    return (
        <div class="op-source">
            <div>
                <b>{source.name}</b> <span class="badge">{source.kind}</span>
            </div>
            <p class="mono small op-route">{source.query}</p>
            <dl class="op-fields">
                {Object.entries(source.fields).map(([role, field]) => (
                    <div key={role}>
                        <dt>{role}</dt>
                        <dd class="mono">
                            {field}
                            {role === "latency"
                                ? ` (${source.latency_unit})`
                                : ""}
                        </dd>
                    </div>
                ))}
            </dl>
            {source.normalize && (
                <p class="small muted">
                    URLs and IDs grouped into route templates
                </p>
            )}
        </div>
    );
}
export function OperationSources() {
    const instance = operationInstance();
    const error = useStatus("sources", instance),
        data = operationStatuses.value[instance];
    const [editing, setEditing] = useState(false),
        [asking, setAsking] = useState(false),
        [text, setText] = useState(""),
        [formError, setFormError] = useState(""),
        [checked, setChecked] = useState<{
            instance: string;
            result: ConfigCheck;
        } | null>(null);
    const banner = data ? pendingBanner(data.proposals) : null,
        configured = !!data?.workloads.length;
    useEffect(() => {
        const key = (e: KeyboardEvent) => {
            const busy =
                !!dirty.value ||
                !!confirmation.value ||
                !!document.querySelector("dialog[open]");
            if (!approveShortcut(e, currentPage.value, busy)) return;
            const button = document.getElementById(
                "approveReady",
            ) as HTMLButtonElement | null;
            // A disabled or busy Approve is left to the browser (Save page) rather than swallowed
            if (!button || button.disabled) return;
            e.preventDefault();
            button.click();
        };
        document.addEventListener("keydown", key);
        return () => document.removeEventListener("keydown", key);
    }, []);
    const editByHand = (
        <button
            class="btn"
            disabled={!data?.writable}
            onClick={() => {
                setText(JSON.stringify(data?.workloads || [], null, 2));
                setFormError("");
                setAsking(false);
                setEditing(true);
            }}
        >
            Edit sources by hand
        </button>
    );
    return (
        <Page
            id="sources"
            tools={
                <>
                    <Environment value={instance} change={setEnv} />
                    {configured && (
                        <>
                            <AsyncButton
                                title="Search the last 24 hours to see whether the approved sources still fit the logs"
                                run={async () =>
                                    setChecked({
                                        instance,
                                        result: await checkConfiguration(
                                            instance,
                                        ),
                                    })
                                }
                            >
                                Check configuration
                            </AsyncButton>
                            <button class="btn" onClick={() => setAsking(true)}>
                                Ask the agent…
                            </button>
                        </>
                    )}
                    <AsyncButton
                        disabled={!instance}
                        run={() => loadOperationStatus(instance)}
                    >
                        Refresh
                    </AsyncButton>
                </>
            }
        >
            {error && (
                <p role="alert" class="bad-text">
                    {error}
                </p>
            )}
            {!configured && (data || error || !instance) && (
                <OperationSetup instance={instance}>
                    {editByHand}
                </OperationSetup>
            )}
            {checked?.instance === instance && (
                <ConfigCheckCard
                    check={checked.result}
                    update={() => setAsking(true)}
                    close={() => setChecked(null)}
                />
            )}
            {!data && instance && !error ? (
                <Skeleton />
            ) : (
                data && (
                    <>
                        {banner && (
                            <div class="banner op-pending">
                                <div class="op-pending-text">
                                    <b>{banner.text}</b>
                                    <span>
                                        {approveBlocker(banner.target) ||
                                            (banner.replaces
                                                ? `Each proposal holds the whole source list, so approving the newest (${banner.target.id}) leaves the other ${banner.replaces} stale. Reject what you do not need.`
                                                : "You can also tell the agent in chat to save it. Each approval can be undone.")}
                                    </span>
                                </div>
                                <AsyncButton
                                    class="btn primary"
                                    id="approveReady"
                                    disabled={
                                        !data.writable ||
                                        !!approveBlocker(banner.target)
                                    }
                                    run={() =>
                                        decideProposal(
                                            instance,
                                            banner.target,
                                            "approve",
                                            banner.replaces,
                                        )
                                    }
                                >
                                    Approve{" "}
                                    <span class="kbd">{modKey()} S</span>
                                </AsyncButton>
                            </div>
                        )}
                        <h2>Pending proposals</h2>
                        {!banner && (
                            <p class="muted">
                                No operation source proposals waiting.
                            </p>
                        )}
                        {data.proposals
                            .filter(
                                (p) =>
                                    p.status === "pending" &&
                                    p.kind === "workloads",
                            )
                            .map((p) => (
                                <ProposalCard
                                    key={p.id}
                                    p={p}
                                    instance={instance}
                                    data={data}
                                />
                            ))}
                        <h2>
                            Active sources{" "}
                            <span class="muted">{data.workloads.length}</span>
                        </h2>
                        {!data.workloads.length && (
                            <p class="muted">
                                No sources configured. The breakdown stops at
                                services.
                            </p>
                        )}
                        {data.workloads.map((s) => (
                            <div class="card" key={s.name}>
                                <SourceDetails source={s} />
                            </div>
                        ))}
                        <h2>History</h2>
                        {data.proposals
                            .filter(
                                (p) =>
                                    p.status !== "pending" &&
                                    p.kind === "workloads",
                            )
                            .map((p) => (
                                <ProposalCard
                                    key={p.id}
                                    p={p}
                                    instance={instance}
                                    data={data}
                                />
                            ))}
                    </>
                )
            )}
            <Dialog
                open={asking}
                onClose={() => setAsking(false)}
                aria-labelledby="sourceAskTitle"
                class="layer-dialog"
            >
                <div class="modal op-modal">
                    <OperationSetup
                        bare
                        update
                        titleId="sourceAskTitle"
                        instance={instance}
                    >
                        {editByHand}
                        <button class="btn" onClick={() => setAsking(false)}>
                            Close
                        </button>
                    </OperationSetup>
                </div>
            </Dialog>
            <Dialog
                open={editing}
                onClose={() => setEditing(false)}
                aria-labelledby="sourceEditTitle"
                class="layer-dialog"
            >
                <div class="modal op-modal">
                    <h2 id="sourceEditTitle">Propose operation sources</h2>
                    <label>
                        Complete source list (JSON)
                        <textarea
                            class="mono"
                            rows={16}
                            value={text}
                            onInput={(e) => setText(e.currentTarget.value)}
                        />
                    </label>
                    <p class="muted small">
                        Each source needs name, kind, query and
                        fields.operation. The server checks coverage and numeric
                        latency before saving a pending proposal.
                    </p>
                    {formError && (
                        <p role="alert" class="bad-text">
                            {formError}
                        </p>
                    )}
                    <div class="actions">
                        <button class="btn" onClick={() => setEditing(false)}>
                            Cancel
                        </button>
                        <AsyncButton
                            class="btn primary"
                            run={async () => {
                                try {
                                    const sources: unknown = JSON.parse(text);
                                    if (!Array.isArray(sources))
                                        throw new Error("Enter a source list");
                                    await configureOperation(instance, {
                                        action: "propose_operations",
                                        sources,
                                        evidence: sources.map(() => ({
                                            author: "manual edit; server validates coverage",
                                        })),
                                    });
                                    setEditing(false);
                                    toast("Proposal saved for review");
                                } catch (e) {
                                    setFormError(errorText(e));
                                }
                            }}
                        >
                            Validate and propose
                        </AsyncButton>
                    </div>
                </div>
            </Dialog>
        </Page>
    );
}
function ProposedMonitors({
    proposals,
    instance,
}: {
    proposals: MonitorProposal[];
    instance: string;
}) {
    return (
        <section class="attn op-prop">
            <div class="card-head">
                <h2>Proposed by the agent</h2>
                <span class="count-pill">
                    {proposals.length} pending · not checked until approved
                </span>
            </div>
            {proposals.map(({ proposal, reason, rows }) => (
                <div class="op-prop-item" key={proposal.id}>
                    <AgentReason text={reason} />
                    {!rows.length && (
                        <p class="muted small">
                            No difference from the active monitors.
                        </p>
                    )}
                    {rows.map((r) => (
                        <div
                            class="arow"
                            key={`${r.monitor.operation}\n${r.monitor.source}`}
                        >
                            <div class="aitem">
                                <span
                                    class={`glyph ${r.change === "removed" ? "fail" : ""}`}
                                    aria-hidden="true"
                                >
                                    {
                                        {
                                            new: "+",
                                            changed: "~",
                                            removed: "−",
                                        }[r.change]
                                    }
                                </span>
                                <span class="subj">
                                    <MethodText text={r.title} />
                                </span>
                                <span class="why">
                                    {r.change === "removed" ? (
                                        <span class="small">
                                            Stops being checked once approved
                                        </span>
                                    ) : (
                                        <span class="op-rules">
                                            {r.monitor.rules.map((rule) => (
                                                <span
                                                    key={rule}
                                                    class="op-rule"
                                                >
                                                    {rule}
                                                </span>
                                            ))}
                                            <span class="op-rule">
                                                for {r.monitor.for}
                                            </span>
                                        </span>
                                    )}
                                    <small>
                                        {[r.service, r.monitor.source, r.reason]
                                            .filter(Boolean)
                                            .join(" · ")}
                                    </small>
                                </span>
                                <span
                                    class={`badge ${r.change === "removed" ? "fail" : "info"}`}
                                >
                                    {r.change === "removed"
                                        ? "removes"
                                        : r.change}
                                </span>
                            </div>
                        </div>
                    ))}
                    <ConfigPreview
                        key={`${instance}/${proposal.id}`}
                        instance={instance}
                        id={proposal.id}
                        kind="monitors"
                    />
                    <div class="actions">
                        <AsyncButton
                            class="btn primary"
                            run={() =>
                                decideProposal(
                                    instance,
                                    proposal,
                                    "approve",
                                    proposals.length - 1,
                                )
                            }
                        >
                            Approve
                        </AsyncButton>
                        <AsyncButton
                            run={() =>
                                decideProposal(instance, proposal, "reject")
                            }
                        >
                            Reject
                        </AsyncButton>
                        <span class="mono muted small">{proposal.id}</span>
                    </div>
                </div>
            ))}
        </section>
    );
}
function WatchStatusLine({ rows }: { rows: WatchRow[] }) {
    const status = watchStatus(rows);
    return (
        <div class="statusline">
            <b class={status.breaching ? "bad" : ""}>
                {status.breaching} breaching
            </b>
            {status.pending > 0 && (
                <>
                    <span class="sep">·</span>
                    <b>{status.pending}</b> breach pending
                </>
            )}
            <span class="sep">·</span>
            <b>{status.ok}</b> ok<span class="sep">·</span>
            <b>{status.noData}</b> no data<span class="sep">·</span>
            {status.lastCheck === null
                ? "not checked yet"
                : `last check ${timeAgo(status.lastCheck)}`}
        </div>
    );
}
function WatchTableRow({
    row,
    instance,
    edit,
}: {
    row: WatchRow;
    instance: string;
    edit: () => void;
}) {
    const { monitor } = row;
    // A key that cannot be read as a route (see splitOperation) opens the service instead
    const open = () =>
        row.route
            ? showOperation(instance, {
                  service: row.service,
                  method: row.method,
                  operation: row.route,
                  source: monitor.source,
              })
            : showOperations(instance, row.service);
    return (
        <tr class="op-click" onClick={open}>
            <td>
                <span class={`op-state ${row.group}`}>
                    <span class="g" aria-hidden="true">
                        {WATCH_GLYPH[row.group]}
                    </span>
                    {WATCH_LABEL[row.group]}
                </span>
            </td>
            <td class="op-route">
                <button
                    class="op-link mono"
                    title="Open this operation in Operations"
                >
                    <MethodText text={row.title} />
                </button>
                <div class="small muted mono">
                    {[row.service, monitor.source].filter(Boolean).join(" · ")}
                </div>
                {row.removal && (
                    <span class="badge warn">removal waiting for approval</span>
                )}
            </td>
            <td class="op-hide-sm op-rules-cell">
                <div class="op-rules">
                    {row.rules.map((r) => (
                        <span
                            key={r.text}
                            class={`op-rule${r.hit ? " hit" : ""}`}
                        >
                            {r.text}
                        </span>
                    ))}
                    <span class="op-rule">for {monitor.for}</span>
                </div>
                {row.findings.map((f) => (
                    <div class="small op-finding" key={f}>
                        {f}
                    </div>
                ))}
            </td>
            <td class="op-hide-sm small muted">{row.baseline}</td>
            <td class="num small muted mono">
                {row.checkedAt === null ? "waiting" : timeAgo(row.checkedAt)}
            </td>
            <td onClick={(e) => e.stopPropagation()}>
                <div class="op-actions">
                    <button
                        class="btn sm"
                        aria-label={`Edit the monitor of ${monitor.operation}`}
                        onClick={edit}
                    >
                        Edit
                    </button>
                    <AsyncButton
                        class="btn sm"
                        aria-label={`Remove the monitor of ${monitor.operation}`}
                        disabled={row.removal}
                        run={async () => {
                            await configureOperation(instance, {
                                action: "propose_monitor",
                                operation: monitor.operation,
                                rules: [],
                            });
                            toast("Removal proposed; approve it above");
                        }}
                    >
                        Remove
                    </AsyncButton>
                </div>
            </td>
        </tr>
    );
}
export function Watchlist() {
    const instance = operationInstance();
    const error = useStatus("watchlist", instance),
        data = operationStatuses.value[instance];
    const proposed = data ? monitorProposals(data) : [],
        rows = data ? watchRows(data, Date.now() / 1000, proposed) : [];
    return (
        <Page
            id="watchlist"
            tools={
                <>
                    <Environment value={instance} change={setEnv} />
                    <button
                        class="btn primary"
                        disabled={!data?.workloads.length}
                        onClick={() => openMonitor(instance)}
                    >
                        Add monitor
                    </button>
                </>
            }
        >
            <p class="muted">
                Checks run every 5 minutes while the local admin server runs. A
                rule must stay above its limit for the full window. Breaches
                also appear in <code>scan</code>.
            </p>
            {error && (
                <p class="bad-text" role="alert">
                    {error}
                </p>
            )}
            {!data && instance && !error ? (
                <Skeleton />
            ) : (
                data && (
                    <>
                        {!data.monitors.length && (
                            <div class="card op-empty">
                                <h2>Watch the operations that matter</h2>
                                <p class="muted">
                                    Add latency, error, traffic or new error
                                    code rules. Each proposal needs approval.
                                </p>
                                <button
                                    class="btn"
                                    onClick={() => navigate("operations")}
                                >
                                    Explore operations
                                </button>
                            </div>
                        )}
                        {!!proposed.length && (
                            <ProposedMonitors
                                proposals={proposed}
                                instance={instance}
                            />
                        )}
                        {!!rows.length && (
                            <>
                                <WatchStatusLine rows={rows} />
                                <div class="op-table-wrap">
                                    <table class="op-table op-watch-table">
                                        <thead>
                                            <tr>
                                                <th>State</th>
                                                <th>Operation</th>
                                                <th class="op-hide-sm">
                                                    Rules
                                                </th>
                                                <th class="op-hide-sm">
                                                    Baseline
                                                </th>
                                                <th class="num">Checked</th>
                                                <th aria-label="Actions" />
                                            </tr>
                                        </thead>
                                        <tbody>
                                            {rows.map((row) => (
                                                <WatchTableRow
                                                    key={`${row.monitor.operation}\n${row.monitor.source}`}
                                                    row={row}
                                                    instance={instance}
                                                    edit={() =>
                                                        openMonitor(
                                                            instance,
                                                            row.monitor
                                                                .operation,
                                                            row.monitor.source,
                                                        )
                                                    }
                                                />
                                            ))}
                                        </tbody>
                                    </table>
                                </div>
                            </>
                        )}
                        {data.proposals.some(
                            (p) =>
                                p.kind === "monitors" && p.status !== "pending",
                        ) && <h2>History</h2>}
                        {data.proposals
                            .filter(
                                (p) =>
                                    p.kind === "monitors" &&
                                    p.status !== "pending",
                            )
                            .map((p) => (
                                <ProposalCard
                                    key={p.id}
                                    p={p}
                                    instance={instance}
                                    data={data}
                                />
                            ))}
                    </>
                )
            )}
        </Page>
    );
}
