import { useState } from "preact/hooks";
import { errorText } from "../api";
import { confirmBox, toast } from "../store";
import {
    type FieldCard,
    type FieldCheck,
    type MonitorCard,
    type OperationStatus,
    type Proposal,
    type SourceCard,
    agentSteps,
    agentSummary,
    approveBlocker,
    configureOperation,
    loadConfigPreview,
    proposalScopeText,
    proposalTitle,
    proposalView,
    sourceStatusLabel,
} from "../operations";
import { AsyncButton, num, timeAgo } from "./UI";
import { MethodText } from "./MethodText";

// What the agent read before it proposed; open while the proposal waits for a decision.
function AgentSteps({ p }: { p: Proposal }) {
    const steps = agentSteps(p);
    if (!steps.length) return null;
    return (
        <details class="op-steps" open={p.status === "pending"}>
            <summary>
                <b>What the agent did</b> ·{" "}
                {agentSummary(steps.length, p.author, timeAgo(p.created))}
            </summary>
            {steps.map((s, i) => (
                <div key={i}>
                    <span class="op-tool">{s.tool}</span>({s.arguments}){" "}
                    <span class="muted">→ {s.result}</span>
                </div>
            ))}
        </details>
    );
}
function RawEvidence({ text }: { text: string }) {
    return text ? (
        <details class="op-raw">
            <summary class="small muted">Raw evidence</summary>
            <pre class="op-json">{text}</pre>
        </details>
    ) : null;
}
// Loaded when opened, so a pending proposal is rendered only for a reader who asks; a failed load is tried again the
// next time it is opened. Keyed on the proposal where it is used: another proposal starts again.
export function ConfigPreview({
    instance,
    id,
    kind,
}: {
    instance: string;
    id: string;
    kind: string;
}) {
    const [text, setText] = useState("");
    const [error, setError] = useState("");
    const [loading, setLoading] = useState(false);
    const open = (event: Event) => {
        if (
            text ||
            loading ||
            !(event.currentTarget as HTMLDetailsElement).open
        )
            return;
        setLoading(true);
        setError("");
        loadConfigPreview(instance, id)
            .then(setText, (e) => setError(errorText(e)))
            .finally(() => setLoading(false));
    };
    return (
        <details class="op-raw" onToggle={open}>
            <summary class="small muted">What approval writes</summary>
            {error ? (
                <p class="op-need small">
                    {error} Close and open this block to try again.
                </p>
            ) : (
                <>
                    <pre class="op-json">{text || "Loading…"}</pre>
                    <p class="small muted">
                        {kind === "fields"
                            ? "Sets only these settings in config.toml"
                            : `Replaces the ${kind === "workloads" ? "sources" : "monitors"} list in config.toml`}
                        ; other settings and comments stay as they are.
                    </p>
                </>
            )}
        </details>
    );
}
export function AgentReason({ text }: { text: string }) {
    return text ? (
        <p class="op-why">
            <span class="mono small muted">agent:</span> {text}
        </p>
    ) : null;
}
function ChangeBadge({ change }: { change: "new" | "changed" | "" }) {
    return change ? <span class="badge info">{change}</span> : null;
}
function ProposedSource({ card }: { card: SourceCard }) {
    const { source } = card;
    return (
        <section class="op-scard">
            <div class="op-hd">
                <h3>{source.name}</h3>
                <span class="badge">{source.kind}</span>
                {card.status !== "ready" && (
                    <span class="badge warn">
                        {sourceStatusLabel(card.status)}
                    </span>
                )}
                <ChangeBadge change={card.change} />
            </div>
            <p class="mono small op-route muted">{source.query}</p>
            <AgentReason text={card.reason} />
            {(card.status === "partial" || card.status === "unverified") && (
                <p class="small warn-text">{card.note}</p>
            )}
            <p class="op-samples">
                {card.messages !== null && (
                    <>
                        <b>{num(card.messages)}</b> messages
                    </>
                )}
                {card.coverage && (
                    <>
                        {card.messages !== null && " · "}coverage{" "}
                        <b>{card.coverage}</b>
                    </>
                )}
                {card.samples.length > 0 && " · samples "}
                {card.samples.map((s, i) => (
                    <span key={i}>
                        {i > 0 && " · "}
                        <b>{s}</b>
                    </span>
                ))}
            </p>
            {card.status === "needs_extractor" && (
                <div class="op-need">
                    <p>
                        No field holds the operation: it is only in the message
                        text. graylog-mcp never writes to Graylog, so ask
                        whoever runs Graylog for an extractor or pipeline rule
                        that sets a field for it, for example{" "}
                        {card.extractorFields.map((f, i) => (
                            <span key={f}>
                                {i > 0 && ", "}
                                <code>{f}</code>
                            </span>
                        ))}{" "}
                        (suggested names; they choose the real ones). The agent
                        then proposes the source again, mapping whatever field
                        name they set. Until then it blocks approving this
                        proposal.
                    </p>
                    {card.preview.map((r, i) => (
                        <p class="mono small muted" key={i}>
                            {r.raw}
                        </p>
                    ))}
                </div>
            )}
            <dl class="op-fields">
                {card.roles.map((r) => (
                    <div key={r.role}>
                        <dt>{r.role}</dt>
                        <dd class="mono">
                            {r.field}
                            {r.unit && ` (${r.unit})`}
                            {r.pct !== null && (
                                <span class="muted"> · {r.pct}%</span>
                            )}
                        </dd>
                    </div>
                ))}
            </dl>
            {source.normalize && (
                <div class="op-norm">
                    <div class="small muted">
                        Route normalization · URLs and IDs grouped into route
                        templates
                    </div>
                    {card.preview.map((r, i) => (
                        <div class="op-norm-row" key={i}>
                            <span class="raw">{r.raw}</span>
                            <span class="muted">→</span>
                            <span class="tpl">{r.operation}</span>
                        </div>
                    ))}
                </div>
            )}
            {card.failures.length > 0 && (
                <div class="op-norm">
                    <div class="small muted">
                        Failures · what err % and the error rules count here
                    </div>
                    {card.failures.map((f) => (
                        <div class="op-failure" key={f.name}>
                            <span class="badge">{f.name}</span>
                            <span class="mono small">{f.query}</span>
                            {f.count !== null && (
                                <span class="small muted">
                                    {f.count
                                        ? `${num(f.count)} lines`
                                        : "matched nothing yet"}
                                </span>
                            )}
                            {f.sample && (
                                <p class="mono small muted">{f.sample}</p>
                            )}
                        </div>
                    ))}
                </div>
            )}
            {card.links.length > 0 && (
                <div class="op-norm">
                    <div class="small muted">
                        Links · what the Path block of an operation follows
                    </div>
                    {card.links.map((l) => (
                        <div class="op-failure" key={`${l.to} ${l.by}`}>
                            <span class="badge">{l.by}</span>
                            <span class="mono small">calls {l.to}</span>
                            {l.fields && (
                                <span class="mono small muted">{l.fields}</span>
                            )}
                            {l.found && (
                                <span class="small muted">{l.found}</span>
                            )}
                        </div>
                    ))}
                </div>
            )}
            <RawEvidence text={card.raw} />
        </section>
    );
}
function ProposedMonitor({ card }: { card: MonitorCard }) {
    const { monitor } = card;
    return (
        <section class="op-scard">
            <div class="op-hd">
                <h3 class="mono">
                    <MethodText text={monitor.operation} />
                </h3>
                <ChangeBadge change={card.change} />
            </div>
            <p class="small muted">
                Source <span class="mono">{monitor.source || "any"}</span>
            </p>
            <AgentReason text={card.reason} />
            <div class="op-rules">
                {monitor.rules.map((r) => (
                    <span key={r} class="op-rule">
                        {r}
                    </span>
                ))}
                <span class="op-rule">for {monitor.for}</span>
                <span class="op-rule">baseline {monitor.baseline}</span>
            </div>
        </section>
    );
}
const CHECK_BADGE: Record<FieldCheck["status"], string> = {
    ready: "ok",
    warning: "warn",
    unchecked: "info",
    refused: "fail",
};
// How one environment's logs answered a proposed setting
function FieldCheckRow({
    check,
    removes,
}: {
    check: FieldCheck;
    removes: boolean;
}) {
    const facts = [
        ...check.coverage.map((c) => `${c.field} on ${c.pct}%`),
        ...check.facts,
    ];
    return (
        <div class="op-failure">
            <span class={`badge ${CHECK_BADGE[check.status]}`}>
                {check.status}
            </span>
            <b class="mono small">{check.instance}</b>
            {removes && (
                <span class="mono small muted">
                    inherits {check.value || "nothing: not set"}
                </span>
            )}
            {facts.length > 0 && (
                <span class="small muted">{facts.join(" · ")}</span>
            )}
            {check.note && <p class="small muted">{check.note}</p>}
            {check.samples.length > 0 && (
                <p class="op-samples">
                    samples (redacted) <b>{check.samples.join(" · ")}</b>
                </p>
            )}
            {check.warnings.map((w) => (
                <p class="small warn-text" key={w}>
                    {w}
                </p>
            ))}
            {check.problems.map((p) => (
                <p class="small fail-text" key={p}>
                    {p}
                </p>
            ))}
        </div>
    );
}
function ProposedField({ card }: { card: FieldCard }) {
    return (
        <section class="op-scard">
            <div class="op-hd">
                <h3>{card.label}</h3>
                <span class="mono small muted">{card.setting}</span>
            </div>
            <AgentReason text={card.reason} />
            <dl class="op-fields">
                <div>
                    <dt>now</dt>
                    <dd class="mono">
                        {card.current || <span class="muted">not set</span>}
                        {card.from && <span class="muted"> ← {card.from}</span>}
                    </dd>
                </div>
                <div>
                    <dt>proposed</dt>
                    <dd class="mono">
                        {card.removes
                            ? "inherit (removed here)"
                            : card.proposed}
                    </dd>
                </div>
            </dl>
            {card.checks.length > 0 && (
                <div class="op-norm">
                    <div class="small muted">
                        Checked on the logs · coverage = share of messages
                        carrying the field
                    </div>
                    {card.checks.map((c) => (
                        <FieldCheckRow
                            key={c.instance}
                            check={c}
                            removes={card.removes}
                        />
                    ))}
                </div>
            )}
        </section>
    );
}
// Asks before approving or undoing; true once the server has made the decision.
export async function decideProposal(
    instance: string,
    p: Proposal,
    action: string,
    replaces = 0,
) {
    if (
        action === "approve" &&
        !(await confirmBox(
            "Approve this proposal?",
            "The proposed settings will replace the active settings shown below. The previous config is kept for undo." +
                (replaces
                    ? ` ${replaces} other pending ${replaces === 1 ? "proposal holds" : "proposals hold"} the whole list too and can no longer be approved afterwards; reject ${replaces === 1 ? "it" : "them"} if not needed.`
                    : ""),
            "Approve",
            false,
        ))
    )
        return false;
    if (
        action === "undo" &&
        !(await confirmBox(
            "Undo this approval?",
            "The settings it replaced become the active settings again.",
            "Undo",
            false,
        ))
    )
        return false;
    await configureOperation(instance, { action, id: p.id });
    toast(
        action === "undo"
            ? "Previous configuration restored"
            : `Proposal ${action === "approve" ? "approved" : "rejected"}`,
    );
    return true;
}
export function ProposalCard({
    p,
    instance,
    data,
    decided,
}: {
    p: Proposal;
    instance: string;
    data: OperationStatus;
    // Runs after a decision, for a page that shows what the proposal changes
    decided?: () => unknown;
}) {
    const view = proposalView(p, data);
    const decide = async (action: string) => {
        if (await decideProposal(instance, p, action)) await decided?.();
    };
    const blocker = approveBlocker(p);
    return (
        <article class="card op-proposal">
            <div class="card-head">
                <h3>{proposalTitle(p.kind)}</h3>
                <span class={`badge ${p.status === "pending" ? "warn" : ""}`}>
                    {p.status}
                </span>
                <span class="spacer" />
                <span class="muted small">
                    {p.author} · {timeAgo(p.created)}
                </span>
            </div>
            <AgentSteps p={p} />
            <details open={p.status === "pending"}>
                <summary>Review proposed settings and evidence</summary>
                <AgentReason text={view.reason} />
                {p.kind === "fields" && (
                    <p class="small muted">Applies to {proposalScopeText(p)}</p>
                )}
                {view.range && (
                    <p class="small muted">Validated over {view.range}</p>
                )}
                <div class="op-cards">
                    {view.sources.map((c) => (
                        <ProposedSource key={c.source.name} card={c} />
                    ))}
                    {view.monitors.map((c) => (
                        <ProposedMonitor
                            key={`${c.monitor.operation}\n${c.monitor.source}`}
                            card={c}
                        />
                    ))}
                    {view.fields.map((c) => (
                        <ProposedField key={c.setting} card={c} />
                    ))}
                </div>
                {Array.isArray(p.payload) && !p.payload.length && (
                    <p>
                        This proposal removes every{" "}
                        {p.kind === "workloads" ? "source" : "monitor"}.
                    </p>
                )}
                {(view.removedSources.length > 0 ||
                    view.removedMonitors.length > 0) && (
                    <p class="op-need">
                        Approving removes{" "}
                        {[
                            ...view.removedSources.map((s) => s.name),
                            ...view.removedMonitors.map((m) => m.operation),
                        ].join(", ")}
                        , which{" "}
                        {view.removedSources.length +
                            view.removedMonitors.length ===
                        1
                            ? "is"
                            : "are"}{" "}
                        active now and not in this proposal.
                    </p>
                )}
                {/* The server renders nothing for a proposal that cannot be approved; the blocker says why */}
                {p.status === "pending" && !blocker && (
                    <ConfigPreview
                        key={`${instance}/${p.id}`}
                        instance={instance}
                        id={p.id}
                        kind={p.kind}
                    />
                )}
                <RawEvidence text={view.raw} />
            </details>
            {blocker && p.status === "pending" && (
                <p class="op-need">Approve is off: {blocker}</p>
            )}
            <div class="actions">
                {p.status === "pending" && (
                    <>
                        <AsyncButton
                            class="btn primary"
                            disabled={!!blocker || !data.writable}
                            title={blocker || undefined}
                            run={() => decide("approve")}
                        >
                            Approve
                        </AsyncButton>
                        <AsyncButton run={() => decide("reject")}>
                            Reject
                        </AsyncButton>
                    </>
                )}
                {p.undoable && (
                    <AsyncButton run={() => decide("undo")}>Undo</AsyncButton>
                )}
                <span class="mono muted small">{p.id}</span>
            </div>
        </article>
    );
}
