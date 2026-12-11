"""Mixed log types, local approvals, and exact operation monitoring across Graylog versions."""

from __future__ import annotations

import asyncio
import copy
import json
import tomllib
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from graylog_mcp import configuration, explorer, monitors, scan, workloads
from graylog_mcp.config import ConfigError, parse_monitors, parse_workloads
from graylog_mcp.setup import configfile, detect
from graylog_mcp.timerange import TimeRange, resolve_range
from graylog_mcp.tools import App, ToolInputError
from tests.fake_graylog import FakeGraylog, compile_query
from tests.test_regressions import _add

SOURCES = [
    {
        "name": "Gateway",
        "kind": "api",
        "query": 'log_type:"gateway"',
        "fields": {
            "service": "backend",
            "operation": "url",
            "method": "method",
            "latency": "duration_ms",
            "status": "status_code",
        },
        "normalize": True,
    },
    {
        "name": "Functions",
        "kind": "function",
        "query": 'log_type:"interceptor"',
        "fields": {
            "service": "backend",
            "operation": "function_name",
            "parent": "request_uri",
            "latency": "execution_time",
            "ok": "success",
        },
    },
]
OPERATION = "orders-api POST /api/orders/{id}/pay"


def seed(fake):
    for i, latency in enumerate((100, 200, 300, 400, 1500, 4000)):
        _add(
            fake,
            seconds_ago=60 + i,
            source="acme-gateway",
            log_type="gateway",
            backend="orders-api",
            url=f"https://api.test/api/orders/{i + 1}/pay?token=fake-secret",
            method="POST",
            duration_ms=latency,
            status_code=503 if i == 5 else 200,
        )
        _add(
            fake,
            seconds_ago=60 + i,
            source="acme-api",
            log_type="interceptor",
            backend="orders-api",
            request_uri=f"/api/orders/{i + 1}/pay",
            function_name="Orders->pay",
            execution_time=latency / 2,
            success=i != 5,
        )
    _add(
        fake,
        seconds_ago=90,
        source="acme-gateway",
        log_type="gateway",
        backend="other-api",
        url="/api/orders/1/pay",
        method="POST",
        duration_ms=9000,
        status_code=500,
    )
    _add(
        fake,
        seconds_ago=90,
        source="acme-gateway",
        log_type="gateway",
        backend="orders-api",
        url="/api/orders/1/pay",
        method="GET",
        duration_ms=5,
        status_code=200,
    )


@pytest.fixture(params=["4.3.15+1234567", "5.2.4", "7.0.1"])
def setup(request, tmp_path):
    fake = FakeGraylog(request.param)
    seed(fake)
    path = tmp_path / "config.toml"
    data = {"instances": {"main": {"url": "https://graylog.test", "token_env": "TEST_GRAYLOG_TOKEN"}}}
    configfile.save(path, data)
    app = App.create(configfile.validate(data, source=str(path)), transport=fake.transport)
    return app, fake, path


def activate(app, path, sources=SOURCES, monitor=None):
    data = configfile.load_raw(path)
    data["instances"]["main"]["workloads"] = sources
    data["instances"]["main"]["monitors"] = [monitor] if monitor else []
    configfile.save(path, data)
    cfg = configfile.validate(data, source=str(path)).instances["main"]
    app.config.instances["main"] = cfg
    app.gl("main").cfg = cfg


async def propose(app):
    return await configuration.configure(
        app, action="propose_operations", sources=SOURCES, evidence=[{"coverage": "observed", "samples": []}] * 2
    )


async def test_unconfigured_is_empty_and_normalized_metrics_are_exact(setup):
    app, fake, path = setup
    assert not (await workloads.breakdown(app))["configured"]
    activate(app, path)
    result = await workloads.breakdown(app, service="orders-api")
    rows = result["sources"][0]["rows"]
    pay = next(r for r in rows if r["method"] == "POST")
    assert pay["key"] == OPERATION and pay["count"] == 6 and pay["errors"] == 1
    assert pay["latency_ms"]["p95"] == 4000 and pay["sum_ms"] == 6500
    assert pay["slow"] == {"1000": 2, "3000": 1, "10000": 0}
    assert "fake-secret" not in json.dumps(result)
    assert all(r["service"] == "orders-api" for r in rows)
    functions = await workloads.breakdown(app, level="function", parent="/api/orders/{id}/pay", service="orders-api")
    fn = functions["sources"][0]["rows"][0]
    assert fn["function"] == "Orders->pay" and fn["count"] == 6 and fn["sum_ms"] == 3250
    # The read-only client guard continues to accept every outbound request.
    assert fake.requests


async def test_sensitive_operation_fields_are_not_revealed_in_replay_queries(setup):
    from graylog_mcp.redact import Redactor

    app, _, path = setup
    activate(app, path)
    app.redactor = Redactor(replace(app.config.redaction, extra_sensitive_fields=("url",)))
    result = await workloads.breakdown(app)
    rows = result["sources"][0]["rows"]
    assert rows and all(r["operation"] == "[REDACTED]" and r["query"] is None for r in rows)
    assert "/api/orders" not in json.dumps(rows)


async def test_proposals_validate_remain_pending_and_undo_restores_exact_file(setup):
    app, _, path = setup
    original = path.read_text()
    p = await propose(app)
    assert path.read_text() == original and app.gl(None).cfg.workloads == ()
    stored = configuration.status(app)["proposals"][0]
    assert stored["status"] == "pending" and stored["evidence"]["validation"][0]["coverage_pct"]["latency"] == 100
    assert stored["evidence"]["validation"][0]["preview"][0]["operation"] == "/api/orders/{id}/pay"
    assert "fake-secret" not in json.dumps(stored)
    approved = await configuration.configure(app, action="approve", id=p["id"])
    assert approved["status"] == "approved" and len(app.gl(None).cfg.workloads) == 2
    assert len(configfile.validate(configfile.load_raw(path)).instances["main"].workloads) == 2
    await configuration.configure(app, action="undo", id=p["id"])
    assert path.read_text() == original and app.gl(None).cfg.workloads == ()
    assert configuration.status(app)["proposals"][0]["status"] == "undone"


async def test_conflicting_proposal_and_undo_preserve_newer_edits(setup):
    app, _, path = setup
    first, second = await propose(app), await propose(app)
    await configuration.configure(app, action="approve", id=first["id"])
    with pytest.raises(ToolInputError, match="changed"):
        await configuration.configure(app, action="approve", id=second["id"])
    # an edit elsewhere in the file: undo removes only what the approval wrote and keeps the edit
    path.write_text("# user edit\n" + path.read_text())
    assert (await configuration.configure(app, action="undo", id=first["id"]))["status"] == "undone"
    assert "user edit" in path.read_text() and app.gl(None).cfg.workloads == ()
    assert "workloads" not in configfile.load_raw(path)["instances"]["main"]
    assert (await configuration.configure(app, action="reject", id=second["id"]))["status"] == "rejected"
    assert (await configuration.configure(app, action="reject", id=second["id"]))["status"] == "rejected"


async def test_an_edit_of_the_settings_an_approval_wrote_blocks_its_undo(setup):
    app, _, path = setup
    p = await propose(app)
    await configuration.configure(app, action="approve", id=p["id"])
    data = configfile.load_raw(path)
    data["instances"]["main"]["workloads"] = SOURCES[:1]
    configfile.save(path, data)
    with pytest.raises(ToolInputError, match="changed"):
        await configuration.configure(app, action="undo", id=p["id"])
    assert len(configfile.load_raw(path)["instances"]["main"]["workloads"]) == 1
    assert not next(x for x in configuration.status(app)["proposals"] if x["id"] == p["id"])["undoable"]


async def test_a_pending_proposal_stays_approvable_after_an_unrelated_edit(setup):
    app, _, path = setup
    p = await propose(app)
    path.write_text(path.read_text() + '\n# user edit\ntimezone = "Asia/Ho_Chi_Minh"\n')
    assert (await configuration.configure(app, action="approve", id=p["id"]))["status"] == "approved"
    text = path.read_text()
    assert "# user edit" in text and len(configfile.load_raw(path)["instances"]["main"]["workloads"]) == 2


async def test_validation_checks_source_local_fields_and_numeric_latency(setup):
    app, _, _ = setup
    for changes, message in [
        ({"query": "log_type:absent"}, "no messages"),
        ({"fields": {"operation": "function_name"}}, "absent"),
        ({"fields": {"operation": "url", "latency": "method"}}, "numeric"),
        ({"fields": {"operation": "url", "status": "method"}}, "status field must be numeric"),
    ]:
        source = {**SOURCES[0], **changes}
        with pytest.raises(ToolInputError, match=message):
            await configuration.configure(app, action="propose_operations", sources=[source], evidence=[{}])
    with pytest.raises(ToolInputError, match="evidence"):
        await configuration.configure(app, action="propose_operations", sources=SOURCES)
    assert not configuration.status(app)["proposals"]


def add_workflow_lines(fake):
    for i in range(3):
        _add(
            fake,
            seconds_ago=60 + i,
            source="acme-flow",
            log_type="workflow",
            message=f"workflowId: checkout_v2, duration {25 + i}, owner ann@example.com, " + "step " * 60,
        )


WORKFLOW = {
    "name": "Workflow steps",
    "kind": "workflow",
    "query": 'log_type:"workflow"',
    "fields": {"operation": "message"},
}


async def test_a_source_is_ready_partial_or_needs_an_extractor(setup):
    app, fake, _ = setup
    add_workflow_lines(fake)
    s = await explorer.open_scope(app, "main", "*", None, "24h", None, None)
    ready = await workloads.validate_source(s, parse_workloads([SOURCES[0]])[0])
    assert ready["status"] == "ready" and "note" not in ready and "extractor_fields" not in ready
    no_latency = {**SOURCES[0], "fields": {k: v for k, v in SOURCES[0]["fields"].items() if k != "latency"}}
    partial = await workloads.validate_source(s, parse_workloads([no_latency])[0])
    assert partial["status"] == "partial" and partial["note"] == "traffic and errors only, no latency"
    assert partial["preview"][0]["operation"] == "/api/orders/{id}/pay"
    traffic_only = {**no_latency, "fields": {k: v for k, v in no_latency["fields"].items() if k != "status"}}
    only = await workloads.validate_source(s, parse_workloads([traffic_only])[0])
    assert only["status"] == "partial" and only["note"] == "traffic only, no latency"
    text = await workloads.validate_source(s, parse_workloads([WORKFLOW])[0])
    assert text["status"] == "needs_extractor" and text["messages"] == 3
    assert text["extractor_fields"] == ["workflow_operation", "workflow_duration_ms"]
    assert "'message'" in text["note"] and "for example workflow_operation, workflow_duration_ms" in text["note"]
    assert "propose the source again mapping the field name they set" in text["note"]
    # Samples are redacted and cut.
    assert text["preview"] and all(len(r["raw"]) <= workloads.MAX_LINE for r in text["preview"])
    assert "ann@example.com" not in json.dumps(text)
    # A source that maps a latency field is only asked for the operation.
    mapped = {**WORKFLOW, "fields": {"operation": "message", "latency": "duration_ms"}}
    assert workloads.extractor_fields(parse_workloads([mapped])[0]) == ["workflow_operation"]


async def test_a_partial_source_is_proposed_and_approved(setup):
    app, _, path = setup
    source = {**SOURCES[0], "fields": {k: v for k, v in SOURCES[0]["fields"].items() if k != "latency"}}
    p = await configuration.configure(app, action="propose_operations", sources=[source], evidence=[{}])
    stored = configuration.status(app)["proposals"][0]
    assert stored["evidence"]["validation"][0]["status"] == "partial"
    await configuration.configure(app, action="approve", id=p["id"])
    assert [w.name for w in app.gl(None).cfg.workloads] == ["Gateway"] and "Gateway" in path.read_text()


async def test_a_source_that_needs_an_extractor_is_saved_but_never_reaches_the_config(setup):
    app, fake, path = setup
    add_workflow_lines(fake)
    original = path.read_text()
    p = await configuration.configure(
        app, action="propose_operations", sources=[*SOURCES, WORKFLOW], evidence=[{}, {}, {}]
    )
    stored = configuration.status(app)["proposals"][0]
    checked = {v["source"]["name"]: v["status"] for v in stored["evidence"]["validation"]}
    assert stored["status"] == "pending" and checked == {
        "Gateway": "ready",
        "Functions": "ready",
        "Workflow steps": "needs_extractor",
    }
    with pytest.raises(ToolInputError, match="Workflow steps needs a Graylog extractor"):
        await configuration.configure(app, action="approve", id=p["id"])
    with pytest.raises(ToolInputError, match="Workflow steps needs a Graylog extractor"):
        configuration.preview(app, "main", p["id"])
    assert path.read_text() == original and app.gl(None).cfg.workloads == ()
    assert "Workflow" not in path.read_text() and configuration.status(app)["proposals"][0]["status"] == "pending"
    # The user removes the source by proposing again; that proposal is approved as usual.
    again = await configuration.configure(app, action="propose_operations", sources=SOURCES, evidence=[{}, {}])
    await configuration.configure(app, action="approve", id=again["id"])
    assert "Workflow" not in path.read_text() and len(app.gl(None).cfg.workloads) == 2
    # The earlier proposal can still be rejected.
    await configuration.configure(app, action="reject", id=p["id"])


