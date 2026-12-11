import { after, test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, readFile, writeFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import { stripTypeScriptTypes } from "node:module";

const output = await mkdtemp(join(tmpdir(), "graylog-operations-ui-"));
const modules = ["operations", "store", "api", "router", "heavy", "fields"];
for (const name of modules) {
    let source = stripTypeScriptTypes(
        await readFile(new URL(`../src/${name}.ts`, import.meta.url), "utf8"),
    );
    for (const dependency of modules)
        source = source.replaceAll(
            `"./${dependency}"`,
            `"./${dependency}.mjs"`,
        );
    source = source.replaceAll(
        '"@preact/signals"',
        JSON.stringify(import.meta.resolve("@preact/signals")),
    );
    await writeFile(join(output, `${name}.mjs`), source);
}
const operations = await import(
    pathToFileURL(join(output, "operations.mjs")).href
);
const store = await import(pathToFileURL(join(output, "store.mjs")).href);
const router = await import(pathToFileURL(join(output, "router.mjs")).href);
const originalFetch = globalThis.fetch;
globalThis.location = { pathname: "/operations", search: "" };
globalThis.history = { pushState() {}, replaceState() {} };
after(async () => {
    globalThis.fetch = originalFetch;
    delete globalThis.location;
    delete globalThis.history;
    await rm(output, { recursive: true, force: true });
});

test("operation links retain the environment, service, parent, method and window", () => {
    assert.equal(globalThis.document, undefined);
    const query = new URLSearchParams({
        instance: "acme/prod",
        service: "orders-api",
        parent: "/orders/{id}",
        method: "POST",
        range: "24h",
    });
    router.applyRoute({ page: "operations", sub: [], query });
    const link = new URL(router.pagePath("operations"), "https://admin.test");
    assert.deepEqual(
        Object.fromEntries(link.searchParams),
        Object.fromEntries(query),
    );
    assert.equal(operations.operationPick.value.parent, "/orders/{id}");
    router.applyRoute({
        page: "operations",
        sub: [],
        query: new URLSearchParams("range=invalid"),
    });
    assert.equal(operations.operationPick.value.range, "1h");
    for (const range of ["6h", "7d"]) {
        router.applyRoute({
            page: "operations",
            sub: [],
            query: new URLSearchParams({ range }),
        });
        assert.equal(operations.operationPick.value.range, range);
    }
});

test("an older status response cannot overwrite a newer approval result", async () => {
    const requests = [];
    globalThis.fetch = async () =>
        new Promise((resolve) => requests.push(resolve));
    const old = operations.loadOperationStatus("main");
    const newer = operations.loadOperationStatus("main");
    const active = {
        instance: "main",
        workloads: [{ name: "approved source" }],
    };
    requests[1]({ ok: true, json: async () => active });
    await newer;
    requests[0]({
        ok: true,
        json: async () => ({ instance: "main", workloads: [] }),
    });
    await old;
    assert.deepEqual(operations.operationStatuses.value.main, active);
});

test("configure sends the exact instance and reloads its status after approval", async () => {
    const calls = [];
    globalThis.fetch = async (url, options) => {
        calls.push({ url, options });
        return {
            ok: true,
            json: async () =>
                options.method === "POST"
                    ? { id: "p1", status: "approved" }
                    : { instance: "acme/prod", workloads: [] },
        };
    };
    const refresh = operations.operationsRefresh.value;
    await operations.configureOperation("acme/prod", {
        action: "approve",
        id: "p1",
    });
    assert.deepEqual(JSON.parse(calls[0].options.body), {
        instance: "acme/prod",
        action: "approve",
        id: "p1",
    });
    assert.match(calls[1].url, /instance=acme%2Fprod/);
    assert.equal(operations.operationsRefresh.value, refresh + 1);
});

test("stale results are never labelled within limits", () => {
    assert.equal(
        operations.monitorStateLabel({
            state: "ok",
            checked_at: Date.now() / 1000 - 601,
        }),
        "Stale · check unavailable",
    );
    assert.equal(
        operations.monitorStateLabel({
            state: "unknown",
            checked_at: Date.now() / 1000,
        }),
        "Data unavailable",
    );
    store.state.value = {
        instances: [{ name: "main", default: true }, { name: "other" }],
    };
    store.currentEnv.value = "other";
    assert.equal(operations.operationInstance(), "other");
});

const orders = {
    name: "api · orders",
    kind: "api",
    query: "source:orders-api",
    fields: {
        operation: "http_path",
        service: "application",
        latency: "took",
        status: "http_status",
    },
    latency_unit: "ms",
    normalize: true,
};
const billing = { ...orders, name: "api · billing", normalize: false };
const monitor = {
    operation: "orders-api POST /orders/{id}",
    source: "api · orders",
    rules: ["p95 > 1000ms", "err > 2%"],
    for: "10m",
    baseline: "1d",
};
const proposal = (kind, payload, evidence, status = "pending") => ({
    id: "p1",
    instance: "main",
    created: 1,
    author: "agent",
    kind,
    status,
    payload,
    evidence,
});

test("a source proposal becomes cards with coverage, samples, roles and the route preview", () => {
    const view = operations.proposalView(
        proposal("workloads", [orders], {
            author_evidence: [
                {
                    reason: "Carries every orders-api request",
                    coverage: "observed",
                    samples: ["/orders/42", 7],
                    sampled_at: "noon",
                },
            ],
            validation: [
                {
                    source: orders,
                    messages: 1200,
                    coverage_pct: { operation: 100, latency: 98.5 },
                    preview: [
                        { raw: "/orders/42", operation: "/orders/{id}" },
                        { raw: 5 },
                    ],
                },
            ],
            range: "last 24h",
            heuristic: true,
        }),
        { workloads: [], monitors: [] },
    );
    const [card] = view.sources;
    assert.equal(card.reason, "Carries every orders-api request");
    assert.equal(card.coverage, "observed");
    assert.deepEqual(card.samples, ["/orders/42", "7"]);
    assert.equal(card.messages, 1200);
    assert.deepEqual(
        card.roles.find((r) => r.role === "latency"),
        { role: "latency", field: "took", unit: "ms", pct: 98.5 },
    );
    assert.equal(card.roles.find((r) => r.role === "status").pct, null);
    assert.deepEqual(card.preview, [
        { raw: "/orders/42", operation: "/orders/{id}" },
    ]);
    assert.equal(card.change, "new");
    assert.equal(view.range, "last 24h");
    assert.deepEqual(JSON.parse(card.raw), { sampled_at: "noon" });
    assert.equal(view.raw, "");
});

const flow = {
    name: "workflow steps",
    kind: "workflow",
    query: 'log_type:"workflow"',
    fields: { operation: "message" },
    latency_unit: "ms",
    normalize: false,
};
const flowCheck = {
    source: flow,
    messages: 3,
    status: "needs_extractor",
    note: "the operation is only in the text of 'message'",
    extractor_fields: ["workflow_operation", "workflow_duration_ms", 7],
    preview: [
        {
            raw: "workflowId: checkout_v2",
            operation: "workflowId: checkout_v2",
        },
    ],
};
const noLatency = { ...billing, fields: { operation: "http_path" } };

test("a source card carries what validation found: ready, partial or needing an extractor", () => {
    const view = operations.proposalView(
        proposal("workloads", [orders, noLatency, flow], {
            author_evidence: [{}, {}, {}],
            validation: [
                { source: orders, status: "ready" },
                {
                    source: noLatency,
                    status: "partial",
                    note: "traffic and errors only, no latency",
                },
                flowCheck,
            ],
        }),
        { workloads: [], monitors: [] },
    );
    assert.deepEqual(
        view.sources.map((c) => [c.status, c.note]),
        [
            ["ready", ""],
            ["partial", "traffic and errors only, no latency"],
            ["needs_extractor", flowCheck.note],
        ],
    );
    assert.deepEqual(view.sources[2].extractorFields, [
        "workflow_operation",
        "workflow_duration_ms",
    ]);
    assert.deepEqual(view.sources[0].extractorFields, []);
    assert.equal(view.sources[2].preview[0].raw, "workflowId: checkout_v2");
});

test("a server without validation statuses reads as ready, and the badges are named", () => {
    assert.equal(operations.sourceStatus(undefined), "ready");
    assert.equal(operations.sourceStatus("surprise"), "ready");
    assert.equal(operations.sourceStatus("partial"), "partial");
    assert.equal(operations.sourceStatusLabel("ready"), "");
    assert.equal(operations.sourceStatusLabel("partial"), "partial");
    assert.equal(
        operations.sourceStatusLabel("needs_extractor"),
        "needs an extractor",
    );
});

test("a source that needs an extractor blocks Approve and the reason names it", () => {
    const blocked = proposal("workloads", [orders, flow], {
        validation: [{ source: orders, status: "ready" }, flowCheck],
    });
    assert.equal(
        operations.approveBlocker(blocked),
        "workflow steps needs a Graylog extractor first. Propose again without it, or once the extractor sets a field and the source maps it.",
    );
    const two = proposal(
        "workloads",
        [flow, { ...flow, name: "other steps" }],
        {
            validation: [
                flowCheck,
                { ...flowCheck, source: { ...flow, name: "other steps" } },
            ],
        },
    );
    assert.match(
        operations.approveBlocker(two),
        /^workflow steps, other steps need a Graylog extractor first/,
    );
    const partial = proposal("workloads", [noLatency], {
        validation: [{ source: noLatency, status: "partial" }],
    });
    assert.equal(operations.approveBlocker(partial), "");
    assert.equal(
        operations.approveBlocker(proposal("workloads", [orders], [])),
        "",
    );
    assert.equal(
        operations.approveBlocker(proposal("monitors", [monitor], [])),
        "",
    );
});

test("a source proposal names what approval changes and removes", () => {
    const view = operations.proposalView(
        proposal("workloads", [orders, billing], {
            author_evidence: [{}, {}],
            validation: [],
            surprise: 1,
        }),
        {
            workloads: [
                { ...orders, query: "old" },
                { ...billing },
                { ...orders, name: "api · gone" },
            ],
            monitors: [],
        },
    );
    assert.deepEqual(
        view.sources.map((c) => c.change),
        ["changed", ""],
    );
    assert.deepEqual(
        view.removedSources.map((s) => s.name),
        ["api · gone"],
    );
    assert.deepEqual(JSON.parse(view.raw), { surprise: 1 });
    const decided = operations.proposalView(
        proposal("workloads", [], {}, "approved"),
        { workloads: [orders], monitors: [] },
    );
    assert.deepEqual(decided.removedSources, []);
});

test("a monitor proposal shows its monitors, reasons, additions and removals", () => {
    const other = { ...monitor, operation: "orders-api GET /orders" };
    const view = operations.proposalView(
        proposal(
            "monitors",
            [monitor],
            [
                { operation: monitor.operation, reason: "Slow since Monday" },
                { reason: "Pinned the busiest route", detail: "x" },
                "plain",
            ],
        ),
        { workloads: [], monitors: [other, { ...monitor, for: "5m" }] },
    );
    assert.equal(view.monitors[0].monitor.for, "10m");
    assert.equal(view.monitors[0].change, "changed");
    assert.equal(view.monitors[0].reason, "Slow since Monday");
    assert.equal(view.reason, "Pinned the busiest route");
    assert.deepEqual(
        view.removedMonitors.map((m) => m.operation),
        [other.operation],
    );
    assert.deepEqual(JSON.parse(view.raw), [{ detail: "x" }, "plain"]);
    assert.equal(
        operations.proposalView(proposal("monitors", [monitor], []), {
            workloads: [],
            monitors: [],
        }).raw,
        "",
    );
});

test("unrecognised evidence stays readable and empty evidence yields nothing", () => {
    assert.equal(operations.rawEvidenceText({}), "");
    assert.equal(operations.rawEvidenceText(undefined), "");
    assert.equal(operations.rawEvidenceText([1]), "[\n  1\n]");
    const view = operations.proposalView(
        proposal("workloads", [orders], {
            author_evidence: [{ coverage: { pct: 5 }, samples: [{ a: 1 }] }],
        }),
        { workloads: [], monitors: [] },
    );
    assert.deepEqual(JSON.parse(view.sources[0].raw), {
        coverage: { pct: 5 },
        samples: [{ a: 1 }],
    });
});

test("decided proposals show no new or changed badges and no removals", () => {
    const sources = operations.proposalView(
        proposal("workloads", [orders], {}, "approved"),
        {
            workloads: [
                { ...orders, query: "old" },
                { ...orders, name: "gone" },
            ],
            monitors: [],
        },
    );
    assert.equal(sources.sources[0].change, "");
    assert.deepEqual(sources.removedSources, []);
    const monitors = operations.proposalView(
        proposal("monitors", [monitor], [], "rejected"),
        {
            workloads: [],
            monitors: [
                { ...monitor, for: "5m" },
                { ...monitor, operation: "x" },
            ],
        },
    );
    assert.equal(monitors.monitors[0].change, "");
    assert.deepEqual(monitors.removedMonitors, []);
    const fresh = operations.proposalView(proposal("monitors", [monitor], []), {
        workloads: [],
        monitors: [],
    });
    assert.equal(fresh.monitors[0].change, "new");
});

test("an evidence author is not shown as the reason", () => {
    const view = operations.proposalView(
        proposal("workloads", [orders], {
            author_evidence: [{ author: "manual edit" }],
        }),
        { workloads: [], monitors: [] },
    );
    assert.equal(view.sources[0].reason, "");
    assert.deepEqual(JSON.parse(view.sources[0].raw), {
        author: "manual edit",
    });
});

test("the pending banner counts source proposals and picks the newest to approve", () => {
    const at = (id, created, kind = "workloads", status = "pending") => ({
        ...proposal(kind, [], [], status),
        id,
        created,
    });
    assert.equal(operations.pendingBanner([]), null);
    assert.equal(
        operations.pendingBanner([
            at("a", 1, "monitors"),
            at("b", 2, "workloads", "approved"),
        ]),
        null,
    );
    const one = operations.pendingBanner([at("a", 1), at("m", 5, "monitors")]);
    assert.equal(
        one.text,
        "1 proposal waiting · nothing takes effect until approved",
    );
    assert.equal(one.target.id, "a");
    assert.equal(one.replaces, 0);
    const several = operations.pendingBanner([
        at("a", 3),
        at("b", 9),
        at("c", 4),
    ]);
    assert.equal(
        several.text,
        "3 proposals waiting · nothing takes effect until approved",
    );
    assert.equal(several.target.id, "b");
    assert.equal(several.replaces, 2);
    assert.equal(
        operations.pendingBanner([at("m", 1, "monitors")], "monitors").target
            .id,
        "m",
    );
});

const NOW = 1_000_000;
const watched = (operation, rules = ["p95 > 1000ms"]) => ({
    ...monitor,
    source: "",
    operation,
    rules,
});
const checked = (operation, state, checks, age = 60) => ({
    operation,
    state,
    checked_at: NOW - age,
    count: 100,
    baseline_count: 80,
    checks: checks.map(([rule, s, value, since, note]) => ({
        rule,
        state: s,
        value,
        since: since ?? null,
        note: note ?? null,
    })),
});

test("check results read as words with the limit and how long it has held", () => {
    const text = (check) => operations.checkText(check, NOW);
    const p95 = { rule: "p95 > 1000ms", state: "breached", value: 2400 };
    assert.equal(
        text({ ...p95, since: NOW - 18 * 60 }),
        "p95 2.4s > 1s for 18m",
    );
    assert.equal(
        text({ rule: "p95 > 1000ms", state: "ok", value: 420 }),
        "p95 420ms ≤ 1s",
    );
    assert.equal(
        text({
            rule: "err > 2%",
            state: "pending",
            value: 6.1,
            since: NOW - 90,
        }),
        "err 6.1% > 2% for 1m",
    );
    assert.equal(
        text({
            rule: "traffic < 50%",
            state: "breached",
            value: 12,
            since: NOW - 7500,
        }),
        "traffic 12% of baseline < 50% for 2h 5m",
    );
    assert.equal(
        text({ rule: "traffic < 50%", state: "ok", value: 80 }),
        "traffic 80% of baseline ≥ 50%",
    );
    assert.equal(
        text({
            rule: "new error code",
            state: "breached",
            value: ["E42", "E7"],
            since: NOW - 30,
        }),
        "new error code E42, E7 for 30s",
    );
    assert.equal(
        text({ rule: "new error code", state: "ok", value: [] }),
        "no new error code",
    );
});

test("a check without a value says why instead of printing the value", () => {
    assert.equal(
        operations.checkText(
            {
                rule: "traffic < 50%",
                state: "unknown",
                value: null,
                note: "No nonzero seasonal traffic baseline",
            },
            NOW,
        ),
        "traffic < 50%: No nonzero seasonal traffic baseline",
    );
    assert.equal(
        operations.checkText(
            { rule: "err > 2%", state: "unknown", value: null },
            NOW,
        ),
        "err > 2%: no data",
    );
});

test("watch rows sort breaching, then pending, no data and ok, and mark the firing rule", () => {
    const rows = operations.watchRows(
        {
            workloads: [],
            monitors: [
                watched("a-api GET /ok"),
                watched("b-api GET /none"),
                watched("c-api GET /bad", ["p95 > 1000ms", "err > 2%"]),
                watched("d-api GET /stale"),
                watched("e-api GET /wait"),
                watched("f-api GET /unknown"),
            ],
            states: [
                checked("a-api GET /ok", "ok", [["p95 > 1000ms", "ok", 200]]),
                checked("c-api GET /bad", "breached", [
                    ["p95 > 1000ms", "ok", 200],
                    ["err > 2%", "breached", 6.1, NOW - 1080],
                ]),
                checked(
                    "d-api GET /stale",
                    "ok",
                    [["p95 > 1000ms", "ok", 200]],
                    3000,
                ),
                checked("e-api GET /wait", "pending", [
                    ["p95 > 1000ms", "pending", 1500, NOW - 60],
                ]),
                checked("f-api GET /unknown", "unknown", [
                    ["p95 > 1000ms", "unknown", null, null, "No latency field"],
                ]),
            ],
            proposals: [],
        },
        NOW,
    );
    assert.deepEqual(
        rows.map((r) => [r.monitor.operation, r.group]),
        [
            ["c-api GET /bad", "breaching"],
            ["e-api GET /wait", "pending"],
            ["b-api GET /none", "nodata"],
            ["d-api GET /stale", "nodata"],
            ["f-api GET /unknown", "nodata"],
            ["a-api GET /ok", "ok"],
        ],
    );
    const bad = rows[0];
    assert.deepEqual(bad.rules, [
        { text: "p95 > 1000ms", hit: false },
        { text: "err > 2%", hit: true },
    ]);
    assert.deepEqual(bad.findings, ["err 6.1% > 2% for 18m"]);
    assert.equal(bad.title, "GET /bad");
    assert.equal(bad.service, "c-api");
    assert.deepEqual(rows[2].findings, ["awaiting the first check"]);
    assert.match(rows[3].findings[0], /stale/);
    assert.deepEqual(rows[4].findings, ["p95 > 1000ms: No latency field"]);
    assert.deepEqual(rows[5].findings, []);
    assert.equal(bad.baseline, "same time yesterday · 80 requests");
});

test("the status line counts each group and the newest check", () => {
    const rows = operations.watchRows(
        {
            workloads: [],
            monitors: [
                watched("a-api GET /1"),
                watched("a-api GET /2"),
                watched("a-api GET /3"),
            ],
            states: [
                checked("a-api GET /1", "ok", [["p95 > 1000ms", "ok", 1]], 300),
                checked(
                    "a-api GET /2",
                    "breached",
                    [["p95 > 1000ms", "breached", 2000, NOW]],
                    20,
                ),
            ],
            proposals: [],
        },
        NOW,
    );
    assert.deepEqual(operations.watchStatus(rows), {
        breaching: 1,
        pending: 0,
        ok: 1,
        noData: 1,
        lastCheck: NOW - 20,
    });
    assert.equal(operations.watchStatus([]).lastCheck, null);
});

test("monitor proposals list only what differs and mark monitors waiting for removal", () => {
    const keep = watched("a-api GET /keep");
    const gone = watched("a-api GET /gone");
    const edit = watched("a-api GET /edit");
    const data = {
        workloads: [],
        monitors: [keep, gone, edit],
        states: [],
        proposals: [
            {
                ...proposal(
                    "monitors",
                    [
                        keep,
                        { ...edit, rules: ["err > 5%"] },
                        watched("a-api POST /new", ["err > 1%"]),
                    ],
                    [
                        {
                            operation: "a-api POST /new",
                            reason: "Errors doubled",
                        },
                    ],
                ),
                id: "p9",
            },
            { ...proposal("monitors", [], [], "rejected"), id: "p8" },
        ],
    };
    const [only, ...none] = operations.monitorProposals(data);
    assert.equal(none.length, 0);
    assert.equal(only.proposal.id, "p9");
    assert.deepEqual(
        only.rows.map((r) => [
            r.change,
            r.monitor.operation,
            r.title,
            r.reason,
        ]),
        [
            ["new", "a-api POST /new", "POST /new", "Errors doubled"],
            ["changed", "a-api GET /edit", "GET /edit", ""],
            ["removed", "a-api GET /gone", "GET /gone", ""],
        ],
    );
    const rows = operations.watchRows(data, NOW);
    assert.deepEqual(
        rows.map((r) => [r.monitor.operation, r.removal]),
        [
            ["a-api GET /edit", false],
            ["a-api GET /gone", true],
            ["a-api GET /keep", false],
        ],
    );
});

test("operation keys split into service, method and route by the source's roles", () => {
    const split = (key, fields) =>
        operations.splitOperation(key, fields && { ...orders, fields });
    assert.deepEqual(
        split("orders-api POST /orders/{id}/pay", {
            service: "a",
            method: "b",
            operation: "c",
        }),
        { service: "orders-api", method: "POST", route: "/orders/{id}/pay" },
    );
    assert.deepEqual(
        split('"orders api" GET /a b', { service: "a", operation: "c" }),
        {
            service: "orders api",
            method: "",
            route: "GET /a b",
        },
    );
    assert.deepEqual(split("/only/route", { operation: "c" }), {
        service: "",
        method: "",
        route: "/only/route",
    });
    assert.deepEqual(split("orders-api POST /pay"), {
        service: "orders-api",
        method: "POST",
        route: "/pay",
    });
    assert.deepEqual(split("GET /pay"), {
        service: "",
        method: "GET",
        route: "/pay",
    });
    assert.deepEqual(split("orders-api /pay"), {
        service: "orders-api",
        method: "",
        route: "/pay",
    });
});

test("a stale check does not mark rules as firing", () => {
    const [row] = operations.watchRows(
        {
            workloads: [],
            monitors: [watched("a-api GET /old", ["p95 > 1000ms"])],
            states: [
                checked(
                    "a-api GET /old",
                    "breached",
                    [["p95 > 1000ms", "breached", 2400, NOW - 3000]],
                    3000,
                ),
            ],
            proposals: [],
        },
        NOW,
    );
    assert.equal(row.group, "nodata");
    assert.deepEqual(row.rules, [{ text: "p95 > 1000ms", hit: false }]);
    assert.match(row.findings[0], /stale/);
});

test("the p95 limit is suggested at 1.5 times the current p95, in steps of 100ms", () => {
    assert.equal(operations.suggestP95(800), 1200);
    assert.equal(operations.suggestP95(2400), 3600);
    assert.equal(operations.suggestP95(30), 100);
    assert.equal(operations.suggestP95(null), 1000);
    assert.equal(operations.suggestP95(undefined), 1000);
});

test("a new monitor starts with p95 and error rate, the p95 limit taken from the operation", () => {
    const form = operations.monitorForm(undefined, 2000);
    assert.deepEqual(operations.formRules(form), {
        rules: ["p95 > 3000ms", "err > 2%"],
        window: "10m",
        error: "",
    });
    assert.equal(form.baseline, "1d");
});

test("a source without a latency field does not start a monitor with p95", () => {
    const form = operations.monitorForm(undefined, 2000, false);
    assert.equal(form.p95.on, false);
    assert.deepEqual(operations.formRules(form).rules, ["err > 2%"]);
    assert.equal(
        operations.lacksLatency([orders, noLatency], "api · billing"),
        true,
    );
    assert.equal(
        operations.lacksLatency([orders, noLatency], "api · orders"),
        false,
    );
    // a source that is not named or not listed is not known to lack one
    assert.equal(operations.lacksLatency([orders, noLatency], ""), false);
    assert.equal(operations.lacksLatency([], "api · orders"), false);
});

test("the backtest line says when the monitor would have fired, or that it would not", () => {
    const at = (h, m, day = 27) => Date.UTC(2026, 10, day, h, m);
    const now = at(15, 0);
    const result = {
        windows: 288,
        window_s: 300,
        timezone: "UTC",
        fired: [
            { start: at(9, 40), duration_s: 1080 },
            { start: at(13, 5, 26), duration_s: 1860 },
        ],
        fired_count: 2,
        no_data_windows: 0,
        skipped: [],
    };
    const basis =
        'Windows are 5m on the clock, so a live check may differ slightly. A time is when it would have fired, after the monitor\'s "for" delay; a duration counts the checks that fired. Times are in UTC time.';
    assert.deepEqual(operations.backtestSummary(result, now), {
        fired: true,
        text: "would have fired 2 times (09:40 for 18m, yesterday 13:05 for 31m)",
        notes: [],
        basis,
    });
    const quiet = {
        ...result,
        fired: [],
        fired_count: 0,
        no_data_windows: 12,
        skipped: [
            {
                rule: "p95 > 1000ms",
                reason: "the source has no latency field",
            },
        ],
    };
    const summary = operations.backtestSummary(quiet, now);
    assert.equal(summary.text, "would not have fired");
    assert.deepEqual(summary.notes, [
        "p95 > 1000ms was not tested: the source has no latency field.",
        "12 of 288 5m windows had no requests.",
    ]);
    const many = { ...result, fired: [result.fired[0]], fired_count: 1 + 20 };
    assert.equal(
        operations.backtestSummary(many, now).text,
        "would have fired 21 times (09:40 for 18m, and 20 more)",
    );
    const going = {
        ...result,
        fired: [{ start: at(14, 50), duration_s: 600, ongoing: true }],
        fired_count: 1,
    };
    assert.equal(
        operations.backtestSummary(going, now).text,
        "would have fired 1 time (14:50 for 10m, still firing)",
    );
});

test("backtest times follow the instance's zone, else the browser's, and say which", () => {
    const result = {
        windows: 288,
        window_s: 300,
        timezone: "Asia/Ho_Chi_Minh",
        fired: [{ start: Date.UTC(2026, 10, 27, 9, 40), duration_s: 300 }],
        fired_count: 1,
        no_data_windows: 0,
        skipped: [],
    };
    const now = Date.UTC(2026, 10, 27, 15, 0);
    const there = operations.backtestSummary(result, now);
    assert.match(there.text, /\(16:40 for 5m\)/);
    assert.match(there.basis, /Times are in Asia\/Ho_Chi_Minh time\.$/);
    for (const timezone of [undefined, "Not/AZone"]) {
        const browser = operations.backtestSummary(
            { ...result, timezone },
            now,
        );
        assert.match(browser.basis, /Times are in your browser's time zone\.$/);
    }
});

test("a monitor's rules fill the form and build back into the same rule strings", () => {
    const rules = [
        "p95 > 1.5s",
        "err > 0.5%",
        "traffic < 30%",
        "new error code",
    ];
    const form = operations.monitorForm(
        { ...watched("a-api GET /x", rules), for: "1h30m", baseline: "7d" },
        500,
    );
    assert.deepEqual(form.p95, { on: true, value: "1500" });
    assert.deepEqual(form.traffic, { on: true, value: "30" });
    assert.equal(form.newCode, true);
    assert.equal(form.minutes, "90");
    assert.equal(form.baseline, "7d");
    assert.deepEqual(operations.formRules(form), {
        rules: [
            "p95 > 1500ms",
            "err > 0.5%",
            "traffic < 30%",
            "new error code",
        ],
        window: "90m",
        error: "",
    });
    // rules the monitor does not have stay off, with their defaults ready
    const only = operations.monitorForm(watched("a-api GET /x", ["err > 5%"]));
    assert.equal(only.p95.on, false);
    assert.deepEqual(operations.formRules(only).rules, ["err > 5%"]);
});

test("the form explains what the server would refuse", () => {
    const base = operations.monitorForm(undefined, 500);
    const error = (patch) => operations.formRules({ ...base, ...patch }).error;
    assert.match(
        error({
            p95: { on: false, value: "1" },
            err: { on: false, value: "1" },
        }),
        /at least one rule/,
    );
    assert.match(error({ p95: { on: true, value: "0" } }), /p95/);
    assert.match(error({ p95: { on: true, value: "" } }), /p95/);
    assert.match(error({ err: { on: true, value: "101" } }), /error rate/);
    assert.match(error({ traffic: { on: true, value: "-5" } }), /Traffic/);
    assert.match(error({ minutes: "0" }), /1 to 1440/);
    assert.match(error({ minutes: "1441" }), /1 to 1440/);
    assert.equal(error({ minutes: "1440" }), "");
    // a rule that is switched off is not checked
    assert.equal(error({ traffic: { on: false, value: "x" } }), "");
});

test("operations of the breakdown are grouped by service and always include the one being edited", () => {
    const row = (key, p95) => ({
        key,
        service: "",
        method: "",
        operation: "",
        query: null,
        count: 1,
        latency_ms: { p50: null, p95, p99: null },
        raw_values: [],
    });
    const answer = {
        configured: true,
        sources: [
            {
                source: "api",
                kind: "api",
                rows: [
                    row("orders-api POST /pay", 300),
                    row("billing-api GET /invoices", null),
                    row("orders-api GET /list", 120),
                ],
                more: false,
            },
        ],
    };
    const choices = operations.operationChoices(answer, [], {
        operation: "orders-api GET /gone",
        source: "api",
    });
    assert.deepEqual(
        choices.map((c) => [c.service, c.operations.map((o) => o.title)]),
        [
            ["billing-api", ["GET /invoices"]],
            ["orders-api", ["GET /gone", "GET /list", "POST /pay"]],
        ],
    );
    const pay = choices[1].operations.find((o) => o.title === "POST /pay");
    assert.deepEqual(pay, {
        key: "orders-api POST /pay",
        source: "api",
        title: "POST /pay",
        p95: 300,
    });
    assert.deepEqual(operations.operationChoices(null, []), []);
});

test("one dialog opens for an operation key and its source", () => {
    operations.openMonitor("acme/prod", "orders-api GET /list", "api");
    assert.deepEqual(operations.monitorDialog.value, {
        instance: "acme/prod",
        operation: "orders-api GET /list",
        source: "api",
    });
    operations.openMonitor("acme/prod");
    assert.deepEqual(operations.monitorDialog.value, {
        instance: "acme/prod",
        operation: "",
        source: "",
    });
});

test("a window the form cannot show in whole minutes is kept as it is and sent back", () => {
    const form = (window) =>
        operations.monitorForm({ ...watched("a-api GET /x"), for: window });
    for (const window of ["45s", "90s", "90", "2 hours", "7 days", "2d"]) {
        const kept = form(window);
        assert.equal(kept.keepWindow, window, window);
        assert.equal(operations.formRules(kept).window, window, window);
        assert.equal(operations.formRules(kept).error, "", window);
    }
    for (const [window, minutes] of [
        ["10m", "10"],
        ["120s", "2"],
        ["1h30m", "90"],
        ["1d", "1440"],
    ]) {
        const shown = form(window);
        assert.equal(shown.keepWindow, "", window);
        assert.equal(shown.minutes, minutes, window);
    }
    // typing minutes replaces the kept window
    const typed = { ...form("2 hours"), keepWindow: "", minutes: "30" };
    assert.equal(operations.formRules(typed).window, "30m");
});

test("removingOperations lists the operations that pending proposals stop watching", () => {
    const keep = watched("a-api GET /keep");
    const gone = watched("a-api GET /gone");
    const data = (status) => ({
        workloads: [],
        monitors: [keep, gone],
        proposals: [proposal("monitors", [keep], [], status)],
    });
    assert.deepEqual(
        [
            ...operations.removingOperations(
                operations.monitorProposals(data("pending")),
            ),
        ],
        ["a-api GET /gone"],
    );
    assert.equal(
        operations.removingOperations(
            operations.monitorProposals(data("approved")),
        ).size,
        0,
    );
    assert.equal(operations.removingOperations([]).size, 0);
});

test("a pin is filled for an active monitor of the same key and source, dashed for a proposal", () => {
    const bound = { ...watched("a-api GET /x"), source: "api" };
    const loose = watched("a-api GET /y");
    const proposals = operations.monitorProposals({
        workloads: [],
        monitors: [bound, loose],
        proposals: [
            proposal(
                "monitors",
                [
                    bound,
                    watched("a-api GET /z"),
                    { ...loose, rules: ["err > 1%"] },
                ],
                [],
            ),
        ],
    });
    const pin = (key, source) =>
        operations.pinState([bound, loose], proposals, key, source).state;
    assert.equal(pin("a-api GET /x", "api"), "on");
    // the same key under another source is another operation
    assert.equal(pin("a-api GET /x", "worker"), "off");
    // a monitor resolved from matching logs matches whichever source lists the key
    assert.equal(pin("a-api GET /y", "api"), "on");
    assert.equal(pin("a-api GET /y", "worker"), "on");
    assert.equal(pin("a-api GET /z", "api"), "pending");
    assert.equal(pin("a-api GET /other", "api"), "off");
    assert.match(
        operations.pinState([bound], [], "a-api GET /x", "api").text,
        /^Monitored: edit/,
    );
});

test("a pin shows that a removal waits for approval and that an approved proposal no longer counts", () => {
    const active = watched("a-api GET /x");
    const waiting = operations.monitorProposals({
        workloads: [],
        monitors: [active],
        proposals: [proposal("monitors", [], [])],
    });
    const pin = operations.pinState([active], waiting, "a-api GET /x", "api");
    assert.equal(pin.state, "on");
    assert.equal(pin.removal, true);
    assert.match(pin.text, /removal waiting/);
    // a decided proposal is not listed, so it no longer marks a pin
    const decided = operations.monitorProposals({
        workloads: [],
        monitors: [],
        proposals: [proposal("monitors", [active], [], "rejected")],
    });
    assert.equal(
        operations.pinState([], decided, "a-api GET /x", "api").state,
        "off",
    );
});

test("the p95 suggested for an operation comes from the chosen source", () => {
    const row = (p95) => ({
        key: "a-api GET /x",
        service: "",
        method: "",
        operation: "",
        query: null,
        count: 1,
        latency_ms: { p50: null, p95, p99: null },
        raw_values: [],
    });
    const answer = {
        configured: true,
        sources: [
            { source: "api", kind: "api", rows: [row(300)], more: false },
            { source: "worker", kind: "api", rows: [row(900)], more: false },
        ],
    };
    assert.equal(
        operations.operationP95(answer, "a-api GET /x", "worker"),
        900,
    );
    assert.equal(operations.operationP95(answer, "a-api GET /x", "api"), 300);
    assert.equal(operations.operationP95(answer, "a-api GET /x"), 300);
    assert.equal(
        operations.operationP95(answer, "a-api GET /none", "api"),
        undefined,
    );
    assert.equal(operations.operationP95(null, "a-api GET /x"), undefined);
});

test("an active monitor with a pending edit keeps a filled pin marked as waiting", () => {
    const active = watched("a-api GET /x", ["p95 > 1000ms"]);
    const proposals = operations.monitorProposals({
        workloads: [],
        monitors: [active],
        proposals: [
            proposal("monitors", [{ ...active, rules: ["p95 > 2000ms"] }], []),
        ],
    });
    const pin = operations.pinState([active], proposals, "a-api GET /x", "api");
    assert.equal(pin.state, "on");
    assert.equal(pin.edit, true);
    assert.equal(pin.removal, false);
    assert.match(pin.text, /edit waiting for approval/);
    // without a proposal the pin is plain
    assert.equal(
        operations.pinState([active], [], "a-api GET /x", "api").edit,
        false,
    );
});

test("the dialog starts from what a pending proposal would make of the monitor", () => {
    const active = watched("a-api GET /x", ["p95 > 1000ms"]);
    const edited = { ...active, rules: ["p95 > 2000ms"] };
    const added = watched("a-api POST /new", ["err > 1%"]);
    const other = watched("a-api GET /other");
    const data = {
        workloads: [],
        monitors: [active, other],
        proposals: [
            { ...proposal("monitors", [edited, added, other], []), id: "p5" },
        ],
    };
    const proposals = operations.monitorProposals(data);
    const start = (key) =>
        operations.dialogMonitor(data.monitors, proposals, key, "api");
    // an edit to an active monitor: the proposed rules, the active monitor kept for Remove
    assert.deepEqual(start("a-api GET /x").monitor.rules, ["p95 > 2000ms"]);
    assert.equal(start("a-api GET /x").active, active);
    assert.equal(start("a-api GET /x").pending.proposal.id, "p5");
    // a monitor that only exists in the proposal
    assert.deepEqual(start("a-api POST /new").monitor.rules, ["err > 1%"]);
    assert.equal(start("a-api POST /new").active, undefined);
    // unchanged monitors and unknown operations
    assert.equal(start("a-api GET /other").monitor, other);
    assert.equal(start("a-api GET /other").pending, undefined);
    assert.deepEqual(start("a-api GET /none"), {
        monitor: undefined,
        active: undefined,
        pending: undefined,
    });
});

test("a pending proposal is replaced only when it holds nothing but this operation", () => {
    const active = watched("a-api GET /x");
    const other = watched("a-api GET /other");
    const build = (payload, id = "p1", created = 1) =>
        operations.monitorProposals({
            workloads: [],
            monitors: [active, other],
            proposals: [{ ...proposal("monitors", payload, []), id, created }],
        });
    const alone = (proposals) =>
        operations.pendingEdit(proposals, "a-api GET /x", "api")?.alone;
    // active list [x, other]: this proposal changes x and keeps other as it is
    assert.equal(
        alone(build([{ ...active, rules: ["err > 5%"] }, other])),
        true,
    );
    // it also adds another operation
    assert.equal(
        alone(
            build([
                { ...active, rules: ["err > 5%"] },
                other,
                watched("a-api GET /more"),
            ]),
        ),
        false,
    );
    // it also removes another operation
    assert.equal(alone(build([{ ...active, rules: ["err > 5%"] }])), false);
    // nothing pending for this operation, or only its removal
    assert.equal(alone(build([active, other])), undefined);
    assert.equal(alone(build([other])), undefined);
    // the newest proposal for the operation wins
    const two = operations.monitorProposals({
        workloads: [],
        monitors: [active],
        proposals: [
            {
                ...proposal(
                    "monitors",
                    [{ ...active, rules: ["err > 1%"] }],
                    [],
                ),
                id: "old",
                created: 1,
            },
            {
                ...proposal(
                    "monitors",
                    [{ ...active, rules: ["err > 2%"] }],
                    [],
                ),
                id: "new",
                created: 2,
            },
        ],
    });
    assert.equal(
        operations.pendingEdit(two, "a-api GET /x", "api").proposal.id,
        "new",
    );
});

test("a removal waiting for approval is matched by key and source", () => {
    const bound = { ...watched("a-api GET /x"), source: "api" };
    const proposals = operations.monitorProposals({
        workloads: [],
        monitors: [bound],
        proposals: [proposal("monitors", [], [])],
    });
    assert.equal(operations.isRemoving(proposals, "a-api GET /x", "api"), true);
    assert.equal(
        operations.isRemoving(proposals, "a-api GET /x", "worker"),
        false,
    );
    assert.equal(
        operations.isRemoving(proposals, "a-api GET /y", "api"),
        false,
    );
    assert.equal(operations.isRemoving([], "a-api GET /x", "api"), false);
});

test("the config preview is requested for one proposal of one environment", async () => {
    const path = operations.configPreviewPath("acme/prod", "abc 123");
    assert.equal(
        path,
        "/api/operations/preview?instance=acme%2Fprod&id=abc+123",
    );
    const calls = [];
    globalThis.fetch = async (url) => {
        calls.push(String(url));
        return new Response(JSON.stringify({ toml: "[[a]]\n" }), {
            headers: { "content-type": "application/json" },
        });
    };
    assert.equal(
        await operations.loadConfigPreview("acme/prod", "abc"),
        "[[a]]\n",
    );
    assert.deepEqual(calls, [
        "/api/operations/preview?instance=acme%2Fprod&id=abc",
    ]);
});

test("the sort of the operations table is kept in the address, the default is not", () => {
    const apply = (search) => {
        router.applyRoute({
            page: "operations",
            sub: [],
            query: new URLSearchParams(search),
        });
        return operations.operationPick.value.sort;
    };
    assert.equal(apply("service=orders-api&sort=err"), "err");
    assert.equal(
        new URL(
            router.pagePath("operations"),
            "https://admin.test",
        ).searchParams.get("sort"),
        "err",
    );
    assert.equal(apply("sort=p95"), "p95");
    assert.equal(apply("sort=rpm"), "");
    assert.equal(apply("sort=nonsense"), "");
    operations.pickOperation({ sort: "err" });
    assert.equal(operations.operationPick.value.sort, "err");
    operations.pickOperation({ sort: "" });
    assert.ok(
        !new URL(
            router.pagePath("operations"),
            "https://admin.test",
        ).searchParams.has("sort"),
    );
});

const line = (source, key, count, errors, p95) => ({
    source,
    kind: "api",
    row: {
        key,
        service: "orders-api",
        method: "GET",
        operation: key,
        query: "q",
        count,
        errors,
        error_pct:
            errors == null ? null : Math.round((10000 * errors) / count) / 100,
        latency_ms: { p50: null, p95, p99: null },
        raw_values: [],
    },
});

test("operationLines flattens every source of an answer", () => {
    const rows = [line("Gateway", "/a", 10).row, line("Gateway", "/b", 5).row];
    const lines = operations.operationLines({
        configured: true,
        sources: [
            { source: "Gateway", kind: "api", rows, more: false },
            {
                source: "Events",
                kind: "consumer",
                rows: [rows[0]],
                more: false,
            },
        ],
    });
    assert.deepEqual(
        lines.map((l) => [l.source, l.kind, l.row.key]),
        [
            ["Gateway", "api", "/a"],
            ["Gateway", "api", "/b"],
            ["Events", "consumer", "/a"],
        ],
    );
    assert.deepEqual(operations.operationLines(null), []);
});

test("window length and requests per minute", () => {
    assert.equal(operations.windowMinutes("15m"), 15);
    assert.equal(operations.windowMinutes("1h"), 60);
    assert.equal(operations.windowMinutes("24h"), 1440);
    assert.equal(operations.windowMinutes("7d"), 10080);
    assert.equal(operations.windowMinutes("soon"), 0);
    assert.equal(operations.requestsPerMinute(120, "1h"), 2);
    assert.equal(operations.requestsPerMinute(1440, "24h"), 1);
    assert.equal(operations.requestsPerMinute(5, "soon"), null);
    assert.equal(operations.fmtRate(null), "—");
    assert.equal(operations.fmtRate(0), "0");
    assert.equal(operations.fmtRate(0.0833), "0.08");
    assert.equal(operations.fmtRate(0.01), "0.01");
    assert.equal(operations.fmtRate(0.004), "<0.01");
    assert.equal(operations.fmtRate(12.34), "12.3");
    assert.equal(operations.fmtRate(1234.5), "1235");
});

test("error and p95 tones change at 1 and 2 percent and at 500 and 1000 ms", () => {
    const tones = (fn, values) => values.map(fn);
    assert.deepEqual(
        tones(operations.errorTone, [null, undefined, 0, 0.99, 1, 1.99, 2, 40]),
        ["", "", "", "", "warn", "warn", "bad", "bad"],
    );
    assert.deepEqual(
        tones(operations.p95Tone, [null, 0, 499, 500, 999, 1000, 4000]),
        ["", "", "", "warn", "warn", "bad", "bad"],
    );
});

test("sortOperations puts the largest first, lines without the value last, and does not change its input", () => {
    const lines = [
        line("Gateway", "/low", 10, 0, 100),
        line("Gateway", "/busy", 500, 5, 900),
        line("Events", "/err", 50, 10, null),
        line("Gateway", "/slow", 20, null, 3000),
    ];
    const keys = (sort) =>
        operations.sortOperations(lines, sort).map((l) => l.row.key);
    assert.deepEqual(keys(""), ["/busy", "/err", "/slow", "/low"]);
    assert.deepEqual(keys("rpm"), keys(""));
    assert.deepEqual(keys("err"), ["/err", "/busy", "/low", "/slow"]);
    assert.deepEqual(keys("p95"), ["/slow", "/busy", "/low", "/err"]);
    assert.deepEqual(
        lines.map((l) => l.row.key),
        ["/low", "/busy", "/err", "/slow"],
    );
    const ties = [
        line("Gateway", "/b", 5, 1, 100),
        line("Gateway", "/a", 5, 1, 100),
        line("Gateway", "/c", 9, 1, 100),
    ];
    assert.deepEqual(
        operations.sortOperations(ties, "p95").map((l) => l.row.key),
        ["/c", "/a", "/b"],
    );
});

test("operationSummary of one source adds its requests, weighs errors by requests and takes the slowest p95", () => {
    const lines = [
        line("Gateway", "/a", 600, 6, 800),
        line("Gateway", "/b", 300, 12, 2500),
    ];
    assert.deepEqual(operations.operationSummary(lines, "1h"), {
        sources: [{ source: "Gateway", rpm: 900 / 60, errorPct: 2 }],
        p95: { value: 2500, source: "Gateway" },
        operations: 2,
    });
    assert.deepEqual(operations.operationSummary([], "1h"), {
        sources: [],
        p95: null,
        operations: 0,
    });
    assert.deepEqual(
        operations.operationSummary(
            [line("Events", "/c", 100, null, null)],
            "15m",
        ),
        {
            sources: [{ source: "Events", rpm: 100 / 15, errorPct: null }],
            p95: null,
            operations: 1,
        },
    );
});

test("operationSummary keeps sources apart: no total over sources that may log the same requests", () => {
    const lines = [
        line("Gateway", "/a", 600, 6, 800),
        line("Gateway", "/b", 300, 12, 1200),
        line("In-service", "/a", 600, 30, 2500),
        line("Events", "/a", 60, null, null),
    ];
    const summary = operations.operationSummary(lines, "1h");
    assert.deepEqual(summary.sources, [
        { source: "Gateway", rpm: 15, errorPct: 2 },
        { source: "In-service", rpm: 10, errorPct: 5 },
        { source: "Events", rpm: 1, errorPct: null },
    ]);
    assert.deepEqual(summary.p95, { value: 2500, source: "In-service" });
    // /a is logged by three sources, /b by one
    assert.equal(summary.operations, 2);
});

test("the address of an operation keeps its service, route, method and source, and showOperation leaves the sort", () => {
    router.applyRoute({
        page: "operations",
        sub: [],
        query: new URLSearchParams(
            "instance=acme%2Fprod&service=orders-api&parent=%2Forders&method=GET&source=Gateway&range=24h",
        ),
    });
    const pick = operations.operationPick.value;
    assert.deepEqual(
        [pick.instance, pick.service, pick.parent, pick.method, pick.source],
        ["acme/prod", "orders-api", "/orders", "GET", "Gateway"],
    );
    const link = new URL(router.pagePath("operations"), "https://admin.test");
    assert.equal(link.searchParams.get("source"), "Gateway");
    assert.equal(link.searchParams.get("parent"), "/orders");
    operations.pickOperation({ parent: "", method: "", source: "" });
    const back = new URL(router.pagePath("operations"), "https://admin.test");
    assert.deepEqual([...back.searchParams.keys()].sort(), [
        "instance",
        "range",
        "service",
    ]);
});

const withMethod = (
    source,
    operation,
    method,
    count = 10,
    service = "orders-api",
) => {
    const l = line(source, operation, count, 0, 100);
    return { ...l, row: { ...l.row, method, service } };
};

test("operationSummary counts a route once whether its method is missing, null or empty", () => {
    const lines = [
        withMethod("Events", "/orders", "", 10),
        withMethod("Other", "/orders", null, 10),
        withMethod("Gateway", "/orders", undefined, 10),
        withMethod("Gateway", "/orders", "GET", 10),
    ];
    assert.equal(operations.operationSummary(lines, "1h").operations, 2);
});

test("monitorGroup finds the active monitor of an operation and how its last check reads", () => {
    const now = Date.now() / 1000;
    const state = (operation, s, age = 60) => ({
        ...checked(operation, s, []),
        checked_at: now - age,
    });
    const data = {
        monitors: [
            { ...watched("orders-api GET /orders"), source: "Gateway" },
            watched("orders-api GET /slow"),
        ],
        states: [
            state("orders-api GET /orders", "breached"),
            state("orders-api GET /slow", "ok", 3000),
        ],
    };
    const found = operations.monitorGroup(
        data,
        "orders-api GET /orders",
        "Gateway",
        now,
    );
    assert.equal(found.group, "breaching");
    assert.equal(found.label, "Breached");
    assert.equal(
        operations.monitorGroup(data, "orders-api GET /orders", "Other", now),
        null,
    );
    assert.equal(
        operations.monitorGroup(data, "orders-api GET /none", "Gateway", now),
        null,
    );
    // an unbound monitor matches any source; an old check says nothing about now
    const stale = operations.monitorGroup(
        data,
        "orders-api GET /slow",
        "Gateway",
        now,
    );
    assert.equal(stale.group, "nodata");
    assert.equal(stale.label, "Stale · check unavailable");
    assert.equal(
        operations.monitorGroup(
            { monitors: data.monitors, states: [] },
            "orders-api GET /orders",
            "Gateway",
            now,
        ).label,
        "Awaiting first check",
    );
});

test("functionBars scales each bar to the largest total time and leaves rows without a total empty", () => {
    const fn = (name, sum) => ({
        ...line("Functions", name, 4, 0, 10).row,
        sum_ms: sum,
    });
    const bars = operations.functionBars([
        fn("A->a", 400),
        fn("B->b", 100),
        fn("C->c", undefined),
    ]);
    assert.deepEqual(
        bars.map((b) => b.width),
        [100, 25, 0],
    );
    assert.deepEqual(operations.functionBars([]), []);
    assert.deepEqual(
        operations.functionBars([fn("Z->z", 0)]).map((b) => b.width),
        [0],
    );
});

const callRow = (name, depth, p95, calls, hot, caller = null) => ({
    ...line("Functions", name, 4, 0, 10).row,
    function: name,
    caller,
    depth,
    latency_ms: { p50: null, p95, p99: null },
    calls_per_request: calls,
    hot,
});

test("functionBars carries depth, calls per request and the hot mark of each row", () => {
    const [top, leaf, rare, flat] = operations.functionBars([
        callRow("A->a", 0, 900, 1, true),
        callRow("B->b", 2, 600, 2.14, true, "A->a"),
        callRow("C->c", 1, 5, 0.04, false, "A->a"),
        { ...callRow("D->d", 0, 5, null, false), depth: undefined },
    ]);
    assert.deepEqual([top.depth, top.calls, top.hot], [0, "1×", true]);
    assert.deepEqual([leaf.depth, leaf.calls, leaf.hot], [2, "2.1×", true]);
    assert.equal(rare.calls, "<0.1×");
    assert.deepEqual([flat.depth, flat.calls, flat.hot], [0, "—", false]);
    assert.equal(operations.fmtCalls(2.96), "3×");
    assert.equal(operations.fmtCalls(0), "0×");
});

test("hottestFunction names the hot function with the largest p95", () => {
    // The server marks only the deepest hot functions
    const rows = [
        callRow("Controller->pay", 0, 2410, 1, false),
        callRow("Payment->charge", 1, 1980, 1, false, "Controller->pay"),
        callRow("Fraud->score", 2, 1720, 1, true, "Payment->charge"),
        callRow("Ledger->post", 2, 140, 1, false, "Payment->charge"),
        callRow("Repo->save", 1, 1300, 2.1, true, "Controller->pay"),
    ];
    const hot = operations.hottestFunction(rows, 2410);
    assert.equal(hot.row.function, "Fraud->score");
    assert.equal(hot.row.caller, "Payment->charge");
    assert.equal(hot.share, 71);
    // An unknown parent p95 gives no share
    assert.equal(operations.hottestFunction(rows, null).share, null);
    // A flat list: the larger p95 of the hot rows wins
    const flat = [
        callRow("X->x", 0, 300, 1, true),
        callRow("Y->y", 0, 800, 1, true),
        callRow("Z->z", 0, 900, 1, false),
    ];
    assert.equal(operations.hottestFunction(flat, 1000).row.function, "Y->y");
    assert.equal(
        operations.hottestFunction([callRow("Z->z", 0, 10, 1, false)], 1000),
        null,
    );
    assert.equal(operations.hottestFunction([], 1000), null);
});

test("watch rows carry the method and route read from the key, with the source when the monitor has one", () => {
    const source = {
        name: "Gateway",
        kind: "api",
        query: "q",
        fields: { service: "svc", method: "m", operation: "op" },
        latency_unit: "ms",
        normalize: true,
    };
    const [unbound, bound] = operations.watchRows(
        {
            workloads: [source],
            monitors: [
                {
                    ...watched("orders-api GET /orders/{id}"),
                    source: "Gateway",
                },
                watched("GET /health"),
            ],
            states: [],
            proposals: [],
        },
        NOW,
    );
    assert.deepEqual(
        [bound.service, bound.method, bound.route],
        ["orders-api", "GET", "/orders/{id}"],
    );
    assert.deepEqual(
        [unbound.service, unbound.method, unbound.route],
        ["", "GET", "/health"],
    );
});

test("p95Limit reads the lowest p95 rule of a monitor in milliseconds, whatever its unit", () => {
    const limit = (...rules) => operations.p95Limit(watched("x", rules));
    assert.equal(limit("p95 > 1000ms"), 1000);
    assert.equal(limit("err > 2%", "p95 > 1.5s"), 1500);
    assert.equal(limit("p95 > 2s", "p95 > 800ms"), 800);
    assert.equal(limit("err > 2%", "traffic < 50%", "new error code"), null);
    assert.equal(limit(), null);
});

test("breachStart is the earliest failing check that says since when", () => {
    const start = (checks) =>
        operations.breachStart(checked("x", "breached", checks));
    assert.equal(
        start([
            ["p95 > 1000ms", "breached", 2400, NOW - 600],
            ["err > 2%", "breached", 3, NOW - 1200],
            ["traffic < 50%", "ok", 90, NOW - 5000],
        ]),
        (NOW - 1200) * 1000,
    );
    assert.equal(start([["p95 > 1000ms", "breached", 2400]]), null);
    assert.equal(start([["p95 > 1000ms", "unknown", null, NOW - 60]]), null);
    assert.equal(operations.breachStart(undefined), null);
});

const MINUTE = 60_000;
const bucket = (minute, count, p95, errors = 0) => ({
    t: 1_700_000_000_000 + minute * MINUTE,
    count,
    errors,
    latency_ms: p95 == null ? null : { p50: p95 / 4, p95, p99: p95 * 1.5 },
});
const chartOf = (buckets, extra = {}) =>
    operations.seriesChart(buckets, {
        intervalS: 60,
        limit: null,
        breachFrom: null,
        label: (t) => `t${(t - 1_700_000_000_000) / MINUTE}`,
        ...extra,
    });

test("seriesChart draws one line per percentile and breaks them where a bucket had no requests", () => {
    const chart = chartOf([
        bucket(0, 5, 100),
        bucket(1, 4, 120),
        bucket(4, 3, 300),
    ]);
    assert.deepEqual(
        chart.lines.map((l) => l.key),
        ["p50", "p95", "p99"],
    );
    const p95 = chart.lines[1].d.split("M").filter(Boolean);
    // the first two buckets are joined, the third (after a gap of two minutes) stands alone as a dot
    assert.equal(p95.length, 2);
    assert.match(p95[0], /^[\d.]+,[\d.]+L[\d.]+,[\d.]+$/);
    assert.match(p95[1], /^[\d.]+,[\d.]+h0\.01$/);
    // later is further right and slower is higher up (smaller y)
    const [a, b, c] = chart.points;
    assert.ok(a.x < b.x && b.x < c.x);
    const ys = (d) => [...d.matchAll(/,([\d.]+)/g)].map((m) => Number(m[1]));
    assert.ok(ys(p95[1])[0] < Math.min(...ys(p95[0])));
    assert.equal(chart.xTicks.length, 5);
    assert.equal(chart.xTicks[0].label, "t0");
    assert.equal(chart.xTicks[4].label, "t5");
    assert.equal(chart.yTicks.length, 4);
    assert.deepEqual(
        chart.yTicks.map((tick) => tick.label),
        ["0ms", "200ms", "400ms", "600ms"],
    );
    assert.ok(chart.yTicks[0].y > chart.yTicks[3].y);
});

test("seriesChart skips a bucket without latency and says nothing for an empty answer", () => {
    const chart = chartOf([
        bucket(0, 5, 100),
        bucket(1, 2, null),
        bucket(2, 5, 100),
    ]);
    assert.equal(chart.points.length, 3);
    // both ends are lone dots: the middle bucket has no percentiles to join them
    assert.equal(chart.lines[1].d.split("M").filter(Boolean).length, 2);
    const empty = chartOf([]);
    assert.deepEqual(
        [empty.lines, empty.points, empty.bars, empty.xTicks, empty.band],
        [[], [], [], [], null],
    );
    assert.equal(chartOf([bucket(0, 1, null)]).lines.length, 0);
});

test("seriesChart keeps the monitor limit on the scale and puts the breach band from where it began", () => {
    const buckets = [0, 1, 2, 3, 4, 5, 6, 7].map((m) => bucket(m, 4, 100));
    const limit = chartOf(buckets, { limit: 1000 });
    assert.equal(limit.limit.label, "monitor p95 > 1s");
    assert.ok(limit.limit.y > 0 && limit.limit.y < limit.yTicks[0].y);
    // a limit far above the data still fits the scale
    assert.ok(limit.limit.y >= 12);
    assert.equal(chartOf(buckets).limit, null);
    const t = (m) => 1_700_000_000_000 + m * MINUTE;
    const band = chartOf(buckets, { breachFrom: t(4) });
    const right = 640 - 12;
    assert.ok(Math.abs(band.band.x + band.band.width - right) < 0.01);
    assert.ok(band.band.x > 44 && band.band.x < right);
    // before the first bucket the band starts at the axis; after the last it is not drawn
    assert.equal(chartOf(buckets, { breachFrom: t(-30) }).band.x, 44);
    assert.equal(chartOf(buckets, { breachFrom: t(20) }).band, null);
    assert.equal(chartOf(buckets, { breachFrom: null }).band, null);
});

test("seriesChart scales the bars to the busiest bucket and nearestPoint finds the bucket under the pointer", () => {
    const chart = chartOf([bucket(0, 2, 100, 1), bucket(1, 8, 200, 0)]);
    assert.equal(chart.barMax, 8);
    assert.deepEqual(
        chart.bars.map((b) => [b.count, b.errors]),
        [
            [2, 1],
            [8, 0],
        ],
    );
    assert.ok(chart.bars[1].x > chart.bars[0].x && chart.bars[0].width >= 1);
    assert.equal(operations.nearestPoint(chart, 0).bucket.count, 2);
    assert.equal(operations.nearestPoint(chart, 640).bucket.count, 8);
    const first = chart.points[0].bucket.t;
    const last = chart.points.at(-1).bucket.t;
    const step = (from, key) =>
        operations.stepPoint(chart, from, key)?.bucket.t;
    assert.equal(step(null, "ArrowRight"), first);
    assert.equal(step(null, "ArrowLeft"), last);
    assert.equal(step(first, "ArrowLeft"), first);
    assert.equal(step(first, "End"), last);
    assert.equal(step(last, "Home"), first);
    assert.equal(step(first, "Tab"), undefined);
    assert.equal(operations.nearestPoint(chartOf([]), 100), undefined);
});

test("monitorGroup also hands back the state of the check, for the breach band", () => {
    const state = checked("orders-api GET /orders", "breached", [
        ["p95 > 1000ms", "breached", 2400, NOW - 600],
    ]);
    const found = operations.monitorGroup(
        {
            monitors: [watched("orders-api GET /orders")],
            states: [{ ...state, checked_at: Date.now() / 1000 - 30 }],
        },
        "orders-api GET /orders",
        "Gateway",
        Date.now() / 1000,
    );
    assert.equal(found.group, "breaching");
    assert.equal(operations.breachStart(found.state), (NOW - 600) * 1000);
});

test("axisPattern adds the date to the axis when the window spans more than a day", () => {
    const at = (h) => 1_700_000_000_000 + h * 3_600_000;
    const hours = (n) =>
        Array.from({ length: n }, (_, h) => ({
            t: at(h),
            count: 1,
            errors: 0,
            latency_ms: null,
        }));
    assert.equal(operations.axisPattern([], 3600), "HH:mm");
    assert.equal(operations.axisPattern(hours(24), 3600), "HH:mm");
    assert.equal(operations.axisPattern(hours(25), 3600), "D MMM HH:mm");
    // one bucket of a day-long interval spans exactly a day, two of them more
    assert.equal(operations.axisPattern(hours(1), 86400), "HH:mm");
    assert.equal(
        operations.axisPattern(
            [...hours(1), { ...hours(2)[1], t: at(24) }],
            86400,
        ),
        "D MMM HH:mm",
    );
});

test("fmtShare reads rare and total shares of the status mix", () => {
    assert.equal(operations.fmtShare(0, 10), "0%");
    assert.equal(operations.fmtShare(5, 0), "0%");
    assert.equal(operations.fmtShare(1, 10000), "<0.1%");
    assert.equal(operations.fmtShare(918, 1000), "91.8%");
    assert.equal(operations.fmtShare(10, 10), "100%");
    assert.equal(operations.fmtShare(9999, 10000), "100%");
    assert.equal(operations.fmtShare(1, 3), "33.3%");
});

test("statusSegments keeps the classes that had requests, each with its width in percent of all requests", () => {
    assert.deepEqual(operations.statusSegments(null), []);
    assert.deepEqual(operations.statusSegments(undefined), []);
    assert.deepEqual(
        operations.statusSegments({
            "2xx": 90,
            "3xx": 0,
            "4xx": 6,
            "5xx": 3,
            other: 1,
        }),
        [
            { key: "2xx", count: 90, width: 90, share: "90%" },
            { key: "4xx", count: 6, width: 6, share: "6%" },
            { key: "5xx", count: 3, width: 3, share: "3%" },
            { key: "other", count: 1, width: 1, share: "1%" },
        ],
    );
    assert.deepEqual(
        operations.statusSegments({
            "2xx": 0,
            "3xx": 0,
            "4xx": 0,
            "5xx": 0,
            other: 0,
        }),
        [],
    );
});

test("windowName says the window the way the sparkline column is headed", () => {
    assert.equal(operations.windowName("1h"), "last hour");
    assert.equal(operations.windowName("15m"), "last 15 minutes");
    assert.equal(operations.windowName("24h"), "last 24 hours");
    assert.equal(operations.windowName("7d"), "last 7 days");
    assert.equal(operations.windowName("1d"), "last day");
    assert.equal(operations.windowName("odd"), "last odd");
});

test("trendChange shows the change in percent, new traffic, and nothing without a trend", () => {
    const trend = (before, change_pct, significant = true) => ({
        spark: [],
        before,
        change_pct,
        significant,
    });
    assert.deepEqual(operations.trendChange(undefined, 5, "yesterday"), {
        text: "—",
        tone: "",
        title: "",
    });
    assert.deepEqual(operations.trendChange(null, 5, "yesterday"), {
        text: "—",
        tone: "",
        title: "",
    });
    assert.equal(
        operations.trendChange(trend(0, null), 0, "yesterday").text,
        "—",
    );
    const fresh = operations.trendChange(trend(0, null), 20, "yesterday");
    assert.equal(fresh.text, "new");
    assert.equal(
        fresh.title,
        "0 requests in the same window yesterday, 20 now",
    );
    assert.equal(
        operations.trendChange(trend(0, null, false), 4, "yesterday").text,
        "–",
    );
    assert.deepEqual(operations.trendChange(trend(100, 60), 160, "yesterday"), {
        text: "+60%",
        tone: "warn",
        title: "100 requests in the same window yesterday, 160 now",
    });
    // a change under half, or one that may be chance, is not shown: the cell reads "–" and the title keeps the counts
    assert.deepEqual(
        operations.trendChange(trend(100, 12.4), 112, "yesterday"),
        {
            text: "–",
            tone: "",
            title: "100 requests in the same window yesterday, 112 now",
        },
    );
    assert.equal(
        operations.trendChange(trend(100, 0), 100, "yesterday").text,
        "–",
    );
    assert.equal(
        operations.trendChange(trend(10, 300, false), 40, "yesterday").text,
        "–",
    );
    const drop = operations.trendChange(trend(200, -75), 50, "previous period");
    assert.deepEqual(drop, {
        text: "-75%",
        tone: "warn",
        title: "200 requests in the window before, 50 now",
    });
    assert.equal(
        operations.trendChange(trend(20, 50), 20, "yesterday").tone,
        "warn",
    );
    assert.equal(
        operations.trendChange(trend(10, 50, false), 15, "yesterday").tone,
        "",
    );
    assert.equal(
        operations.trendChange(trend(20, 49.9), 20, "yesterday").text,
        "–",
    );
});

test("operationTrend takes what the answer says about its trend, from the first source that has one", () => {
    const meta = { interval_s: 60, against: "yesterday", capped: false };
    assert.equal(operations.operationTrend(null), null);
    assert.equal(
        operations.operationTrend({
            configured: true,
            sources: [{ source: "a", kind: "api", rows: [], more: false }],
        }),
        null,
    );
    assert.deepEqual(
        operations.operationTrend({
            configured: true,
            sources: [
                { source: "a", kind: "api", rows: [], more: false },
                {
                    source: "b",
                    kind: "api",
                    rows: [],
                    more: false,
                    trend: meta,
                },
            ],
        }),
        meta,
    );
    assert.equal(operations.trendHeading(meta), "vs yesterday");
});

test("trendChange over a capped baseline calls a row without earlier requests unknown and a change approximate", () => {
    const trend = (before, change_pct) => ({
        spark: [],
        before,
        change_pct,
        significant: true,
    });
    const unknown = operations.trendChange(
        trend(0, null),
        4,
        "yesterday",
        true,
    );
    assert.equal(unknown.text, "—");
    assert.match(unknown.title, /unknown/);
    const near = operations.trendChange(trend(100, 60), 160, "yesterday", true);
    assert.equal(near.text, "+60%");
    assert.equal(near.tone, "warn");
    assert.match(near.title, /approximate/);
    assert.equal(
        operations.trendChange(trend(0, null), 0, "yesterday", true).text,
        "—",
    );
    assert.equal(
        operations.trendChange(trend(0, null), 20, "yesterday", false).text,
        "new",
    );
});

test("the agent's steps keep only complete lines and are summarized in words", () => {
    const withSteps = (steps) => ({ ...proposal("workloads", [], {}), steps });
    assert.deepEqual(operations.agentSteps(proposal("workloads", [], {})), []);
    assert.deepEqual(operations.agentSteps(withSteps("nope")), []);
    assert.deepEqual(
        operations.agentSteps(
            withSteps([
                { tool: "describe", arguments: "what=fields", result: "42" },
                { tool: "aggregate" },
                { arguments: "x" },
                "describe",
                { tool: 7 },
            ]),
        ),
        [
            { tool: "describe", arguments: "what=fields", result: "42" },
            { tool: "aggregate", arguments: "", result: "" },
        ],
    );
    assert.equal(
        operations.agentSummary(7, "Claude Code", "2m ago"),
        "7 read-only calls, then one proposal · Claude Code · 2m ago",
    );
    assert.equal(
        operations.agentSummary(1, "agent", "now"),
        "1 read-only call, then one proposal · agent · now",
    );
});

test("the overview lists the four slowest operations and the four with the highest error share", () => {
    const lines = [
        line("Gateway", "/a", 100, 0, 120),
        line("Gateway", "/b", 100, 4, 900),
        line("Gateway", "/c", 100, 1, 4000),
        line("Gateway", "/d", 100, 0, null),
        line("Gateway", "/e", 100, 12, 300),
        line("Gateway", "/f", 100, 2, 2500),
        line("Gateway", "/g", 100, null, 80),
    ];
    const keys = (found) => found.map((l) => l.row.key);
    assert.deepEqual(keys(operations.slowestOperations(lines)), [
        "/c",
        "/f",
        "/b",
        "/e",
    ]);
    assert.deepEqual(keys(operations.slowestOperations(lines, 2)), [
        "/c",
        "/f",
    ]);
    // Operations without an error, or that report none, are not listed
    assert.deepEqual(keys(operations.mostErrorOperations(lines)), [
        "/e",
        "/b",
        "/f",
        "/c",
    ]);
    assert.deepEqual(operations.mostErrorOperations([lines[0], lines[6]]), []);
    assert.deepEqual(operations.slowestOperations([]), []);
    // A line that is not an operation (no route) has nothing to open
    const bare = line("Gateway", "", 100, 5, 900);
    assert.deepEqual(operations.slowestOperations([bare]), []);
    assert.deepEqual(operations.mostErrorOperations([bare]), []);
});

test("the overview writes an operation's name and error share", () => {
    const [one] = operations.slowestOperations([
        line("Gateway", "/orders", 10, 1, 800),
    ]);
    assert.equal(operations.operationName(one), "orders-api GET /orders");
    assert.equal(operations.fmtErrorPct(12), "12.0%");
    assert.equal(operations.fmtErrorPct(3.24), "3.2%");
    assert.equal(operations.fmtErrorPct(0.04), "<0.1%");
});

test("monitorOverview counts monitors by their last check across environments and the new ones proposed", () => {
    const a = {
        workloads: [],
        monitors: [
            watched("a-api GET /one"),
            watched("a-api GET /two"),
            watched("a-api GET /three"),
        ],
        states: [
            checked("a-api GET /one", "breached", []),
            checked("a-api GET /two", "ok", []),
            checked("a-api GET /three", "ok", [], 5000),
        ],
        proposals: [
            proposal("monitors", [watched("a-api POST /new")], [], "pending"),
        ],
    };
    const b = {
        workloads: [],
        monitors: [watched("b-api GET /x"), watched("b-api GET /y")],
        states: [
            checked("b-api GET /x", "pending", []),
            checked("b-api GET /y", "ok", []),
        ],
        proposals: [],
    };
    assert.deepEqual(operations.monitorOverview([a, b], NOW), {
        breaching: 1,
        pending: 1,
        ok: 2,
        noData: 1,
        proposed: 1,
        // The proposal holds the whole list, so the three monitors it leaves out would be removed
        changes: 3,
    });
    assert.deepEqual(operations.monitorOverview([], NOW), {
        breaching: 0,
        pending: 0,
        ok: 0,
        noData: 0,
        proposed: 0,
        changes: 0,
    });
});

test("a monitor's target is the operation its detail page opens, null when the key has no route", () => {
    const sources = [orders];
    assert.deepEqual(
        operations.monitorTarget(
            { ...watched("orders-api GET /orders"), source: "" },
            sources,
        ),
        {
            service: "orders-api",
            method: "GET",
            operation: "/orders",
            source: "",
        },
    );
    assert.equal(
        operations.monitorTarget(
            { ...watched("orders-api"), source: orders.name },
            sources,
        ),
        null,
    );
});

test("the overview skips operations with too few requests: at least 5 and 1% of the busiest row", () => {
    const busy = line("Gateway", "/busy", 2000, 40, 300);
    const once = line("Gateway", "/once", 1, 1, 9000);
    const few = line("Gateway", "/few", 19, 19, 8000);
    const enough = line("Gateway", "/enough", 20, 10, 700);
    const keys = (found) => found.map((l) => l.row.key);
    // 1% of 2000 is 20: 19 requests are too few, 20 are enough
    const lines = [busy, once, few, enough];
    assert.equal(operations.overviewFloor(lines), 20);
    assert.deepEqual(keys(operations.slowestOperations(lines)), [
        "/enough",
        "/busy",
    ]);
    assert.deepEqual(keys(operations.mostErrorOperations(lines)), [
        "/enough",
        "/busy",
    ]);
    // Next to a quiet service the floor stays at 5 requests
    const quiet = [
        line("Gateway", "/a", 5, 1, 100),
        line("Gateway", "/b", 4, 4, 900),
    ];
    assert.equal(operations.overviewFloor(quiet), 5);
    assert.deepEqual(keys(operations.mostErrorOperations(quiet)), ["/a"]);
    assert.equal(operations.overviewFloor([]), 5);
});

test("request counts read as 950 req, 1.2k req, 34k req and 1.5M req", () => {
    assert.deepEqual(
        [0, 950, 1000, 1234, 9960, 34_400, 1_500_000].map(
            operations.fmtRequests,
        ),
        [
            "0 req",
            "950 req",
            "1k req",
            "1.2k req",
            "10k req",
            "34k req",
            "1.5M req",
        ],
    );
});

test("repeatedNames finds an operation listed from two sources", () => {
    const lines = [
        line("Gateway", "/a", 100, 1, 100),
        line("Other", "/a", 100, 1, 100),
        line("Gateway", "/b", 100, 1, 100),
    ];
    assert.deepEqual(
        [...operations.repeatedNames(lines)],
        ["orders-api GET /a"],
    );
    assert.equal(operations.repeatedNames([]).size, 0);
});

test("the monitors line counts edits and removals as changes even when nothing new is proposed", () => {
    const keep = watched("a-api GET /keep");
    const gone = watched("a-api GET /gone");
    const data = (payload) => ({
        workloads: [],
        monitors: [keep, gone],
        states: [checked("a-api GET /keep", "ok", [])],
        proposals: [proposal("monitors", payload, [])],
    });
    const text = (d) =>
        operations.monitorOverviewText(operations.monitorOverview([d], NOW));
    assert.equal(text(data([keep, gone])), "1 ok · 1 no data · 0 proposed");
    assert.equal(
        text(data([{ ...keep, rules: ["err > 5%"] }])),
        "1 ok · 1 no data · 2 changes proposed",
    );
    assert.equal(
        text(data([keep, gone, watched("a-api POST /new")])),
        "1 ok · 1 no data · 1 proposed",
    );
    assert.equal(
        text(data([keep, watched("a-api POST /new")])),
        "1 ok · 1 no data · 1 proposed · 1 change proposed",
    );
});

test("a source with failure classes shows each, what it matched and the status rule it keeps", () => {
    const source = {
        ...orders,
        fields: { operation: "path", status: "code" },
        failure: { business: 'result:"REJECTED"', fraud: 'result:"FRAUD"' },
    };
    const view = operations.proposalView(
        proposal("workloads", [source], {
            validation: [
                {
                    source,
                    failure_counts: { business: 2, fraud: 0 },
                    failure_samples: { business: "order 7 refused" },
                },
            ],
        }),
        { workloads: [{ ...source, failure: undefined }], monitors: [] },
    );
    assert.deepEqual(view.sources[0].failures, [
        {
            name: "technical",
            query: "code 500 to 599",
            count: null,
            sample: "",
        },
        {
            name: "business",
            query: 'result:"REJECTED"',
            count: 2,
            sample: "order 7 refused",
        },
        { name: "fraud", query: 'result:"FRAUD"', count: 0, sample: "" },
    ]);
    // A failure table alone is a change worth reviewing
    assert.equal(view.sources[0].change, "changed");
});

// A line of a given service, with its failures as a count
const ofService = (source, key, service, count, errors, p95) => {
    const l = line(source, key, count, errors, p95);
    return { ...l, row: { ...l.row, service } };
};
// A line that reports the failures of each class
const classed = (count, byClass) => ({
    ...line("Gateway", "/c", count, null, null),
    row: {
        ...line("Gateway", "/c", count, null, null).row,
        errors_by_class: byClass,
        error_pct_by_class:
            byClass &&
            Object.fromEntries(
                Object.entries(byClass).map(([k, n]) => [k, (100 * n) / count]),
            ),
    },
});

test("routeWithin strips the service's name from the route and keeps any other route whole", () => {
    assert.equal(operations.routeWithin("orders", "/orders/{id}"), "/{id}");
    assert.equal(operations.routeWithin("orders", "/orders"), "/");
    assert.equal(
        operations.routeWithin("orders", "/orders-archive/x"),
        "/orders-archive/x",
    );
    assert.equal(operations.routeWithin("orders", "/billing/x"), "/billing/x");
    assert.equal(operations.routeWithin("orders", "orders/x"), "orders/x");
    assert.equal(operations.routeWithin("", "/orders/x"), "/orders/x");
});

test("operations are grouped by service within a source, with figures from the raw counts", () => {
    const lines = [
        ofService("Gateway", "/a", "orders-api", 600, 6, 800),
        ofService("Gateway", "/b", "orders-api", 300, 12, 2500),
        ofService("Gateway", "/c", "billing-api", 100, null, 50),
        ofService("Other", "/a", "orders-api", 40, 0, 300),
    ];
    const groups = operations.operationGroups(lines, "", []);
    assert.deepEqual(
        groups.map((g) => [g.source, g.service, g.count]),
        [
            ["Gateway", "orders-api", 900],
            ["Gateway", "billing-api", 100],
            ["Other", "orders-api", 40],
        ],
    );
    // (6 + 12) of 900 requests; the slowest row stands for the service, percentiles are not averaged
    assert.equal(groups[0].errorPct, 2);
    assert.equal(groups[0].p95, 2500);
    assert.deepEqual(
        groups[0].lines.map((l) => l.row.key),
        ["/a", "/b"],
    );
    assert.equal(groups[1].errorPct, null);
    assert.equal(groups[2].errorPct, 0);
    const byErr = operations.operationGroups(lines, "err", []);
    assert.deepEqual(
        byErr.map((g) => [g.source, g.service]),
        [
            ["Gateway", "orders-api"],
            ["Other", "orders-api"],
            ["Gateway", "billing-api"],
        ],
    );
    assert.deepEqual(
        operations.operationGroups(lines, "p95", []).map((g) => g.service),
        ["orders-api", "orders-api", "billing-api"],
    );
    assert.deepEqual(operations.operationGroups([], "", []), []);
});

test("failure shares come from the raw counts of the rows that report them, one class at a time", () => {
    const rows = [
        classed(100, { technical: 1, business: 4 }),
        classed(300, { technical: 0, business: 0 }),
        classed(1000, undefined),
    ];
    assert.deepEqual(operations.errorClasses(rows), ["technical", "business"]);
    assert.equal(operations.failureShare(rows, "technical"), 0.25);
    assert.equal(operations.failureShare(rows, "business"), 1);
    assert.equal(operations.failureShare(rows, "missing"), null);
    assert.equal(
        operations.failureShare([line("Gateway", "/x", 10, null, null)]),
        null,
    );
    assert.equal(operations.failureShare([]), null);
    assert.equal(operations.classHeading("technical"), "Technical");
    const [group] = operations.operationGroups(rows, "", [
        "business",
        "technical",
    ]);
    assert.deepEqual(group.errorPctByClass, { business: 1, technical: 0.25 });
    assert.deepEqual(
        operations.errorClasses([line("Gateway", "/x", 10, 0, 1)]),
        [],
    );
});

test("the filter keeps the lines whose route holds the text, with the method and service picked", () => {
    const post = ofService("Gateway", "/orders", "orders-api", 10, 0, 1);
    post.row.method = "POST";
    const lines = [
        ofService("Gateway", "/orders/{id}", "orders-api", 10, 0, 1),
        post,
        ofService("Gateway", "/billing", "billing-api", 10, 0, 1),
    ];
    const keys = (filter) =>
        operations
            .filterOperations(lines, {
                method: "",
                service: "",
                text: "",
                ...filter,
            })
            .map((l) => l.row.operation);
    assert.deepEqual(keys({}), ["/orders/{id}", "/orders", "/billing"]);
    assert.deepEqual(keys({ text: "  ORDERS " }), ["/orders/{id}", "/orders"]);
    assert.deepEqual(keys({ text: "post /orders" }), ["/orders"]);
    assert.deepEqual(keys({ method: "post" }), ["/orders"]);
    assert.deepEqual(keys({ service: "billing-api" }), ["/billing"]);
    assert.deepEqual(keys({ text: "{id}", service: "billing-api" }), []);
    assert.deepEqual(operations.operationMethods(lines), ["GET", "POST"]);
    assert.deepEqual(operations.operationServices(lines), [
        "billing-api",
        "orders-api",
    ]);
});

test("a change of the requests is shown only when it is more than chance and half or more", () => {
    const trend = (change_pct, significant) => ({
        spark: [],
        before: 40,
        change_pct,
        significant,
    });
    assert.equal(operations.trendMeaningful(trend(50, true)), true);
    assert.equal(operations.trendMeaningful(trend(-50, true)), true);
    assert.equal(operations.trendMeaningful(trend(49, true)), false);
    assert.equal(operations.trendMeaningful(trend(90, false)), false);
    assert.equal(operations.trendMeaningful(trend(null, true)), false);
    assert.equal(operations.trendMeaningful(null), false);
});

test("a source with links shows what each joins on and what validation found", () => {
    const links = [
        {
            to: "billing",
            by: "route",
            from_field: "upstream_path",
            service_from: "backend",
            service_to: "application",
        },
        { to: "ledger", by: "trace" },
    ];
    const source = { ...orders, links };
    const view = operations.proposalView(
        proposal("workloads", [source], {
            validation: [
                {
                    source,
                    link_matches: [
                        { to: "billing", by: "route", sampled: 5, matched: 4 },
                        { to: "ledger", by: "trace", sampled: 0, matched: 0 },
                    ],
                },
            ],
        }),
        { workloads: [orders], monitors: [] },
    );
    assert.deepEqual(view.sources[0].links, [
        {
            to: "billing",
            by: "route",
            fields: "upstream_path = operation, backend = application",
            found: "4 of 5 sampled routes found there",
        },
        {
            to: "ledger",
            by: "trace",
            fields: "",
            found: "no trace ids to check yet",
        },
    ]);
    // A new link alone is a change worth reviewing
    assert.equal(view.sources[0].change, "changed");
});

test("the path heading says who is on the other side and how it was joined", () => {
    const part = { direction: "upstream", by: "route", source: "gateway" };
    assert.deepEqual(operations.pathHeading(part), {
        lead: "Called by",
        source: "gateway",
        how: "by route",
    });
    assert.equal(
        operations.pathHeading({
            direction: "downstream",
            by: "trace",
            source: "billing",
            sampled_traces: 1,
        }).how,
        "by trace id, 1 request sampled",
    );
    assert.equal(
        operations.pathHeading({
            direction: "downstream",
            by: "trace",
            source: "billing",
            sampled_traces: 0,
        }).lead,
        "Calls",
    );
});

test("Ctrl S approves only on Operation sources and never over edits or a dialog", () => {
    const save = { ctrlKey: true, metaKey: false, key: "s" };
    const { approveShortcut } = operations;
    assert.equal(approveShortcut(save, "sources", false), true);
    assert.equal(
        approveShortcut(
            { ctrlKey: false, metaKey: true, key: "S" },
            "sources",
            false,
        ),
        true,
    );
    assert.equal(approveShortcut(save, "sources", true), false);
    assert.equal(approveShortcut(save, "operations", false), false);
    assert.equal(
        approveShortcut({ ...save, ctrlKey: false }, "sources", false),
        false,
    );
});

test("the call tree stops indenting after six levels", () => {
    assert.deepEqual([0, 1, 6, 12].map(operations.treeIndent), [0, 16, 96, 96]);
});

test("the update prompt checks first and keeps what still works", () => {
    const prompt = operations.operationUpdatePrompt("acme/prod");
    const check =
        'configure(action="check", instance="acme/prod", range="24h")';
    assert.ok(prompt.includes(check));
    assert.ok(prompt.indexOf(check) < prompt.indexOf("propose_operations"));
    assert.match(prompt, /exactly as status shows it/);
    assert.match(prompt, /Keep source names/);
    assert.equal(operations.operationUpdatePrompt(""), "");
});

test("the check summary counts what needs attention", () => {
    const source = (state) => ({ state });
    assert.equal(
        operations.checkSummary({ sources: [source("ok")], monitors: [] }),
        "The approved settings still fit the logs",
    );
    assert.equal(
        operations.checkSummary({
            sources: [source("broken"), source("warning"), source("warning")],
            monitors: [{}],
        }),
        "1 source broken · 2 sources to look at · 1 monitor needs attention",
    );
    assert.equal(operations.sourceStatusLabel("unverified"), "not checked");
});

const fieldsInUse = {
    service_fields: { value: ["source"], from: "default" },
    trace_fields: { value: ["trace_id"], from: "group" },
    error_query: { value: "level:<=3", from: "global" },
};
const fieldProposal = (payload, evidence, extra = {}) => ({
    ...proposal("fields", payload, evidence),
    scope: "group:acme",
    ...extra,
});

test("a field proposal becomes one card per setting, with what it replaces and each environment's check", () => {
    const view = operations.proposalView(
        fieldProposal(
            { service_fields: ["app"], trace_fields: [] },
            {
                author_evidence: [
                    {
                        setting: "service_fields",
                        reason: "app names 6 services",
                    },
                    { summary: "detected and confirmed with aggregate" },
                    { setting: "version_fields", note: "not proposed" },
                ],
                range: "24h",
                validation: [
                    {
                        instance: "acme-prod",
                        settings: [
                            {
                                setting: "service_fields",
                                value: ["app"],
                                status: "ready",
                                problems: [],
                                warnings: [],
                                fields: [{ field: "app", coverage_pct: 98.5 }],
                                samples: { app: ["orders-api", "billing"] },
                                distinct_values: 6,
                            },
                            {
                                setting: "trace_fields",
                                value: ["trace_id"],
                                status: "warning",
                                problems: [],
                                warnings: [
                                    "field 'trace_id' is on 0.4% of the messages",
                                ],
                                sampled_ids: 5,
                                ids_across_services: 3,
                            },
                        ],
                    },
                    {
                        instance: "acme-test",
                        unchecked: "not loaded by this server",
                    },
                ],
            },
        ),
        { workloads: [], monitors: [], fields: fieldsInUse },
    );
    assert.equal(view.range, "24h");
    assert.equal(view.reason, "detected and confirmed with aggregate");
    const [service, trace] = view.fields;
    assert.deepEqual(
        {
            setting: service.setting,
            label: service.label,
            current: service.current,
            from: service.from,
            proposed: service.proposed,
            removes: service.removes,
            reason: service.reason,
        },
        {
            setting: "service_fields",
            label: "Service name fields",
            current: "source",
            from: "default",
            proposed: "app",
            removes: false,
            reason: "app names 6 services",
        },
    );
    assert.deepEqual(service.checks[0], {
        instance: "acme-prod",
        status: "ready",
        value: "app",
        coverage: [{ field: "app", pct: 98.5 }],
        samples: ["app: orders-api, billing"],
        facts: ["6 distinct values"],
        warnings: [],
        problems: [],
        note: "",
    });
    assert.deepEqual(
        service.checks.map((c) => [c.instance, c.status, c.note]),
        [
            ["acme-prod", "ready", ""],
            ["acme-test", "unchecked", "not loaded by this server"],
        ],
    );
    assert.equal(trace.removes, true);
    assert.equal(trace.proposed, "");
    assert.equal(trace.from, "group");
    assert.equal(trace.checks[0].status, "warning");
    assert.equal(trace.checks[0].value, "trace_id");
    assert.deepEqual(trace.checks[0].facts, [
        "3 of 5 sampled ids reach a second service",
    ]);
    // An entry for a setting the proposal does not hold stays readable as raw evidence
    assert.deepEqual(JSON.parse(view.raw), {
        author_evidence: [{ setting: "version_fields", note: "not proposed" }],
    });
    assert.deepEqual(view.sources, []);
    assert.deepEqual(view.monitors, []);
});

test("a field check reads queries, medians and an empty query, and derives a missing status", () => {
    const view = operations.proposalView(
        fieldProposal(
            {
                error_query: "level:<=3",
                technical_error_query: "",
                latency_fields: ["took"],
            },
            {
                author_evidence: [{ from: "Detect on the Log fields page" }],
                validation: [
                    {
                        instance: "acme-prod",
                        settings: [
                            {
                                setting: "error_query",
                                value: "level:<=3",
                                problems: [],
                                warnings: [],
                                matches: 120,
                                matches_pct: 2.5,
                            },
                            {
                                setting: "technical_error_query",
                                value: "",
                                problems: [],
                                warnings: [],
                                note: "empty: derived from the status field",
                            },
                            {
                                setting: "latency_fields",
                                value: ["took"],
                                problems: [],
                                warnings: ["a warning"],
                                median: { took: 42 },
                            },
                        ],
                    },
                ],
            },
        ),
        { workloads: [], monitors: [] },
    );
    const [query, technical, latency] = view.fields;
    assert.equal(query.current, "");
    assert.equal(query.from, "");
    assert.equal(query.checks[0].status, "ready");
    assert.deepEqual(query.checks[0].facts, ["matches 120 lines (2.5%)"]);
    assert.equal(technical.removes, true);
    assert.equal(
        technical.checks[0].note,
        "empty: derived from the status field",
    );
    assert.equal(latency.checks[0].status, "warning");
    assert.deepEqual(latency.checks[0].facts, ["median of took 42"]);
    assert.deepEqual(JSON.parse(view.raw), {
        author_evidence: [{ from: "Detect on the Log fields page" }],
    });
});

test("a field proposal is approvable with warnings, and blocked only by a validation problem", () => {
    const checked = (settings) =>
        fieldProposal(
            { service_fields: ["app"] },
            { validation: [{ instance: "acme-prod", settings }] },
        );
    assert.equal(
        operations.approveBlocker(
            checked([
                {
                    setting: "service_fields",
                    problems: [],
                    warnings: ["'app' has a single value"],
                },
            ]),
        ),
        "",
    );
    assert.equal(
        operations.approveBlocker(
            fieldProposal(
                { service_fields: ["app"] },
                { validation: [{ instance: "acme-test", unchecked: "x" }] },
            ),
        ),
        "",
    );
    assert.equal(
        operations.approveBlocker(
            checked([
                {
                    setting: "service_fields",
                    problems: [
                        "field 'app' is not in the field list of these logs",
                    ],
                    warnings: [],
                },
            ]),
        ),
        "validation found problems: acme-prod service_fields: field 'app' is not in the field list of these logs. Propose again with values these logs carry.",
    );
});

test("a proposal card is titled by its kind and says which environments a field proposal changes", () => {
    assert.deepEqual(
        ["workloads", "monitors", "fields"].map(operations.proposalTitle),
        ["Operation sources", "Watchlist", "Log fields"],
    );
    assert.equal(
        operations.proposalScopeText(fieldProposal({}, {})),
        "all environments of group acme",
    );
    assert.equal(
        operations.proposalScopeText(
            fieldProposal({}, {}, { scope: "instance:acme-prod" }),
        ),
        "this environment",
    );
    assert.equal(
        operations.proposalScopeText(proposal("fields", {}, {})),
        "this environment",
    );
});
