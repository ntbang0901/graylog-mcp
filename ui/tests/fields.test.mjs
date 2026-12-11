import { after, test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, readFile, writeFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import { stripTypeScriptTypes } from "node:module";

// fields.ts imports only types, so it runs on its own
const output = await mkdtemp(join(tmpdir(), "graylog-fields-ui-"));
await writeFile(
    join(output, "fields.mjs"),
    stripTypeScriptTypes(
        await readFile(new URL("../src/fields.ts", import.meta.url), "utf8"),
    ),
);
const fields = await import(pathToFileURL(join(output, "fields.mjs")).href);
after(() => rm(output, { recursive: true, force: true }));

const instances = [
    { name: "solo", group: null },
    { name: "acme-prod", group: "acme" },
    { name: "acme-test", group: "acme" },
];

test("a level's proposals are read from its environment, or from the first environment of its group", () => {
    assert.equal(
        fields.fieldsInstance("instance:acme-test", instances),
        "acme-test",
    );
    assert.equal(fields.fieldsInstance("group:acme", instances), "acme-prod");
    assert.equal(fields.fieldsInstance("instance:gone", instances), "");
    assert.equal(fields.fieldsInstance("group:gone", instances), "");
    assert.equal(fields.fieldsInstance("global", instances), "");
    assert.equal(fields.fieldsInstance("env:prod", instances), "");
});

test("a group shows only its own field proposals, an environment its own and its group's", () => {
    const p = (id, kind, scope, status = "pending") => ({
        id,
        kind,
        scope,
        status,
    });
    const proposals = [
        p("own", "fields", "instance:acme-prod"),
        p("group", "fields", "group:acme"),
        p("old", "fields", "group:acme", "approved"),
        p("undone", "fields", "instance:acme-prod", "undone"),
        p("sources", "workloads", "instance:acme-prod"),
    ];
    const ids = ({ pending, history }) => [
        pending.map((x) => x.id),
        history.map((x) => x.id),
    ];
    assert.deepEqual(
        ids(fields.fieldProposals(proposals, "instance:acme-prod")),
        [
            ["own", "group"],
            ["old", "undone"],
        ],
    );
    assert.deepEqual(ids(fields.fieldProposals(proposals, "group:acme")), [
        ["group"],
        ["old"],
    ]);
});

test("the field prompt starts with detect_fields, confirms on the logs and proposes without approving", () => {
    const prompt = fields.fieldSetupPrompt("acme-prod", "instance", "acme");
    const detect = 'configure(action="detect_fields", instance="acme-prod")';
    const propose =
        'configure(action="propose_fields", instance="acme-prod", settings={only the keys to change}, scope="instance"';
    assert.ok(
        prompt.startsWith(
            'Set up the log fields of Graylog environment "acme-prod"',
        ),
    );
    assert.ok(prompt.includes(detect));
    assert.ok(prompt.includes(propose));
    assert.ok(prompt.indexOf(detect) < prompt.indexOf(propose));
    for (const step of [
        "describe",
        "aggregate kind='top'",
        "trace_request on a sample id",
        "logging code",
        "Ask me only what the logs and code cannot answer",
        "evidence=[...], steps=[...]",
        "Never approve without my explicit yes",
    ])
        assert.ok(prompt.includes(step), step);
    assert.match(prompt, /Use scope="group" instead only if I confirm/);
});

test("a group's prompt proposes for the group and an environment without a group never mentions one", () => {
    const group = fields.fieldSetupPrompt("acme-prod", "group", "acme");
    assert.match(
        group,
        /^Set up the log fields of every environment of Graylog group "acme"/,
    );
    assert.ok(group.includes('scope="group"'));
    assert.doesNotMatch(group, /Use scope="group" instead/);
    const solo = fields.fieldSetupPrompt("solo", "instance", null);
    assert.ok(solo.includes('scope="instance"'));
    assert.doesNotMatch(solo, /group/);
    assert.equal(fields.fieldSetupPrompt("", "instance"), "");
});

test("Apply on Detect sends the kept suggestions with the window they came from", () => {
    const detection = {
        suggested: { service_fields: ["app"], trace_fields: ["trace_id"] },
        app_packages: ["com.acme"],
    };
    assert.deepEqual(
        fields.detectApplyBody(
            detection,
            new Set(["service_fields"]),
            "instance:acme-prod",
            "7d",
        ),
        {
            suggested: { service_fields: ["app"] },
            scope: "instance:acme-prod",
            app_packages: [],
            range: "7d",
        },
    );
    assert.deepEqual(
        fields.detectApplyBody(
            detection,
            new Set(["trace_fields", "__app_packages"]),
            "global",
            "24h",
        ).app_packages,
        ["com.acme"],
    );
});

test("Apply at an environment or group reports a proposal waiting, at a shared level that it applied", () => {
    assert.deepEqual(
        fields.detectApplied(
            {
                ok: true,
                proposal: { id: "abc123", status: "pending" },
            },
            "acme-prod",
        ),
        { proposal: "abc123", message: "Proposed: waiting for approval" },
    );
    assert.deepEqual(fields.detectApplied({ ok: true }, "All environments"), {
        proposal: "",
        message: "Applied to All environments",
    });
});