async def test_other_failures_still_refuse_the_proposal(setup):
    app, fake, _ = setup
    add_workflow_lines(fake)
    for source, message in [
        ({**WORKFLOW, "query": "log_type:absent"}, "no messages"),
        ({**WORKFLOW, "fields": {"operation": "message", "latency": "missing_ms"}}, "absent"),
    ]:
        with pytest.raises(ToolInputError, match=message):
            await configuration.configure(app, action="propose_operations", sources=[source], evidence=[{}])


async def test_detection_leaves_out_a_source_that_needs_an_extractor(setup, monkeypatch):
    app, _, _ = setup
    original = workloads.validate_source

    async def validate(s, w):
        return {**await original(s, w), "status": "needs_extractor"}

    monkeypatch.setattr(workloads, "validate_source", validate)
    result = await detect.detect_operations(app, app.gl(None))
    assert result["sources"] == [] and "extractor" in result["hint"]


async def test_detection_leaves_out_a_log_type_the_redactor_masks(setup):
    app, fake, _ = setup
    for i in range(3):
        _add(fake, seconds_ago=40 + i, log_type="ops@example.com", url="/api/private", duration_ms=5)
    result = await detect.detect_operations(app, app.gl(None))
    assert result["payload"] and not any("ops@" in w["query"] for w in result["payload"])


async def test_detection_counts_in_the_streams_it_validates_in(setup, monkeypatch):
    app, _, _ = setup
    searched = []
    open_scope, gl = explorer.open_scope, app.gl(None)
    count = gl.count

    async def narrowed(*args):
        scope = await open_scope(*args)
        scope.streams = ("000000000000000000000001",)
        return scope

    async def counting(query, tr, streams):
        searched.append(tuple(streams))
        return await count(query, tr, streams)

    monkeypatch.setattr(explorer, "open_scope", narrowed)
    monkeypatch.setattr(gl, "count", counting)
    await detect.detect_operations(app, gl)
    assert searched and set(searched) == {("000000000000000000000001",)}


async def test_detection_saves_a_pending_proposal_without_applying(setup):
    app, _, path = setup
    original = path.read_text()
    p = await detect.detect_operations(app, app.gl(None))
    assert p["status"] == "pending" and path.read_text() == original
    assert p["payload"][0]["fields"]["operation"] in ("url", "request_uri", "function_name")
    assert configuration.status(app)["proposals"][0]["author"] == "detect CLI"


async def test_detection_maps_a_code_field_when_the_log_type_has_one(setup):
    app, fake, _ = setup
    for i in range(6):
        _add(
            fake,
            seconds_ago=60 + i,
            log_type="gateway",
            url=f"https://api.test/api/orders/{i}/pay",
            status_code=500,
            errorCode="PAYMENT_DECLINED",
        )
    p = await detect.detect_operations(app, app.gl(None))
    gateway = next(s for s in p["payload"] if s["fields"]["operation"] == "url")
    assert gateway["fields"]["code"] == "errorCode"
    # A code on every line of the log type is no sign of failure.
    assert "failure" not in gateway
    assert all("code" not in s["fields"] for s in p["payload"] if s is not gateway)


async def test_detection_suggests_a_business_failure_for_a_sparse_error_code(setup):
    app, fake, _ = setup
    for i in range(6):
        _add(
            fake,
            seconds_ago=60 + i,
            log_type="gateway",
            url=f"https://api.test/api/orders/{i}/pay",
            status_code=503 if i == 0 else 200,
            **({"errorCode": "PAYMENT_DECLINED"} if i < 2 else {}),
        )
    p = await detect.detect_operations(app, app.gl(None))
    gateway = next(s for s in p["payload"] if s["fields"]["operation"] == "url")
    # The 503 stays technical; the code logged at 200 is what only the business class can count.
    assert gateway["failure"] == {"business": "_exists_:errorCode AND NOT status_code:[500 TO 599]"}
    checked = next(v for v in p["evidence"]["validation"] if v["source"]["name"] == gateway["name"])
    assert checked["failure_counts"] == {"business": 1}


async def test_monitor_checks_are_exact_seasonal_and_sustained(setup, monkeypatch):
    app, fake, path = setup
    monitor = {
        "operation": OPERATION,
        "rules": ["p95 > 1s", "err > 2%", "traffic < 50%", "new error code"],
        "for": "5m",
        "baseline": "1d",
    }
    activate(app, path, [SOURCES[0]], monitor)
    for day in (1, 2, 3):
        for i in range(20):
            _add(
                fake,
                seconds_ago=day * 86400 + 60 + i,
                source="acme-gateway",
                log_type="gateway",
                backend="orders-api",
                url=f"/api/orders/{i + 100}/pay",
                method="POST",
                duration_ms=50,
                status_code=200,
            )
    now = 1_800_000_000
    monkeypatch.setattr(monitors.time, "time", lambda: now)
    first = (await monitors.check_instance(app, "main"))[0]
    assert first["count"] == 6 and first["baseline_count"] == 20
    assert [r["value"] for r in first["checks"]] == [4000, 16.667, 30, ["503"]]
    assert first["state"] == "pending"
    now += 300
    second = (await monitors.check_instance(app, "main"))[0]
    assert second["state"] == "breached"
    result = await scan.scan(app, rules=["monitors"], samples=False)
    assert result["findings"][0]["group"] == "monitors" and result["monitors"][0]["state"] == "breached"
    now += 601
    assert (await monitors.check_instance(app, "main"))[0]["state"] == "pending"


async def test_missing_baseline_and_no_latency_data_are_unknown(setup):
    app, _, path = setup
    monitor = {"operation": OPERATION, "rules": ["traffic < 50%"], "for": "10m", "baseline": "7d"}
    activate(app, path, [SOURCES[0]], monitor)
    result = (await monitors.check_instance(app, "main"))[0]
    assert result["state"] == "unknown" and result["baseline_count"] is None
    assert configuration.status(app)["states"][0]["state"] == "unknown"


async def test_monitor_proposals_require_approved_sources_and_stay_pending(setup):
    app, _, path = setup
    with pytest.raises(ToolInputError, match="source"):
        await configuration.configure(app, action="propose_monitor", operation=OPERATION, rules=["p95 > 1s"])
    activate(app, path, [SOURCES[0]])
    p = await configuration.configure(
        app, action="propose_monitor", operation=OPERATION, rules=["p95 > 1s", "err > 2%"], window="5m", baseline="7d"
    )
    assert not app.gl(None).cfg.monitors
    assert p["payload"][0]["source"] == "Gateway"
    await configuration.configure(app, action="approve", id=p["id"])
    assert app.gl(None).cfg.monitors[0].window == "5m"


STEPS = [
    {"tool": "describe", "arguments": "what=fields", "result": "42 fields"},
    {"tool": "aggregate", "arguments": "kind=top field=log_type range=24h", "result": "gateway 9, consumer 3"},
]


async def test_steps_are_stored_redacted_and_cut_with_the_proposal(setup):
    app, _, _ = setup
    steps = [
        *STEPS,
        {"tool": "search_logs", "arguments": "user:ann@example.com " + "q" * 400, "result": "line one\n  line two"},
    ]
    p = await configuration.configure(app, action="propose_operations", sources=SOURCES, evidence=[{}, {}], steps=steps)
    stored = configuration.status(app)["proposals"][0]["steps"]
    assert stored[:2] == STEPS
    assert "ann@example.com" not in json.dumps(stored) and "[EMAIL]" in stored[2]["arguments"]
    assert len(stored[2]["arguments"]) == configuration.MAX_STEP_TEXT and stored[2]["arguments"].endswith("…")
    assert stored[2]["result"] == "line one line two"
    assert "steps" not in p
    # Monitor proposals share the same field.
    activate(app, setup[2], [SOURCES[0]])
    m = await configuration.configure(
        app, action="propose_monitor", operation=OPERATION, rules=["err > 2%"], steps=STEPS[:1]
    )
    row = next(x for x in configuration.status(app)["proposals"] if x["id"] == m["id"])
    assert row["steps"] == STEPS[:1]


async def test_a_secret_across_the_cut_is_redacted_whole_not_cut_into_a_leftover(setup):
    app, _, _ = setup
    token = "eyJ" + "a" * 20 + ".eyJ" + "b" * 20 + "." + "c" * 20
    # The token starts a few characters before the cut: cutting first would leave "eyJa" that no rule matches.
    arguments = "q" * (configuration.MAX_STEP_TEXT - 6) + " " + token
    await configuration.configure(
        app,
        action="propose_operations",
        sources=SOURCES,
        evidence=[{}, {}],
        steps=[{"tool": "x", "arguments": arguments}],
    )
    stored = configuration.status(app)["proposals"][0]["steps"][0]["arguments"]
    assert "eyJ" not in stored and "aaaa" not in stored and len(stored) <= configuration.MAX_STEP_TEXT


async def test_a_proposal_without_steps_has_an_empty_list_and_old_databases_gain_the_column(setup):
    app, _, _ = setup
    await configuration.configure(app, action="propose_operations", sources=SOURCES, evidence=[{}, {}])
    assert configuration.status(app)["proposals"][0]["steps"] == []
    with configuration.database() as con, con:
        # The table as older versions made it, without the steps column (DROP COLUMN needs SQLite 3.35).
        con.execute(
            "CREATE TABLE old AS SELECT id, target, instance, created, author, kind, status, payload, evidence, "
            "before_text, after_text, changed, before_hash, after_hash FROM proposals"
        )
        con.execute("DROP TABLE proposals")
        con.execute("ALTER TABLE old RENAME TO proposals")
        assert "steps" not in {r[1] for r in con.execute("PRAGMA table_info(proposals)")}
    with configuration.database() as con:
        assert "steps" in {r[1] for r in con.execute("PRAGMA table_info(proposals)")}
    assert configuration.status(app)["proposals"][0]["steps"] == []


async def test_steps_stay_with_the_proposal_after_approve_and_reject_and_a_stale_approve_is_refused(setup):
    app, _, path = setup
    first = await configuration.configure(
        app, action="propose_operations", sources=SOURCES, evidence=[{}, {}], steps=STEPS[:1]
    )
    second = await configuration.configure(
        app, action="propose_operations", sources=SOURCES[:1], evidence=[{}], steps=STEPS
    )

    def steps_of(proposal):
        return next(x for x in configuration.status(app)["proposals"] if x["id"] == proposal["id"])["steps"]

    await configuration.configure(app, action="approve", id=first["id"])
    assert steps_of(first) == STEPS[:1] and steps_of(second) == STEPS
    written = path.read_text()
    with pytest.raises(ToolInputError, match="changed"):
        await configuration.configure(app, action="approve", id=second["id"])
    assert path.read_text() == written
    await configuration.configure(app, action="reject", id=second["id"])
    shown = {x["id"]: x for x in configuration.status(app)["proposals"]}
    assert shown[second["id"]]["status"] == "rejected" and shown[second["id"]]["steps"] == STEPS
    assert shown[first["id"]]["status"] == "approved" and shown[first["id"]]["steps"] == STEPS[:1]


@pytest.mark.parametrize(
    ("steps", "message"),
    [
        ([{"tool": "describe"}] * 31, "at most 30"),
        ([{"arguments": "x"}], "needs a tool"),
        (["describe"], "needs a tool"),
        ([{"tool": "describe", "arguments": {"a": 1}}], "short string"),
    ],
)
async def test_invalid_steps_are_refused(setup, steps, message):
    app, _, _ = setup
    with pytest.raises(ToolInputError, match=message):
        await configuration.configure(app, action="propose_operations", sources=SOURCES, evidence=[{}, {}], steps=steps)
    assert configuration.status(app)["proposals"] == []


async def test_admin_routes_support_levels_approval_and_instance_isolation(setup):
    from graylog_mcp.admin.app import AdminState, build_app

    app, fake, path = setup
    state = AdminState(path.parent, path, "tok", transport=fake.transport, allowed_hosts=("testserver",))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_app(state)),
        base_url="http://testserver",
        headers={"X-Admin-Token": "tok"},
    ) as client:
        initial = await client.get("/api/explorer?level=operation")
        assert initial.status_code == 200 and initial.json()["configured"] is False
        p = (
            await client.post(
                "/api/operations", json={"action": "propose_operations", "sources": SOURCES, "evidence": [{}, {}]}
            )
        ).json()
        assert p["status"] == "pending"
        approval = await client.post("/api/operations", json={"action": "approve", "id": p["id"]})
        assert approval.status_code == 200, approval.text
        result = await client.get("/api/explorer?level=operation&service=orders-api")
        assert result.status_code == 200 and result.json()["sources"][0]["rows"][0]["count"] == 6
        assert (await client.get("/api/explorer?level=nope")).status_code == 400
        assert (await client.post("/api/operations", json={"action": "approve"})).status_code == 400
        assert (await client.get("/api/operations", headers={"X-Admin-Token": "bad"})).status_code == 401
    # A config at a different path and a replacement endpoint cannot see the proposal.
    other = replace(app.config, source=str(path.parent / "other.toml"))
    (path.parent / "other.toml").write_text(path.read_text())
    app.config = other
    assert configuration.status(app)["proposals"] == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://api.test/orders/123?x=1", "/orders/{id}"),
        ("/orders/11111111-2222-3333-4444-555555555555#details", "/orders/{uuid}"),
        ("/v1/orders/abc", "/v1/orders/abc"),
    ],
)
def test_normalization(value, expected):
    assert workloads.normalize_route(value) == expected


def test_route_filters_match_only_the_template_and_escape_lucene_input():
    query = monitors.route_filter("request.url", "/api/orders/{id}/pay", True)
    pred = compile_query(query)
    assert pred({"request.url": "https://api.test/api/orders/42/pay?x=1"})
    assert pred({"request.url": "//api.test/api/orders/42/pay"})
    assert pred({"request.url": "HTTPS://api.test/api/orders/42/pay"})
    assert not pred({"request.url": "/api/orders/42/cancel"})
    assert not pred({"request.url": "/api/orders/abc/pay"})


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "unknown"},
        {"normalize": "yes"},
        {"latency_unit": "minutes"},
        {"fields": {}},
        {"fields": {"operation": "url", "status": "status", "ok": "ok"}},
        {"unknown": True},
    ],
)
def test_invalid_sources_are_refused(change):
    with pytest.raises(ConfigError):
        parse_workloads([{**SOURCES[0], **change}])


@pytest.mark.parametrize("rule", ["p95 > 0ms", "err > 200%", "traffic > 50%", "p95 < 5s", "code:500"])
def test_invalid_monitor_rules_are_refused(rule):
    with pytest.raises(ConfigError):
        parse_monitors([{"operation": OPERATION, "rules": [rule]}])


def test_toml_round_trip_handles_nested_source_fields():
    data = {"instances": {"acme/prod": {"workloads": copy.deepcopy(SOURCES)}}}
    import tomllib

    assert tomllib.loads(configfile.render(data)) == data


async def test_external_approval_reloads_existing_agent_app_and_removal_is_pending(setup):
    app, fake, _ = setup
    other = App.create(app.config, transport=fake.transport)
    # Separate in-memory config maps, as in an admin process beside an MCP process.
    other.config = replace(other.config, instances=dict(other.config.instances))
    p = await propose(app)
    await configuration.configure(other, action="approve", id=p["id"])
    assert not app.gl(None).cfg.workloads
    assert len(configuration.status(app)["workloads"]) == 2
    m = await configuration.configure(app, action="propose_monitor", operation=OPERATION, rules=["p95 > 1s"])
    await configuration.configure(app, action="approve", id=m["id"])
    removal = await configuration.configure(app, action="propose_monitor", operation=OPERATION, rules=[])
    assert app.gl(None).cfg.monitors
    await configuration.configure(app, action="approve", id=removal["id"])
    assert not app.gl(None).cfg.monitors


async def test_included_config_edits_cannot_be_overwritten_by_a_pending_proposal(setup):
    app, _, path = setup
    include = path.parent / "team.toml"
    include.write_text('[instances.main]\ndescription = "original"\n')
    data = configfile.load_raw(path)
    data["include"] = ["team.toml"]
    configfile.save(path, data)
    p = await propose(app)
    include.write_text('[instances.main]\ndescription = "newer edit"\n')
    # approval writes the main file only, so an edit in the include survives it
    assert (await configuration.configure(app, action="approve", id=p["id"]))["status"] == "approved"
    assert "newer edit" in include.read_text()
    # an include that changes what the proposal touches makes it stale
    await configuration.configure(app, action="undo", id=p["id"])
    q = await propose(app)
    edited = configfile.render({"instances": {"main": {"description": "newer edit", "workloads": SOURCES[:1]}}})
    include.write_text(edited)
    with pytest.raises(ToolInputError, match="have changed"):
        await configuration.configure(app, action="approve", id=q["id"])
    assert include.read_text() == edited


async def test_checker_lifecycle_is_used_by_standalone_and_shared_admin(setup, monkeypatch):
    import asyncio

    from graylog_mcp.__main__ import with_admin
    from graylog_mcp.admin.app import AdminState, build_app

    _, fake, path = setup
    started, stopped = asyncio.Event(), asyncio.Event()

    async def checker(_get_app):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(monitors, "checker_loop", checker)
    admin = build_app(AdminState(path.parent, path, "tok", transport=fake.transport))

    async def parent(_scope, _receive, _send):
        await asyncio.wait_for(started.wait(), 1)
        assert not stopped.is_set()

    await with_admin(parent, admin)({"type": "lifespan"}, None, None)
    assert stopped.is_set()
    started.clear()
    stopped.clear()
    async with admin.lifespan(admin):
        await asyncio.wait_for(started.wait(), 1)
    assert stopped.is_set()


async def test_configure_mcp_annotation_and_budget(setup):
    from graylog_mcp.server import build_server

    app, _, _ = setup
    server = build_server(app)
    tool = next(t for t in await server.list_tools() if t.name == "configure")
    assert tool.annotations.read_only_hint is False
    result = await server.call_tool("configure", {"action": "status"})
    assert json.loads(result.content[0].text)["workloads"] == []
    original = app.config
    app.config = replace(original, limits=replace(original.limits, max_output_chars=2000))
    large = {"id": "proposal-id", "status": "pending", "evidence": [{"text": "x" * 10000}]}
    bounded = configuration.bounded(app, large)
    assert len(json.dumps(bounded)) < 2000 and bounded["truncated"]


def test_detect_operations_cli_saves_pending_and_refuses_auto_apply(setup, monkeypatch, capsys):
    from graylog_mcp.__main__ import main
    from graylog_mcp.setup import connect

    _, fake, path = setup
    original = path.read_text()
    monkeypatch.setattr(connect, "TRANSPORT", fake.transport)
    assert main(["detect", "--config", str(path), "--operations", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "pending" and path.read_text() == original
    with pytest.raises(SystemExit) as exc:
        main(["detect", "--operations", "--apply"])
    assert exc.value.code == 2


@pytest.mark.parametrize("bound", [True, False])
async def test_zero_traffic_breaches_with_two_api_sources(setup, monkeypatch, bound):
    app, fake, path = setup
    other = {
        **SOURCES[0],
        "name": "Interceptor API",
        "query": 'log_type:"interceptor"',
        "fields": {**SOURCES[0]["fields"], "operation": "request_uri"},
    }
    activate(app, path, [SOURCES[0], other])
    p = await configuration.configure(
        app, action="propose_monitor", operation=OPERATION, source="Gateway", rules=["traffic < 50%"], window="5m"
    )
    assert p["payload"][0]["source"] == "Gateway"
    await configuration.configure(app, action="approve", id=p["id"])
    if not bound:
        data = configfile.load_raw(path)
        data["instances"]["main"]["monitors"][0].pop("source")
        configfile.save(path, data)
        configuration.refresh(app)
    pred = compile_query(monitors.operation_filter(app.gl(None).cfg.workloads[0], OPERATION))
    fake.messages = [m for m in fake.messages if not pred(m)]
    # Restore only seasonal operation traffic after removing every current matching request.
    for day in (1, 2, 3):
        _add(
            fake,
            seconds_ago=day * 86400 + 60,
            log_type="gateway",
            backend="orders-api",
            url="/api/orders/123/pay",
            method="POST",
            status_code=200,
            duration_ms=50,
        )
    now = 1_800_000_000
    monkeypatch.setattr(monitors.time, "time", lambda: now)
    first = (await monitors.check_instance(app, "main"))[0]
    assert first["count"] == 0 and first["baseline_count"] == 1 and first["state"] == "pending"
    now += 300
    second = (await monitors.check_instance(app, "main"))[0]
    assert second["state"] == "breached" and second["checks"][0]["value"] == 0
    result = await scan.scan(app, rules=["monitors"], samples=False)
    assert result["findings"][0]["group"] == "monitors" and not result.get("skipped")


@pytest.mark.parametrize("edit", ["invalid", "url", "removed", "missing"])
async def test_scan_retains_loaded_settings_when_disk_config_cannot_refresh(setup, edit, caplog):
    app, _, path = setup
    activate(app, path, [SOURCES[0]], {"operation": OPERATION, "source": "Gateway", "rules": ["p95 > 1s"]})
    loaded = app.gl(None).cfg
    if edit == "invalid":
        path.write_text("[instances.main\n")
    elif edit == "url":
        data = configfile.load_raw(path)
        data["instances"]["main"]["url"] = "https://other-graylog.test"
        configfile.save(path, data)
    elif edit == "removed":
        configfile.save(
            path, {"instances": {"other": {"url": "https://other-graylog.test", "token_env": "TEST_GRAYLOG_TOKEN"}}}
        )
    else:
        path.unlink()
    result = await scan.scan(app, rules=["monitors"], samples=False)
    assert result["checked"] == 1 and result["monitors"][0]["state"] == "pending"
    assert app.gl(None).cfg == loaded
    if edit != "missing":
        assert "keeping the loaded configuration" in caplog.text


async def test_breakdown_batches_error_and_slow_counts_for_all_templates(setup, monkeypatch):
    from graylog_mcp.explorer import open_scope

    app, fake, path = setup
    fake.messages = []
    for i in range(20):
        _add(
            fake,
            seconds_ago=60,
            log_type="gateway",
            backend="orders-api",
            method="GET",
            url=f"/route-{i}",
            duration_ms=1500,
            status_code=503,
        )
    activate(app, path)
    s = await open_scope(app, "main", "*", None, "1h", None, None)
    count, aggregate = app.gl(None).count, app.gl(None).aggregate
    calls = {"count": 0, "aggregate": 0}

    async def counted(*args, **kwargs):
        calls["count"] += 1
        return await count(*args, **kwargs)

    async def aggregated(*args, **kwargs):
        calls["aggregate"] += 1
        return await aggregate(*args, **kwargs)

    monkeypatch.setattr(app.gl(None), "count", counted)
    monkeypatch.setattr(app.gl(None), "aggregate", aggregated)
    result = await workloads.source_breakdown(s, app.gl(None).cfg.workloads[0], 20)
    assert len(result["rows"]) == 20
    assert all(r["errors"] == 1 and r["slow"]["1000"] == 1 for r in result["rows"])
    assert calls == {"count": 0, "aggregate": 25}


async def test_client_errors_do_not_fire_server_error_rules(setup):
    app, fake, path = setup
    activate(app, path, [SOURCES[0]], {"operation": OPERATION, "rules": ["err > 2%", "new error code"]})
    for status in (401, 404):
        _add(
            fake,
            seconds_ago=60,
            log_type="gateway",
            backend="orders-api",
            method="POST",
            url="/api/orders/1/pay",
            duration_ms=20,
            status_code=status,
        )
    for day in (1, 2, 3):
        _add(
            fake,
            seconds_ago=day * 86400 + 60,
            log_type="gateway",
            backend="orders-api",
            method="POST",
            url="/api/orders/1/pay",
            duration_ms=20,
            status_code=503,
        )
    result = (await monitors.check_instance(app, "main"))[0]
    assert result["errors"] == 1 and result["checks"][0]["value"] == 12.5
    assert result["checks"][1]["value"] == [] and result["checks"][1]["breached"] is False


async def test_detection_skips_failed_candidates_and_removes_text_numeric_roles(setup, monkeypatch):
    app, fake, _ = setup
    _add(fake, seconds_ago=60, log_type="textual", url="/tasks", status="SUCCESS", duration="fast")
    _add(fake, seconds_ago=60, log_type="bad", url="/bad")
    original = workloads.validate_source

    async def validate(s, w):
        if 'log_type:"bad"' in w.query:
            raise ToolInputError("bad candidate")
        return await original(s, w)

    monkeypatch.setattr(workloads, "validate_source", validate)
    p = await detect.detect_operations(app, app.gl(None))
    assert p["status"] == "pending"
    assert any('log_type:"gateway"' in w["query"] for w in p["payload"])
    textual = next(w for w in p["payload"] if 'log_type:"textual"' in w["query"])
    assert "status" not in textual["fields"] and "latency" not in textual["fields"]
    assert all('log_type:"bad"' not in w["query"] for w in p["payload"])


async def test_operation_identity_round_trips_spaces_quotes_and_backslashes(setup):
    app, fake, path = setup
    activate(app, path, [SOURCES[0]])
    service, method, route = 'orders "API" \\ worker', "POST bulk", "/order items"
    _add(
        fake,
        seconds_ago=60,
        log_type="gateway",
        backend=service,
        method=method,
        url=route,
        duration_ms=50,
        status_code=200,
    )
    result = await workloads.breakdown(app, service=service)
    row = result["sources"][0]["rows"][0]
    assert row["key"] == workloads.operation_key(service, method, route)
    p = await configuration.configure(
        app, action="propose_monitor", source="Gateway", operation=row["key"], rules=["p95 > 1s"]
    )
    assert p["status"] == "pending"
    with pytest.raises(ToolInputError, match="redacted operation"):
        await configuration.configure(
            app, action="propose_monitor", operation="[REDACTED] POST /orders", rules=["p95 > 1s"]
        )


@pytest.mark.parametrize("grouped", [True, False])
async def test_approval_preserves_comments_and_merges_into_the_include_layout(setup, grouped):
    app, fake, path = setup
    include = path.parent / "team.toml"
    table = "groups.acme.environments.prod" if grouped else 'instances."acme/prod"'
    include.write_text(
        f'# Included environment\n[{table}]\nurl = "https://graylog.test"\ntoken_env = "TEST_GRAYLOG_TOKEN"\n'
    )
    original = '# Keep this comment\ninclude = ["team.toml"] # and this one\ntimezone = "UTC"\n'
    path.write_text(original)
    included = include.read_text()
    app = App.create(
        configfile.validate(configfile.load_raw(path), source=str(path), base_dir=path.parent), transport=fake.transport
    )
    p = await propose(app)
    await configuration.configure(app, action="approve", id=p["id"])
    assert path.read_text().startswith(original)
    assert include.read_text() == included
    effective = configfile.validate(configfile.load_raw(path), base_dir=path.parent)
    assert list(effective.instances) == ["acme/prod"] and len(effective.instances["acme/prod"].workloads) == 2
    raw = configfile.load_raw(path)
    assert ("groups" if grouped else "instances") in raw
    await configuration.configure(app, action="undo", id=p["id"])
    assert path.read_text() == original and include.read_text() == included


async def test_scans_observe_without_advancing_live_monitor_timers(setup, monkeypatch):
    app, _, path = setup
    activate(app, path, [SOURCES[0]], {"operation": OPERATION, "rules": ["p95 > 1s"], "for": "5m"})
    now = 1_800_000_000
    monkeypatch.setattr(monitors.time, "time", lambda: now)
    await scan.scan(app, rules=["monitors"], samples=False)
    assert configuration.status(app)["states"] == []
    await monitors.check_instance(app, "main")
    before = configuration.status(app)["states"]
    now += 300
    result = await scan.scan(app, rules=["monitors"], samples=False)
    assert result["monitors"][0]["state"] == "breached"
    assert configuration.status(app)["states"] == before
    critical = await scan.scan(app, rules=["monitors"], min_severity="critical", samples=False)
    assert critical["checked"] == 0 and critical["findings"] == [] and "left_out" in critical


async def test_checker_subtracts_work_time_from_its_cadence(setup, monkeypatch):
    app, _, path = setup
    activate(app, path, [SOURCES[0]], {"operation": OPERATION, "rules": ["p95 > 1s"]})
    sleep = asyncio.sleep
    delays = []

    async def get_app():
        return app

    async def check(*args, **kwargs):
        await sleep(0.035)
        return []

    async def pause(delay):
        delays.append(delay)
        raise asyncio.CancelledError

    monkeypatch.setattr(monitors, "CHECK_SECONDS", 0.05)
    monkeypatch.setattr(monitors, "check_instance", check)
    monkeypatch.setattr(monitors.asyncio, "sleep", pause)
    with pytest.raises(asyncio.CancelledError):
        await monitors.checker_loop(get_app)
    assert len(delays) == 1 and 0 <= delays[0] < 0.03


async def test_slow_monitor_times_out_without_blocking_another_monitor(setup, monkeypatch):
    app, _, path = setup
    activate(app, path, [SOURCES[0]], {"operation": OPERATION, "rules": ["p95 > 1s"]})
    data = configfile.load_raw(path)
    data["instances"]["main"]["monitors"].append(
        {"operation": "orders-api GET /api/orders/{id}/pay", "rules": ["p95 > 1ms"]}
    )
    configfile.save(path, data)
    configuration.refresh(app)
    original = monitors.evaluate

    async def evaluate(s, monitor):
        if monitor.operation == OPERATION:
            await asyncio.Event().wait()
        return await original(s, monitor)

    monkeypatch.setattr(monitors, "evaluate", evaluate)
    monkeypatch.setattr(monitors, "CHECK_TIMEOUT", 0.05)
    states = await monitors.check_instance(app, "main")
    assert states[0]["state"] == "unknown" and "time budget" in states[0]["checks"][0]["note"]
    assert states[1]["state"] == "pending"


async def test_preview_is_what_approval_writes(setup):
    app, _, path = setup
    path.write_text(path.read_text() + "\n# Keep this comment\n")
    p = await propose(app)
    before = path.read_text()
    shown = configuration.preview(app, "main", p["id"])
    assert path.read_text() == before  # nothing written
    assert shown["kind"] == "workloads"
    assert "[[instances.main.workloads]]" in shown["toml"] and "Gateway" in shown["toml"]
    await configuration.configure(app, action="approve", id=p["id"])
    written = path.read_text()
    assert shown["toml"] in written
    assert tomllib.loads(shown["toml"])["instances"]["main"] == {
        "workloads": tomllib.loads(written)["instances"]["main"]["workloads"]
    }
    assert "# Keep this comment" in written and "# Keep this comment" not in shown["toml"]
    with pytest.raises(ToolInputError, match="approved proposal writes nothing"):
        configuration.preview(app, "main", p["id"])


async def test_preview_of_a_monitor_proposal_and_a_removal(setup):
    app, _, path = setup
    activate(app, path)
    m = await configuration.configure(
        app, action="propose_monitor", operation=OPERATION, rules=["p95 > 1s"], window="5m", baseline="7d"
    )
    shown = tomllib.loads(configuration.preview(app, "main", m["id"])["toml"])["instances"]["main"]
    assert shown["monitors"] == [
        {"operation": OPERATION, "source": "Gateway", "rules": ["p95 > 1s"], "for": "5m", "baseline": "7d"}
    ]
    await configuration.configure(app, action="approve", id=m["id"])
    removal = await configuration.configure(app, action="propose_monitor", operation=OPERATION, rules=[])
    assert tomllib.loads(configuration.preview(app, "main", removal["id"])["toml"])["instances"]["main"] == {
        "monitors": []
    }


async def test_preview_refuses_what_approval_refuses(setup):
    app, _, path = setup
    first = await propose(app)
    with pytest.raises(ToolInputError, match="not found"):
        configuration.preview(app, "main", "nope")
    data = configfile.load_raw(path)
    data["instances"]["main"]["workloads"] = SOURCES[:1]
    configfile.save(path, data)
    with pytest.raises(ToolInputError, match="have changed"):
        configuration.preview(app, "main", first["id"])
    with pytest.raises(ToolInputError, match="have changed"):
        await configuration.configure(app, action="approve", id=first["id"])


async def test_admin_preview_route(setup):
    from graylog_mcp.admin.app import AdminState, build_app

    _app, fake, path = setup
    path.write_text(path.read_text() + '\n# token = "fake-token-preview"\n')
    state = AdminState(path.parent, path, "tok", transport=fake.transport, allowed_hosts=("testserver",))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_app(state)),
        base_url="http://testserver",
        headers={"X-Admin-Token": "tok"},
    ) as client:
        p = (
            await client.post(
                "/api/operations", json={"action": "propose_operations", "sources": SOURCES, "evidence": [{}, {}]}
            )
        ).json()
        shown = await client.get("/api/operations/preview", params={"id": p["id"]})
        assert shown.status_code == 200 and "[[instances.main.workloads]]" in shown.json()["toml"]
        assert "fake-token-preview" not in shown.text and "TEST_GRAYLOG_TOKEN" not in shown.text
        assert (await client.get("/api/operations/preview", params={"id": "nope"})).status_code == 400
        assert (await client.get("/api/operations/preview", headers={"X-Admin-Token": "bad"})).status_code == 401


async def test_preview_leaves_out_the_rest_of_the_config(setup):
    app, _, path = setup
    data = configfile.load_raw(path)
    data["instances"]["main"]["description"] = "fake-token-preview"
    configfile.save(path, data)
    path.write_text(path.read_text() + '\n# token = "fake-token-preview"\n')
    p = await propose(app)
    shown = configuration.preview(app, "main", p["id"])
    assert "fake-token-preview" not in json.dumps(shown) and "TEST_GRAYLOG_TOKEN" not in shown["toml"]


async def test_preview_of_a_group_environment_names_its_table(setup):
    app, fake, path = setup
    env = {"url": "https://graylog.test", "token_env": "TEST_GRAYLOG_TOKEN"}
    data = {"groups": {"acme": {"environments": {"prod": env}}}}
    configfile.save(path, data)
    app = App.create(configfile.validate(data, source=str(path)), transport=fake.transport)
    p = await configuration.configure(
        app,
        action="propose_operations",
        instance="acme/prod",
        sources=SOURCES,
        evidence=[{"coverage": "observed", "samples": []}] * 2,
    )
    shown = configuration.preview(app, "acme/prod", p["id"])
    assert list(tomllib.loads(shown["toml"])["groups"]["acme"]["environments"]["prod"]) == ["workloads"]
    assert "instances" not in tomllib.loads(shown["toml"])


async def test_preview_sees_a_config_changed_since_the_app_loaded(setup):
    app, _, path = setup
    first = await propose(app)
    data = configfile.load_raw(path)
    data["instances"]["main"]["url"] = "https://elsewhere.test"
    configfile.save(path, data)
    with pytest.raises(ToolInputError, match="instance connection changed"):
        configuration.preview(app, "main", first["id"])


async def test_function_level_keeps_the_note_of_a_source_that_cannot_filter_by_method(setup):
    app, _, path = setup
    activate(app, path)
    result = await workloads.breakdown(
        app, level="function", parent="/api/orders/{id}/pay", service="orders-api", method="POST"
    )
    part = result["sources"][0]
    assert part["source"] == "Functions" and part["rows"]
    assert part["note"] == "No method field; all methods sharing this parent are included."


async def test_one_operation_comes_with_its_own_figures_and_a_series_in_four_searches(setup):
    app, fake, path = setup
    activate(app, path)
    for window in ("1h", "30d"):
        before = len([r for r in fake.requests if r.method == "POST"])
        result = await workloads.operation_series(
            app, range=window, source="Gateway", service="orders-api", method="POST", parent="/api/orders/{id}/pay"
        )
        searches = len([r for r in fake.requests if r.method == "POST"]) - before
        # Never one search per bucket: the aggregation, the two histograms and the status mix, however long the window.
        assert searches == 4
        op = result["operation"]
        assert op["key"] == OPERATION and op["count"] == 6 and op["errors"] == 1 and op["error_pct"] == 16.67
        assert op["latency_ms"] == {"p50": 300, "p95": 4000, "p99": 4000}
        assert op["query"] and "fake-secret" not in json.dumps(result)
        assert op["status_mix"] == {"2xx": 5, "3xx": 0, "4xx": 0, "5xx": 1, "other": 0}
        assert op["error_codes"] is None and op["error_codes_more"] is False
        row = next(
            r
            for r in (await workloads.breakdown(app, range=window, source="Gateway"))["sources"][0]["rows"]
            if r["key"] == OPERATION
        )
        assert {k: op[k] for k in ("key", "count", "errors", "latency_ms")} == {
            k: row[k] for k in ("key", "count", "errors", "latency_ms")
        }
        buckets = result["buckets"]
        assert 1 <= len(buckets) <= 61 and buckets == sorted(buckets, key=lambda b: b["t"])
        assert sum(b["count"] for b in buckets) == 6 and sum(b["errors"] for b in buckets) == 1
        assert max(b["latency_ms"]["p95"] for b in buckets) == 4000
        assert all(b["t"] % (result["interval_s"] * 1000) == 0 for b in buckets)
    assert result["interval_s"] == 43200


async def test_series_of_an_operation_without_latency_or_status_fields(setup):
    app, _, path = setup
    source = {**SOURCES[0], "fields": {"service": "backend", "operation": "url", "method": "method"}}
    activate(app, path, [source])
    result = await workloads.operation_series(
        app, source="Gateway", service="orders-api", method="POST", parent="/api/orders/{id}/pay"
    )
    assert result["operation"]["count"] == 6 and result["operation"]["errors"] is None
    assert "latency_ms" not in result["operation"] and result["operation"]["error_pct"] is None
    assert all(b["errors"] is None and b["latency_ms"] is None for b in result["buckets"])


async def test_series_of_an_operation_with_no_traffic_or_redacted_values_has_no_operation(setup):
    from graylog_mcp.redact import Redactor

    app, _, path = setup
    activate(app, path)
    args = {"source": "Gateway", "service": "orders-api", "method": "POST"}
    missing = await workloads.operation_series(app, parent="/api/orders/{id}/refund", **args)
    assert missing["operation"] is None and missing["buckets"] == [] and missing["note"] is None
    app.redactor = Redactor(replace(app.config.redaction, extra_sensitive_fields=("url",)))
    hidden = await workloads.operation_series(app, parent="/api/orders/{id}/pay", **args)
    assert hidden["operation"] is None and "redacted" in hidden["note"]


async def test_series_needs_a_named_operation_of_an_api_source(setup):
    app, _, path = setup
    activate(app, path)
    with pytest.raises(ToolInputError, match="requires parent"):
        await workloads.operation_series(app, source="Gateway")
    with pytest.raises(ToolInputError, match="unknown operation source"):
        await workloads.operation_series(app, source="Functions", parent="/api/orders/{id}/pay")


async def test_admin_route_answers_a_series_request(setup):
    from graylog_mcp.admin.app import AdminState, build_app

    app, fake, path = setup
    activate(app, path)
    state = AdminState(path.parent, path, "tok", transport=fake.transport, allowed_hosts=("testserver",))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_app(state)),
        base_url="http://testserver",
        headers={"X-Admin-Token": "tok"},
    ) as client:
        query = "series=1&source=Gateway&service=orders-api&method=POST&parent=/api/orders/%7Bid%7D/pay"
        found = await client.get(f"/api/explorer/operations?{query}")
        assert found.status_code == 200, found.text
        assert found.json()["operation"]["count"] == 6 and found.json()["buckets"]
        assert (await client.get("/api/explorer/operations?series=1&source=Gateway")).status_code == 400
        assert (await client.get("/api/explorer/operations?level=operation")).json()["sources"] is not None


async def test_series_without_a_source_takes_the_one_with_the_most_requests(setup):
    app, _, path = setup
    second = {**SOURCES[0], "name": "Mirror", "query": 'log_type:"gateway" AND duration_ms:>1000'}
    activate(app, path, [SOURCES[0], second, SOURCES[1]])
    result = await workloads.operation_series(app, service="orders-api", method="POST", parent="/api/orders/{id}/pay")
    assert result["source"] == "Gateway" and result["operation"]["count"] == 6
    none = await workloads.operation_series(app, parent="/api/orders/{id}/refund")
    assert none["operation"] is None and none["buckets"] == []


async def test_status_mix_and_error_codes_of_one_operation_cost_one_search_each(setup):
    app, fake, path = setup
    source = {**SOURCES[0], "fields": {**SOURCES[0]["fields"], "code": "error_code"}}
    activate(app, path, [source])
    extra = {"log_type": "gateway", "backend": "orders-api", "method": "POST", "source": "acme-gateway"}
    url = "https://api.test/api/orders/9/pay"
    for status, code, ago in ((404, "NOT_FOUND", 70), (502, "BANK_DOWN", 71), (503, "UPSTREAM_TIMEOUT", 72)):
        _add(fake, seconds_ago=ago, url=url, duration_ms=50, status_code=status, error_code=code, **extra)
    _add(fake, seconds_ago=73, url=url, duration_ms=50, status_code=503, error_code="UPSTREAM_TIMEOUT", **extra)
    _add(fake, seconds_ago=74, url=url, duration_ms=50, **extra)
    before = len([r for r in fake.requests if r.method == "POST"])
    result = await workloads.operation_series(
        app, source="Gateway", service="orders-api", method="POST", parent="/api/orders/{id}/pay"
    )
    assert len([r for r in fake.requests if r.method == "POST"]) - before == 5
    op = result["operation"]
    assert op["count"] == 11 and op["errors"] == 4
    assert op["status_mix"] == {"2xx": 5, "3xx": 0, "4xx": 1, "5xx": 4, "other": 1}
    # codes of every request that has one, the 404 included; the first has the most
    assert op["error_codes"][0] == {"code": "UPSTREAM_TIMEOUT", "count": 2}
    assert {c["code"]: c["count"] for c in op["error_codes"]} == {"UPSTREAM_TIMEOUT": 2, "BANK_DOWN": 1, "NOT_FOUND": 1}
    assert op["error_codes_more"] is False


async def test_error_codes_are_capped_redacted_and_merged(setup):
    from graylog_mcp.redact import Redactor

    app, fake, path = setup
    source = {**SOURCES[0], "fields": {**SOURCES[0]["fields"], "code": "reason"}}
    activate(app, path, [source])
    extra = {"log_type": "gateway", "backend": "orders-api", "method": "POST", "source": "acme-gateway"}
    for i in range(workloads.MAX_CODES + 2):
        _add(
            fake,
            seconds_ago=70 + i,
            url="https://api.test/api/orders/9/pay",
            status_code=500,
            reason=f"E{i:02}",
            **extra,
        )
    args = {"source": "Gateway", "service": "orders-api", "method": "POST", "parent": "/api/orders/{id}/pay"}
    result = await workloads.operation_series(app, **args)
    assert len(result["operation"]["error_codes"]) == workloads.MAX_CODES
    assert result["operation"]["error_codes_more"] is True
    app.redactor = Redactor(replace(app.config.redaction, extra_sensitive_fields=("reason",)))
    masked = (await workloads.operation_series(app, **args))["operation"]["error_codes"]
    assert len(masked) == 1 and masked[0]["count"] == workloads.MAX_CODES and not masked[0]["code"].startswith("E0")


async def test_status_mix_needs_a_status_field_and_codes_a_code_field(setup):
    app, _, path = setup
    source = {**SOURCES[0], "fields": {"service": "backend", "operation": "url", "method": "method"}}
    activate(app, path, [source])
    op = (
        await workloads.operation_series(
            app, source="Gateway", service="orders-api", method="POST", parent="/api/orders/{id}/pay"
        )
    )["operation"]
    assert op["status_mix"] is None and op["error_codes"] is None


async def test_series_without_source_explains_a_miss_with_the_note_of_the_source_that_could_tell(setup):
    app, _, path = setup
    nomethod = {**SOURCES[0], "name": "Mirror", "fields": {"service": "backend", "operation": "url"}}
    activate(app, path, [nomethod, SOURCES[0]])
    result = await workloads.operation_series(
        app, service="orders-api", method="POST", parent="/api/orders/{id}/refund"
    )
    assert result["operation"] is None and result["source"] == "Gateway" and result["note"] is None
    only = await workloads.operation_series(app, source="Mirror", service="orders-api", method="POST", parent="/x")
    assert "no method field" in only["note"]


def test_code_is_an_optional_source_role():
    source = {**SOURCES[0], "fields": {**SOURCES[0]["fields"], "code": "error_code"}}
    assert parse_workloads([source])[0].fields["code"] == "error_code"
    with pytest.raises(ConfigError):
        parse_workloads([{**SOURCES[0], "fields": {**SOURCES[0]["fields"], "codes": "x"}}])


def test_status_class_reads_numbers_and_leaves_the_rest():
    assert [workloads.status_class(v) for v in (200, "404", 503.0, "502.0", "FAILED", "inf", "")] == [
        "2xx", "4xx", "5xx", "5xx", "other", "other", "other"
    ]  # fmt: skip


def count_searches(fake):
    return len([r for r in fake.requests if r.method == "POST"])


def add_yesterday(fake, n=3):
    for i in range(n):
        _add(
            fake,
            seconds_ago=86400 + 100 + i,
            source="acme-gateway",
            log_type="gateway",
            backend="orders-api",
            url="/api/orders/9/pay",
            method="POST",
            duration_ms=100,
            status_code=200,
        )


async def test_operation_rows_carry_a_series_and_the_change_against_yesterday_for_two_more_searches(setup):
    app, fake, path = setup
    activate(app, path)
    add_yesterday(fake)
    before = count_searches(fake)
    plain = await workloads.breakdown(app, source="Gateway")
    plain_searches = count_searches(fake) - before
    assert all("trend" not in r for r in plain["sources"][0]["rows"]) and "trend" not in plain["sources"][0]
    before = count_searches(fake)
    result = await workloads.breakdown(app, source="Gateway", trend=True)
    # One date histogram and one baseline count for the whole table, however many operations
    assert count_searches(fake) - before == plain_searches + 2
    part = result["sources"][0]
    assert part["trend"] == {"against": "yesterday", "interval_s": 60, "capped": False}
    rows = {r["key"]: r for r in part["rows"]}
    pay = rows[OPERATION]["trend"]
    assert 59 <= len(pay["spark"]) <= 60 and sum(pay["spark"]) == rows[OPERATION]["count"] == 6
    assert pay["before"] == 3 and pay["change_pct"] == 100.0
    other = rows["other-api POST /api/orders/{id}/pay"]["trend"]
    assert sum(other["spark"]) == 1 and other["before"] == 0 and other["change_pct"] is None
    assert "fake-secret" not in json.dumps(result)


async def test_trend_over_a_week_compares_with_the_week_before(setup):
    app, fake, path = setup
    activate(app, path)
    _add(
        fake,
        seconds_ago=86400 * 7 + 100,
        log_type="gateway",
        backend="orders-api",
        url="/api/orders/9/pay",
        method="POST",
        duration_ms=100,
        status_code=200,
    )
    result = await workloads.breakdown(app, source="Gateway", range="7d", trend=True)
    part = result["sources"][0]
    assert part["trend"]["against"] == "previous period"
    pay = next(r for r in part["rows"] if r["key"] == OPERATION)["trend"]
    assert pay["before"] == 1 and pay["change_pct"] == 500.0


async def test_trend_of_operations_with_redacted_values_is_numbers_only(setup):
    from graylog_mcp.redact import Redactor

    app, fake, path = setup
    activate(app, path)
    add_yesterday(fake)
    app.redactor = Redactor(replace(app.config.redaction, extra_sensitive_fields=("url",)))
    result = await workloads.breakdown(app, source="Gateway", trend=True)
    rows = result["sources"][0]["rows"]
    assert rows and all(r["operation"] == "[REDACTED]" and r["trend"]["spark"] for r in rows)
    assert "/api/orders" not in json.dumps(result)
    assert sorted(r["trend"]["before"] for r in rows) == [0, 0, 3]


async def test_a_busy_baseline_is_counted_over_its_busiest_routes_and_says_so(setup):
    app, fake, path = setup
    activate(app, path)
    for i in range(30):
        _add(
            fake,
            seconds_ago=86400 + 100 + i,
            log_type="gateway",
            backend="orders-api",
            url=f"/route-{i}",
            method="GET",
            duration_ms=10,
            status_code=200,
        )
    result = await workloads.breakdown(app, source="Gateway", top=2, trend=True)
    assert result["sources"][0]["trend"]["capped"] is True
    assert (await workloads.breakdown(app, source="Gateway", trend=True))["sources"][0]["trend"]["capped"] is False


async def test_admin_route_adds_the_trend_only_when_asked(setup):
    from graylog_mcp.admin.app import AdminState, build_app

    app, fake, path = setup
    activate(app, path)
    state = AdminState(path.parent, path, "tok", transport=fake.transport, allowed_hosts=("testserver",))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_app(state)),
        base_url="http://testserver",
        headers={"X-Admin-Token": "tok"},
    ) as client:
        plain = (await client.get("/api/explorer?level=operation&source=Gateway")).json()
        asked = (await client.get("/api/explorer?level=operation&source=Gateway&trend=1")).json()
    assert "trend" not in plain["sources"][0] and "trend" in asked["sources"][0]
    assert all(r["trend"]["spark"] for r in asked["sources"][0]["rows"])


async def test_an_operation_below_the_cut_of_a_capped_baseline_has_no_earlier_figure_not_zero(setup):
    app, fake, path = setup
    activate(app, path)
    # 12 routes yesterday, each busier than the one operation of today that the busiest 10 raw routes leave out
    for i in range(12):
        for j in range(3):
            _add(fake, seconds_ago=86400 + 100 + i * 10 + j, log_type="gateway", backend="orders-api",
                 url=f"/route-{i}", method="GET", duration_ms=10, status_code=200)  # fmt: skip
    _add(fake, seconds_ago=86400 + 500, log_type="gateway", backend="orders-api", url="/route-late", method="GET",
         duration_ms=10, status_code=200)  # fmt: skip
    for key in ("/route-late", "/route-0"):
        _add(fake, seconds_ago=30, log_type="gateway", backend="orders-api", url=key, method="GET",
             duration_ms=10, status_code=200)  # fmt: skip
    result = await workloads.breakdown(app, source="Gateway", top=2, trend=True)
    part = result["sources"][0]
    assert part["trend"]["capped"] is True
    late = next(r for r in part["rows"] if r["operation"] == "/route-late")
    # it had a request yesterday, below the cut of ten: its earlier count is unknown to the page, flagged by capped
    assert late["trend"]["before"] == 0 and late["trend"]["change_pct"] is None


async def test_a_source_that_does_not_normalize_gets_an_exact_baseline(setup):
    app, fake, path = setup
    source = {**SOURCES[0], "normalize": False}
    activate(app, path, [source])
    for i in range(40):
        _add(fake, seconds_ago=86400 + 100 + i, log_type="gateway", backend="orders-api", url=f"/route-{i}",
             method="GET", duration_ms=10, status_code=200)  # fmt: skip
    _add(fake, seconds_ago=30, log_type="gateway", backend="orders-api", url="/route-39", method="GET",
         duration_ms=10, status_code=200)  # fmt: skip
    result = await workloads.breakdown(app, source="Gateway", top=2, trend=True)
    part = result["sources"][0]
    assert part["trend"]["capped"] is False  # 40 routes yesterday, more than the cut of ten, yet nothing is left out
    row = next(r for r in part["rows"] if r["operation"] == "/route-39")
    assert row["trend"]["before"] == 1 and row["trend"]["change_pct"] == 0.0


# ---------------------------------------------------------------- backtest of a monitor

STEP = 300


@pytest.fixture(params=["4.3.15+1234567", "5.2.4", "7.0.1"])
def quiet(request, tmp_path):
    """Like ``setup`` but without traffic: each test places its own, window by window."""
    fake = FakeGraylog(request.param)
    path = tmp_path / "config.toml"
    data = {"instances": {"main": {"url": "https://graylog.test", "token_env": "TEST_GRAYLOG_TOKEN"}}}
    configfile.save(path, data)
    app = App.create(configfile.validate(data, source=str(path)), transport=fake.transport)
    return app, fake, path


def clock(fake):
    """The end of the newest five-minute window: the backtest of ``to_time=end.isoformat()`` ends here."""
    from graylog_mcp.timerange import floor_to

    return floor_to(fake.now, STEP)


def put(fake, end, k, days=0, n=1, ms=50, status=200):
    """``n`` requests in the middle of window ``k`` (1 is the newest), ``days`` days earlier."""
    ts = end - timedelta(seconds=k * STEP - STEP // 2, days=days)
    for _ in range(n):
        _add(
            fake,
            seconds_ago=(fake.now - ts).total_seconds(),
            source="acme-gateway",
            log_type="gateway",
            backend="orders-api",
            url="/api/orders/7/pay",
            method="POST",
            duration_ms=ms,
            status_code=status,
        )


def posts(fake):
    return len([r for r in fake.requests if r.method == "POST"])


def start_ms(end, k):
    """When the check that ends window ``k`` runs."""
    return int((end - timedelta(seconds=(k - 1) * STEP)).timestamp() * 1000)


def monitor_of(rules, window="10m", baseline="1d"):
    return parse_monitors([{"operation": OPERATION, "rules": rules, "for": window, "baseline": baseline}])[0]


async def test_a_backtest_finds_when_a_monitor_would_have_fired_in_eight_searches(quiet):
    app, fake, path = quiet
    activate(app, path, [SOURCES[0]])
    end = clock(fake)
    for k in range(1, 13):
        for days in (1, 2, 3):
            put(fake, end, k, days=days, n=4)
        if k > 2:
            put(fake, end, k, n=4)
    for k in (6, 5, 4, 3):  # an incident: slow, failing and a code never seen before
        put(fake, end, k, n=2, ms=3000, status=503)
    rules = ["p95 > 1s", "err > 20%", "traffic < 50%", "new error code"]
    before = posts(fake)
    result = await monitors.backtest(app, "main", replace(monitor_of(rules), source="Gateway"), end.isoformat())
    assert posts(fake) - before == result["searches"] == 8  # however many windows or rules; 4 read error codes
    # for 10m: breached at window 6, still at 5, so it fires at the check ending window 4 and holds through 3
    assert result["fired"] == [{"start": start_ms(end, 4), "duration_s": 600}] and result["fired_count"] == 1
    # the day before the first window has no data, nor do the last two windows (traffic gone: pending, not fired)
    first = int((end - timedelta(seconds=288 * STEP)).timestamp() * 1000)
    assert result["no_data"] == [
        {"start": first, "duration_s": 276 * STEP},
        {"start": int((end - timedelta(seconds=2 * STEP)).timestamp() * 1000), "duration_s": 2 * STEP},
    ]
    assert result["no_data_windows"] == 278 and result["no_data_count"] == 2
    assert result["skipped"] == [] and result["windows"] == 288 and result["window_s"] == 300


async def test_a_backtest_reads_the_baseline_not_the_window_for_new_error_codes(quiet):
    app, fake, path = quiet
    activate(app, path, [SOURCES[0]])
    end = clock(fake)
    for k in range(3, 7):
        put(fake, end, k, days=1, n=3)
        put(fake, end, k, n=3)
    put(fake, end, 6, status=503)  # new
    put(fake, end, 5, status=503)
    put(fake, end, 5, days=1, status=503)  # but seen yesterday at this time
    put(fake, end, 4, status=504)
    put(fake, end, 3, status=504)  # new twice running
    result = await monitors.backtest(app, "main", monitor_of(["new error code"], "1m"), end.isoformat())
    assert result["fired"] == [{"start": start_ms(end, 3), "duration_s": 300}]


async def test_a_backtest_leaves_out_what_the_source_cannot_answer(quiet):
    app, fake, path = quiet
    partial = {**SOURCES[0], "fields": {k: v for k, v in SOURCES[0]["fields"].items() if k != "latency"}}
    activate(app, path, [partial])
    end = clock(fake)
    for k in (3, 2):
        put(fake, end, k, n=1, ms=9000)
        put(fake, end, k, n=3, status=503)
    before = posts(fake)
    result = await monitors.backtest(app, "main", monitor_of(["p95 > 1s", "err > 50%"], "5m"), end.isoformat())
    assert posts(fake) - before == 2  # the windows and their errors; no latency search
    assert result["skipped"] == [{"rule": "p95 > 1s", "reason": "the source has no latency field"}]
    assert result["fired"] == [{"start": start_ms(end, 2), "duration_s": 300}]


async def test_a_backtest_lists_a_few_periods_and_counts_all(quiet, monkeypatch):
    app, fake, path = quiet
    activate(app, path, [SOURCES[0]])
    end = clock(fake)
    put(fake, end, 100, status=503)
    monkeypatch.setattr(monitors, "BACKTEST_LISTED", 1)
    result = await monitors.backtest(app, "main", monitor_of(["err > 1%"]), end.isoformat())
    assert result["fired"] == [] and result["no_data_count"] == 2 and len(result["no_data"]) == 1


async def test_a_backtest_says_it_is_still_firing_when_that_period_is_not_listed(quiet, monkeypatch):
    app, fake, path = quiet
    activate(app, path, [SOURCES[0]])
    end = clock(fake)
    for k in (40, 39, 38, 3, 2, 1):  # an earlier incident, and one that reaches the newest window
        put(fake, end, k, status=503)
    monkeypatch.setattr(monitors, "BACKTEST_LISTED", 1)
    result = await monitors.backtest(app, "main", monitor_of(["err > 1%"]), end.isoformat())
    assert result["fired_count"] == 2 and result["still_firing"] is True
    assert "ongoing" not in result["fired"][0]
    assert result["timezone"] == app.gl("main").cfg.timezone


def test_a_window_shorter_than_a_bucket_has_an_empty_series_not_an_error():
    start = datetime(2026, 1, 1, 0, 0, 10, tzinfo=UTC)
    tr = TimeRange(start, start + timedelta(seconds=30), "short")
    trend = explorer.Trend(tr, 60, "yesterday", {("a",): {int(start.timestamp()) * 1000: 3}}, {})
    assert trend.row([("a",)], 3) == {"spark": [], "before": 0, "change_pct": None, "significant": False}


async def test_functions_are_listed_flat_with_a_note_when_the_callers_are_only_sampled(setup, monkeypatch):
    app, fake, path = setup
    seed_checkout(fake)
    activate(app, path, with_callers("parent_function"))
    plain = explorer.Scope.aggregate

    async def aggregate(self, query, group_by, limit, metrics):
        found = await plain(self, query, group_by, limit, metrics)
        return replace(found, sampled=100) if len(group_by) == 2 else found

    monkeypatch.setattr(explorer.Scope, "aggregate", aggregate)
    result = await workloads.breakdown(app, level="function", parent=CART, service="orders-api", method="POST")
    part = result["sources"][0]
    assert "must support exact terms aggregations; the functions are listed flat" in part["note"]
    assert all(r["depth"] == 0 and r["caller"] is None for r in part["rows"])


async def test_a_slow_backtest_stops_at_its_deadline(quiet, monkeypatch):
    app, _fake, path = quiet
    activate(app, path, [SOURCES[0]])

    async def slow(*_args, **_kwargs):
        await asyncio.sleep(5)

    monkeypatch.setattr(type(app.gl("main")), "histogram", slow)
    monkeypatch.setattr(monitors, "BACKTEST_TIMEOUT", 0.05)
    with pytest.raises(ToolInputError, match="time budget"):
        await monitors.backtest(app, "main", monitor_of(["err > 1%"]))


def test_one_rule_is_decided_the_same_live_and_in_a_backtest():
    assert monitors.judge("p95", 1000, p95=1500) == (1500, True, None)
    assert monitors.judge("p95", 1000, p95=None) == (None, None, None)
    assert monitors.judge("err", 2, count=50, bad=2) == (4.0, True, None)
    assert monitors.judge("err", 2, count=0, bad=0) == (None, None, None)
    assert monitors.judge("traffic", 50, count=10, baseline_count=40) == (25.0, True, None)
    assert monitors.judge("traffic", 50, count=10, baseline_count=None)[2] == "No nonzero seasonal traffic baseline"
    assert monitors.judge("new_code", 0, new_codes=[]) == ([], False, None)
    assert monitors.judge("new_code", 0, new_codes=None) == (None, None, None)


async def test_admin_backtest_route(quiet):
    from graylog_mcp.admin.app import AdminState, build_app

    app, fake, path = quiet
    activate(app, path, [SOURCES[0]])
    put(fake, clock(fake), 3, n=2)
    state = AdminState(path.parent, path, "tok", transport=fake.transport, allowed_hosts=("testserver",))
    body = {"operation": OPERATION, "source": "Gateway", "rules": ["err > 2%"], "window": "10m", "baseline": "1d"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_app(state)),
        base_url="http://testserver",
        headers={"X-Admin-Token": "tok"},
    ) as client:
        shown = await client.post("/api/operations/backtest", json=body)
        assert shown.status_code == 200, shown.text
        data = shown.json()
        assert data["source"] == "Gateway" and data["fired"] == [] and data["windows"] == 288 and data["searches"] == 2
        assert (await client.post("/api/operations/backtest", json={**body, "rules": ["p95 < 3"]})).status_code == 400
        assert (await client.post("/api/operations/backtest", json={**body, "operation": ""})).status_code == 400
        unknown = await client.post("/api/operations/backtest", json={**body, "source": "Nope"})
        assert unknown.status_code == 400
        bad = await client.post("/api/operations/backtest", json=body, headers={"X-Admin-Token": "bad"})
        assert bad.status_code == 401


def pivots(fake, since):
    """The pivots of the searches sent after ``since`` requests, as (time range, values limit or None)."""
    out = []
    for request in fake.requests[since:]:
        if request.method != "POST":
            continue
        query = json.loads(request.content)["queries"][0]
        groups = query["search_types"][0].get("row_groups", [])
        limit = next((g["limit"] for g in groups if g["type"] == "values"), None)
        span = datetime.fromisoformat(query["timerange"]["to"]) - datetime.fromisoformat(query["timerange"]["from"])
        out.append((span, limit))
    return out


async def test_a_backtest_reads_error_codes_over_four_days_not_over_every_baseline_day(quiet):
    app, fake, path = quiet
    activate(app, path, [SOURCES[0]])
    end = clock(fake)
    put(fake, end, 3, days=7, n=2)
    put(fake, end, 3, n=2, status=503)
    since = len(fake.requests)
    monitor = replace(monitor_of(["new error code", "traffic < 50%"], baseline="7d"), source="Gateway")
    result = await monitors.backtest(app, "main", monitor, end.isoformat())
    sent = pivots(fake, since)
    assert result["searches"] == len(sent) == 2 + 4  # histories of the operation and of all logs, 4 days of codes
    with_codes = [span for span, limit in sent if limit == monitors.BACKTEST_CODE_LIMIT]
    # four histograms of one day each: at most 288 buckets of 101 codes, however far the baseline reaches back
    assert with_codes == [timedelta(days=1)] * 4
    assert max(span for span, _ in sent) == timedelta(days=22)  # the counts only: one row per bucket
    assert result["fired"] == []  # one window with a new code is pending for 10m, not fired


async def test_a_backtest_counts_the_sources_it_tries_and_refuses_too_many(quiet, monkeypatch):
    app, fake, path = quiet
    other = {**SOURCES[0], "name": "Other", "query": 'log_type:"other"'}
    activate(app, path, [SOURCES[0], other])
    end = clock(fake)
    put(fake, end, 2, status=503)
    put(fake, end, 1, status=503)
    since = len(fake.requests)
    result = await monitors.backtest(app, "main", monitor_of(["err > 1%"], "5m"), end.isoformat())
    sent = [r for r in fake.requests[since:] if r.method == "POST"]
    assert result["searches"] == len(sent) == 2 + 2  # a count per candidate source, then the windows and errors
    assert result["fired"] == [{"start": start_ms(end, 1), "duration_s": 300, "ongoing": True}]
    monkeypatch.setattr(monitors, "BACKTEST_CANDIDATES", 1)
    with pytest.raises(ToolInputError, match="choose its source"):
        await monitors.backtest(app, "main", monitor_of(["err > 1%"]), end.isoformat())


async def test_the_newest_backtest_window_is_judged_as_the_live_check_judges_it(quiet, monkeypatch):
    app, fake, path = quiet
    rules = ["p95 > 1s", "err > 20%", "traffic < 50%", "new error code"]
    activate(app, path, [SOURCES[0]], {"operation": OPERATION, "rules": rules, "for": "5m", "source": "Gateway"})
    end = clock(fake)
    for days in (1, 2, 3):
        put(fake, end, 1, days=days, n=4)
    put(fake, end, 1, n=4)
    put(fake, end, 1, n=2, ms=3000, status=503)
    seen = []
    judged = monitors.sustain
    monkeypatch.setattr(monitors, "sustain", lambda cur, prev, now: seen.append(cur) or judged(cur, prev, now))
    await monitors.backtest(app, "main", app.gl("main").cfg.monitors[0], end.isoformat())
    newest = seen[-1]["checks"]
    live = (await monitors.check_instance(app, "main", to_time=end.isoformat(), persist=False))[0]["checks"]
    assert [(c["rule"], c["value"], c["breached"]) for c in newest] == [
        (c["rule"], c["value"], c["breached"]) for c in live
    ]
    assert [c["breached"] for c in live] == [True, True, False, True]  # not a comparison of nothing with nothing


CART = "/api/carts/{id}/checkout"
CALLS = [  # (function, its caller, execution_time, calls per request)
    ("CartController->checkout", None, 900, 1),
    ("PaymentService->charge", "CartController->checkout", 800, 1),
    ("FraudClient->score", "PaymentService->charge", 600, 2),
    ("CartRepository->save", "CartController->checkout", 20, 1),
]


def seed_checkout(fake):
    """Four requests of 1000 ms, each calling the functions of CALLS."""
    for i in range(4):
        _add(
            fake,
            seconds_ago=60 + i,
            source="acme-gateway",
            log_type="gateway",
            backend="orders-api",
            url=f"/api/carts/{i + 1}/checkout",
            method="POST",
            duration_ms=1000,
            status_code=200,
        )
        for name, caller, took, times in CALLS:
            for _ in range(times):
                extra = {"caller_name": caller} if caller else {}
                _add(
                    fake,
                    seconds_ago=60 + i,
                    source="acme-api",
                    log_type="interceptor",
                    backend="orders-api",
                    request_uri=f"/api/carts/{i + 1}/checkout",
                    function_name=name,
                    execution_time=took,
                    success=True,
                    **extra,
                )


def with_callers(*roles):
    functions = {**SOURCES[1], "fields": {**SOURCES[1]["fields"], **{r: "caller_name" for r in roles}}}
    return [SOURCES[0], functions]


async def test_functions_come_as_a_call_tree_with_calls_per_request_and_only_the_deepest_hot_marked_in_three_searches(
    setup,
):
    app, fake, path = setup
    seed_checkout(fake)
    activate(app, path, with_callers("parent_function"))
    before = posts(fake)
    result = await workloads.breakdown(app, level="function", parent=CART, service="orders-api", method="POST")
    # The operation's own count and p95, the functions, who called each function and the failed calls: four searches.
    assert posts(fake) - before == 4
    part = result["sources"][0]
    assert part["parent"] == {"source": "Gateway", "count": 4, "p95_ms": 1000}
    shape = [(r["function"], r["depth"], r["caller"], r["calls_per_request"], r["hot"]) for r in part["rows"]]
    assert shape == [
        ("CartController->checkout", 0, None, 1.0, False),
        ("PaymentService->charge", 1, "CartController->checkout", 1.0, False),
        ("FraudClient->score", 2, "PaymentService->charge", 2.0, True),
        ("CartRepository->save", 1, "CartController->checkout", 1.0, False),
    ]
    assert part["rows"][2]["count"] == 8 and part["rows"][2]["latency_ms"]["p95"] == 600


async def test_functions_without_a_caller_field_stay_flat_in_three_searches(setup):
    app, fake, path = setup
    seed_checkout(fake)
    activate(app, path, with_callers())
    before = posts(fake)
    result = await workloads.breakdown(
        app, level="function", parent=CART, service="orders-api", method="POST", parent_source="Gateway"
    )
    assert posts(fake) - before == 3
    rows = result["sources"][0]["rows"]
    assert {r["function"] for r in rows} == {name for name, *_ in CALLS}
    assert all(r["depth"] == 0 and r["caller"] is None for r in rows)
    assert {r["function"]: r["calls_per_request"] for r in rows}["FraudClient->score"] == 2.0


async def test_calls_and_hot_marks_are_left_out_when_the_operation_cannot_be_found(setup):
    app, fake, path = setup
    seed_checkout(fake)
    activate(app, path, with_callers("parent_function"))
    with pytest.raises(ToolInputError, match="unknown operation source 'Nope'"):
        await workloads.breakdown(app, level="function", parent=CART, parent_source="Nope")
    # A method that is not the gateway's: no request of the operation, so nothing to divide by or compare with.
    result = await workloads.breakdown(app, level="function", parent=CART, method="GET", service="orders-api")
    part = result["sources"][0]
    assert part["parent"] is None
    assert "No request of this operation in the window" in part["note"]
    assert all(r["calls_per_request"] is None and r["hot"] is False for r in part["rows"])


async def test_a_parent_without_latency_marks_nothing_hot(setup):
    app, fake, path = setup
    seed_checkout(fake)
    gateway = {**SOURCES[0], "fields": {k: v for k, v in SOURCES[0]["fields"].items() if k != "latency"}}
    activate(app, path, [gateway, with_callers()[1]])
    result = await workloads.breakdown(app, level="function", parent=CART, service="orders-api", method="POST")
    part = result["sources"][0]
    assert part["parent"]["p95_ms"] is None
    assert all(not r["hot"] and r["calls_per_request"] for r in part["rows"])


def test_function_tree_orders_children_under_their_caller_and_cuts_cycles():
    order = ["b", "a", "c", "d", "e"]
    assert workloads.function_tree(order, {"b": "a", "c": "b", "d": "a"}) == [
        ("a", 0),
        ("b", 1),
        ("c", 2),
        ("d", 1),
        ("e", 0),
    ]
    # x and y call each other: entered at the first listed, each appears once.
    assert workloads.function_tree(["x", "y"], {"x": "y", "y": "x"}) == [("x", 0), ("y", 1)]


def test_parent_function_needs_a_function_source_and_another_field():
    base = {"name": "F", "kind": "function", "query": "*", "fields": {"operation": "fn", "parent": "uri"}}
    ok = parse_workloads([{**base, "fields": {**base["fields"], "parent_function": "caller"}}])
    assert ok[0].fields["parent_function"] == "caller"
    with pytest.raises(ConfigError, match="another field than the function field"):
        parse_workloads([{**base, "fields": {**base["fields"], "parent_function": "fn"}}])
    api = {**base, "kind": "api", "fields": {"operation": "url", "parent_function": "caller"}}
    with pytest.raises(ConfigError, match="must be a function source"):
        parse_workloads([api])
    # A source of another kind that maps a function field of its own can name callers.
    mapped = {**api, "fields": {**api["fields"], "child": "fn", "parent": "uri"}}
    assert parse_workloads([mapped])[0].fields["parent_function"] == "caller"


async def test_admin_route_passes_the_parent_source_and_the_busiest_source_answers_without_one(setup):
    from graylog_mcp.admin.app import AdminState, build_app

    app, fake, path = setup
    seed_checkout(fake)
    mirror = {**SOURCES[0], "name": "Mirror", "query": 'log_type:"gateway" AND duration_ms:>5000'}
    activate(app, path, [SOURCES[0], mirror, with_callers("parent_function")[1]])
    state = AdminState(path.parent, path, "tok", transport=fake.transport, allowed_hosts=("testserver",))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_app(state)),
        base_url="http://testserver",
        headers={"X-Admin-Token": "tok"},
    ) as client:
        query = "level=function&service=orders-api&method=POST&parent=/api/carts/%7Bid%7D/checkout"
        before = posts(fake)
        found = await client.get(f"/api/explorer/operations?{query}")
        assert found.status_code == 200, found.text
        # Without a named source both operation sources are counted, then the functions, callers and failed calls.
        assert posts(fake) - before == 5
        assert found.json()["sources"][0]["parent"]["source"] == "Gateway"
        named = await client.get(f"/api/explorer/operations?{query}&parent_source=Mirror")
        assert named.json()["sources"][0]["parent"] is None
        assert (await client.get(f"/api/explorer/operations?{query}&parent_source=Nope")).status_code == 400


def test_deepest_hot_marks_only_a_hot_function_with_no_hot_function_below_it():
    tree = [("a", 0), ("b", 1), ("c", 2), ("d", 2), ("e", 1), ("f", 0)]
    assert workloads.deepest_hot(tree, {"a", "b", "c", "f"}) == {"c", "f"}
    # A hot caller whose callees are all cool is the deepest hot function itself, and a hot descendant further down
    # a cool branch still clears its hot ancestor.
    assert workloads.deepest_hot(tree, {"a", "b", "e"}) == {"b", "e"}
    assert workloads.deepest_hot(tree, {"a", "d"}) == {"d"}
    assert workloads.deepest_hot([("x", 0), ("y", 0)], {"x", "y"}) == {"x", "y"}
    assert workloads.deepest_hot(tree, set()) == set()


def seed_functions(fake, route, *calls):
    """Function lines of one request under ``route``: (function, caller or None, execution_time)."""
    for name, caller, took in calls:
        extra = {"caller_name": caller} if caller else {}
        _add(
            fake,
            seconds_ago=60,
            source="acme-api",
            log_type="interceptor",
            backend="orders-api",
            request_uri=route.replace("{id}", "5"),
            function_name=name,
            execution_time=took,
            success=True,
            **extra,
        )


async def test_callers_outside_the_list_and_call_cycles_are_said_and_each_function_appears_once(setup):
    app, fake, path = setup
    activate(app, path, with_callers("parent_function"))
    seed_functions(
        fake,
        "/api/ship/{id}",
        ("ShipService->go", "ShipController->ship", 50),  # the controller logs no function line
        ("ShipRepo->save", "ShipService->go", 10),
        ("Ping->a", "Pong->b", 5),
        ("Pong->b", "Ping->a", 5),
    )
    result = await workloads.breakdown(app, level="function", parent="/api/ship/{id}")
    part = result["sources"][0]
    by_name = {r["function"]: r for r in part["rows"]}
    assert len(part["rows"]) == len(by_name) == 4  # each function once, cycle included
    assert (by_name["ShipService->go"]["depth"], by_name["ShipService->go"]["caller"]) == (0, None)
    assert (by_name["ShipRepo->save"]["depth"], by_name["ShipRepo->save"]["caller"]) == (1, "ShipService->go")
    assert sorted([by_name["Ping->a"]["depth"], by_name["Pong->b"]["depth"]]) == [0, 1]
    assert "1 function is called from outside this list" in part["note"]
    assert "A call cycle between functions was cut" in part["note"]


async def test_functions_are_listed_flat_with_a_note_when_the_callers_cannot_be_read(setup, monkeypatch):
    from graylog_mcp.client import GraylogError

    app, fake, path = setup
    seed_checkout(fake)
    activate(app, path, with_callers("parent_function"))
    plain = explorer.Scope.aggregate

    async def aggregate(self, query, group_by, limit, metrics):
        if len(group_by) == 2:
            raise GraylogError("search failed")
        return await plain(self, query, group_by, limit, metrics)

    monkeypatch.setattr(explorer.Scope, "aggregate", aggregate)
    result = await workloads.breakdown(app, level="function", parent=CART, service="orders-api", method="POST")
    part = result["sources"][0]
    assert "Callers could not be read" in part["note"] and "listed flat" in part["note"]
    assert len(part["rows"]) == len(CALLS) and all(r["depth"] == 0 and r["caller"] is None for r in part["rows"])
    assert part["parent"]["count"] == 4


async def test_the_parent_operation_is_explained_when_it_cannot_be_counted(setup):
    app, fake, path = setup
    seed_checkout(fake)
    no_method = {**SOURCES[0], "fields": {k: v for k, v in SOURCES[0]["fields"].items() if k != "method"}}
    activate(app, path, [no_method, with_callers()[1]])
    result = await workloads.breakdown(app, level="function", parent=CART, service="orders-api", method="POST")
    part = result["sources"][0]
    assert part["parent"] is None and "Source Gateway has no method field." in part["note"]
    # A function source is not somewhere to count the operation's requests.
    with pytest.raises(ToolInputError, match="'Functions' is not an operation source"):
        await workloads.breakdown(app, level="function", parent=CART, parent_source="Functions")


async def test_more_candidate_sources_than_the_cap_are_not_counted_and_the_note_says_to_name_one(setup):
    app, fake, path = setup
    seed_checkout(fake)
    many = [{**SOURCES[0], "name": f"Gateway{i}"} for i in range(workloads.MAX_PARENT_SOURCES + 1)]
    activate(app, path, [*many, with_callers()[1]])
    before = posts(fake)
    result = await workloads.breakdown(app, level="function", parent=CART, service="orders-api", method="POST")
    part = result["sources"][0]
    assert posts(fake) - before == 2  # the functions and their failures: no operation source was counted
    assert part["parent"] is None and "name one" in part["note"]
    assert all(r["calls_per_request"] is None for r in part["rows"])
    named = await workloads.breakdown(
        app, level="function", parent=CART, service="orders-api", method="POST", parent_source="Gateway2"
    )
    assert named["sources"][0]["parent"]["source"] == "Gateway2"


async def test_function_and_caller_names_are_redacted_when_their_fields_are_sensitive(setup):
    from graylog_mcp.redact import Redactor

    app, fake, path = setup
    seed_checkout(fake)
    activate(app, path, with_callers("parent_function"))
    app.redactor = Redactor(replace(app.config.redaction, extra_sensitive_fields=("function_name", "caller_name")))
    result = await workloads.breakdown(app, level="function", parent=CART, service="orders-api", method="POST")
    rows = result["sources"][0]["rows"]
    assert rows and all(r["function"] == "[REDACTED]" for r in rows)
    assert {r["caller"] for r in rows} == {None, "[REDACTED]"}
    assert "Controller" not in json.dumps(result) and "FraudClient" not in json.dumps(result)
    # The tree is still built on the real names.
    assert sorted(r["depth"] for r in rows) == [0, 1, 1, 2]


BUSINESS = {**SOURCES[0], "failure": {"business": 'result:"REJECTED"'}}


def seed_business(fake):
    """Six requests of one operation: one 503, two refused by the business at HTTP 200."""
    fake.messages = []
    for i, (status, result) in enumerate(((200, "OK"), (200, "REJECTED"), (200, "REJECTED"), (503, "OK"))):
        _add(
            fake,
            seconds_ago=60 + i,
            log_type="gateway",
            backend="orders-api",
            url=f"/api/orders/{i + 1}/pay",
            method="POST",
            duration_ms=100,
            status_code=status,
            result=result,
        )
    for i in range(2):
        _add(
            fake,
            seconds_ago=70 + i,
            log_type="gateway",
            backend="orders-api",
            url=f"/api/orders/{i + 1}/pay",
            method="POST",
            duration_ms=100,
            status_code=200,
            result="OK",
        )


async def test_a_business_failure_at_http_200_counts_and_the_status_rule_stays_technical(setup):
    app, fake, path = setup
    seed_business(fake)
    activate(app, path, [BUSINESS])
    row = (await workloads.breakdown(app))["sources"][0]["rows"][0]
    assert row["key"] == OPERATION and row["count"] == 6
    assert row["errors"] == 3 and row["error_pct"] == 50
    assert row["errors_by_class"] == {"technical": 1, "business": 2}
    assert row["error_pct_by_class"] == {"technical": 16.67, "business": 33.33}
    assert set(row["failure_queries"]) == {"technical", "business"}
    # The drill-down reads the lines the table counted, whatever level they were logged at.
    s = await explorer.open_scope(app, "main", "*", None, "1h", None, None)
    for name, query in row["failure_queries"].items():
        assert await s.gl.count(f"({row['query']}) AND ({query})", s.tr, s.streams) == row["errors_by_class"][name]
    assert await s.gl.count(f"({row['query']}) AND ({row['failure_query']})", s.tr, s.streams) == row["errors"]
    series = await workloads.operation_series(
        app, source="Gateway", service="orders-api", method="POST", parent="/api/orders/{id}/pay"
    )
    op = series["operation"]
    assert op["errors"] == 3 and op["errors_by_class"] == row["errors_by_class"]
    assert op["failure_query"] == row["failure_query"] and op["failure_queries"] == row["failure_queries"]


async def test_one_failure_class_is_the_error_count_without_a_split(setup):
    app, fake, path = setup
    seed_business(fake)
    without_status = {**BUSINESS, "fields": {k: v for k, v in BUSINESS["fields"].items() if k != "status"}}
    activate(app, path, [without_status])
    row = (await workloads.breakdown(app))["sources"][0]["rows"][0]
    assert row["errors"] == 2 and row["failure_query"] == 'result:"REJECTED"'
    assert "errors_by_class" not in row and "failure_queries" not in row
    # Without a failure table the status rule is the failure query, as before.
    activate(app, path, [SOURCES[0]])
    row = (await workloads.breakdown(app))["sources"][0]["rows"][0]
    assert row["errors"] == 1 and row["failure_query"] == "status_code:[500 TO 599]"


async def test_a_technical_class_replaces_the_status_rule(setup):
    app, fake, path = setup
    seed_business(fake)
    activate(app, path, [{**BUSINESS, "failure": {"technical": "status_code:[400 TO 599]", **BUSINESS["failure"]}}])
    row = (await workloads.breakdown(app))["sources"][0]["rows"][0]
    assert row["errors_by_class"] == {"technical": 1, "business": 2}
    assert row["failure_queries"]["technical"] == "status_code:[400 TO 599]"


@pytest.mark.parametrize(
    "failure, message",
    [
        ("result:REJECTED", "table of at most"),
        ({f"c{i}": "x:1" for i in range(5)}, "table of at most"),
        ({"Business": "x:1"}, "lower case words"),
        ({"business": ""}, "nonempty query"),
        ({"business": 3}, "nonempty query"),
    ],
)
def test_failure_tables_are_checked(failure, message):
    with pytest.raises(ConfigError, match=message):
        parse_workloads([{**SOURCES[0], "failure": failure}])


def test_sources_without_failures_keep_their_written_shape_and_hash():
    from graylog_mcp.config import workload_dict

    plain = parse_workloads([SOURCES[0]])[0]
    assert "failure" not in workload_dict(plain)
    assert workload_dict(parse_workloads([BUSINESS])[0])["failure"] == BUSINESS["failure"]


async def test_validation_counts_each_failure_class_and_a_quiet_one_is_no_refusal(setup):
    app, fake, path = setup
    seed_business(fake)
    quiet = {**BUSINESS, "failure": {**BUSINESS["failure"], "fraud": 'result:"FRAUD"'}}
    result = await configuration.configure(
        app, action="propose_operations", sources=[quiet], evidence=[{"coverage": "observed", "samples": []}]
    )
    checked = result["evidence"]["validation"][0]
    assert checked["failure_counts"] == {"business": 2, "fraud": 0}
    # One line per class that matched something, for the proposal card.
    assert checked["failure_samples"] == {"business": "m"}
    assert checked["source"]["failure"] == quiet["failure"]
    approved = await configuration.configure(app, action="approve", id=result["id"])
    assert approved["status"] == "approved"
    assert tomllib.loads(path.read_text())["instances"]["main"]["workloads"][0]["failure"] == quiet["failure"]


async def test_an_err_monitor_needs_only_a_failure_query(setup):
    app, fake, path = setup
    seed_business(fake)
    without_status = {**BUSINESS, "fields": {k: v for k, v in BUSINESS["fields"].items() if k != "status"}}
    activate(app, path, [without_status])
    result = await configuration.configure(app, action="propose_monitor", operation=OPERATION, rules=["err > 2%"])
    assert result["status"] == "pending"
    with pytest.raises(ToolInputError, match="needs a status field"):
        await configuration.configure(app, action="propose_monitor", operation=OPERATION, rules=["new error code"])


async def test_functions_count_the_failures_of_their_source_and_replay_them(setup):
    app, fake, path = setup
    for i, (took, ok, result) in enumerate(((10, True, "OK"), (10, True, "REJECTED"), (10, False, "OK"))):
        _add(
            fake,
            seconds_ago=60 + i,
            log_type="interceptor",
            backend="orders-api",
            request_uri="/api/refunds/1",
            function_name="Refunds->create",
            execution_time=took,
            success=ok,
            result=result,
        )
    functions = {**SOURCES[1], "failure": {"business": 'result:"REJECTED"'}}
    activate(app, path, [SOURCES[0], functions])
    row = (await workloads.breakdown(app, level="function", parent="/api/refunds/{id}"))["sources"][0]["rows"][0]
    assert row["count"] == 3 and row["errors"] == 2 and row["error_pct"] == 66.67
    assert row["errors_by_class"] == {"technical": 1, "business": 1}
    s = await explorer.open_scope(app, "main", "*", None, "1h", None, None)
    assert await s.gl.count(row["query"], s.tr, s.streams) == 3
    assert await s.gl.count(f"({row['query']}) AND ({row['failure_query']})", s.tr, s.streams) == 2
    for kind, query in row["failure_queries"].items():
        assert await s.gl.count(f"({row['query']}) AND ({query})", s.tr, s.streams) == row["errors_by_class"][kind]


async def test_error_codes_say_which_failure_class_each_belongs_to(setup):
    app, fake, path = setup
    seed_business(fake)
    for message in fake.messages:
        status, result = message["status_code"], message["result"]
        if status == 503:
            message["error_code"] = "SRV_TIMEOUT"
        elif result == "REJECTED":
            message["error_code"] = "ORDER_CLOSED"
        else:
            message["error_code"] = "NOT_FOUND"
    activate(app, path, [{**BUSINESS, "fields": {**BUSINESS["fields"], "code": "error_code"}}])
    series = await workloads.operation_series(
        app, source="Gateway", service="orders-api", method="POST", parent="/api/orders/{id}/pay"
    )
    codes = {c["code"]: (c["count"], c["classes"]) for c in series["operation"]["error_codes"]}
    assert codes == {
        "SRV_TIMEOUT": (1, {"technical": 1}),
        "ORDER_CLOSED": (2, {"business": 2}),
        "NOT_FOUND": (3, {}),
    }


@pytest.mark.parametrize(
    "now, before, significant",
    [(30, 20, False), (60, 20, True), (20, 60, True), (8, 0, True), (7, 0, False), (0, 0, False)],
)
def test_a_change_is_significant_by_the_test_scan_uses_for_two_rates(now, before, significant):
    tr = resolve_range("1h", None, None, UTC)
    moved = explorer.Trend(tr, 60, "yesterday", {("a",): {}}, {})
    assert moved.row([("a",)], now, before)["significant"] is significant
