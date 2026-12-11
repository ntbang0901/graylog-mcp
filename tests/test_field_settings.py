"""Field settings proposed by the agent: checked per role on the logs, pending until approved, undone by key."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from graylog_mcp import configuration
from graylog_mcp.config import DEFAULT_SERVICE_FIELDS
from graylog_mcp.setup import configfile, doctor
from graylog_mcp.tools import App, ToolInputError
from tests.fake_graylog import FakeGraylog
from tests.test_regressions import _add

INSTANCE = {"url": "https://graylog.test", "token_env": "TEST_GRAYLOG_TOKEN"}
GOOD = {
    "service_fields": ["svc"],
    "trace_fields": ["x_req_id"],
    "latency_fields": ["elapsed"],
    "status_fields": ["http_code"],
    "error_query": "level:<=3",
    "group_fields.exception": "exc",
}


def seed(fake: FakeGraylog) -> None:
    fake.messages = []
    for i in range(120):
        failed = i % 10 == 0
        fields = {
            "svc": ("orders", "payments")[i % 2],
            "x_req_id": f"r{i // 2}",  # one request, logged by both services
            "req_uuid": f"u{i}",  # one per line: links nothing
            "elapsed": 100 + i,
            "took_s": 0.1 + i / 1000,
            "http_code": 500 if failed else 200,
            "state": "active",
            "tenant": "acme",
            "level": 3 if failed else 6,
        }
        if failed:
            fields["exc"] = "com.acme.OrderException"
        if i == 0:
            fields["rare"] = "1.0.0"
        _add(fake, seconds_ago=60 + i, **fields)


def make(tmp_path, version: str, data: dict) -> tuple[App, FakeGraylog, object]:
    fake = FakeGraylog(version)
    seed(fake)
    path = tmp_path / "config.toml"
    configfile.save(path, data)
    app = App.create(configfile.validate(data, source=str(path)), transport=fake.transport)
    return app, fake, path


@pytest.fixture(params=["4.3.15+1234567", "5.2.4", "7.0.1"])
def setup(request, tmp_path):
    return make(tmp_path, request.param, {"instances": {"main": dict(INSTANCE)}})


@pytest.fixture
def grouped(tmp_path):
    data = {
        "groups": {
            "pay": {
                "environments": {
                    "prod": dict(INSTANCE),
                    "dev": {"url": "https://dev.graylog.test", "token_env": "TEST_GRAYLOG_TOKEN"},
                }
            }
        }
    }
    return make(tmp_path, "5.2.4", data)


async def fields(app, instance=None, **kwargs):
    return await configuration.configure(
        app, action="propose_fields", instance=instance, evidence=[{"seen": "in the logs"}], **kwargs
    )


def checked(proposal, instance="main"):
    validation = proposal["evidence"]["validation"]
    return {r["setting"]: r for v in validation if v["instance"] == instance for r in v["settings"]}


async def test_a_field_proposal_is_checked_pending_and_takes_effect_on_approval(setup):
    app, _, path = setup
    original = path.read_text()
    p = await fields(app, settings=GOOD)
    assert p["status"] == "pending" and p["kind"] == "fields" and path.read_text() == original
    assert app.gl(None).cfg.service_fields == tuple(DEFAULT_SERVICE_FIELDS)
    stored = configuration.status(app)["proposals"][0]
    assert {s: r["status"] for s, r in checked(stored).items()} == dict.fromkeys(GOOD, "ready")
    assert checked(stored)["trace_fields"]["ids_across_services"] > 0
    # on 10% of all lines, but on every error line, where an exception field belongs
    assert checked(stored)["group_fields.exception"]["fields"] == [
        {"field": "exc", "coverage_pct": 100.0, "of": "error lines"}
    ]
    app.focus_cache["main"] = None  # resolved with the old service field
    await configuration.configure(app, action="approve", id=p["id"])
    cfg = app.gl(None).cfg
    assert cfg.service_fields == ("svc",) and cfg.group_fields["exception"] == "exc" and "main" not in app.focus_cache
    written = configfile.load_raw(path)["instances"]["main"]
    assert written["service_fields"] == ["svc"] and written["group_fields"] == {"exception": "exc"}
    shown = (await configuration.configure(app, action="status"))["fields"]
    assert shown["service_fields"] == {"value": ["svc"], "from": "instance"}
    assert shown["change_query"]["from"] == "default"


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"service_fields": ["nope"]}, "'nope' is not in the field list"),
        ({"latency_fields": ["svc"]}, "is string, not numeric"),
        ({"status_fields": ["state"]}, "not HTTP status codes"),
        ({"error_query": "level:(<=3"}, "invalid query"),
        ({"timezone": "UTC"}, "only field settings"),
        ({}, "only the keys to change"),
    ],
)
async def test_a_value_that_cannot_work_refuses_the_proposal(setup, settings, message):
    app, _, _ = setup
    with pytest.raises(ToolInputError, match=message):
        await fields(app, settings=settings)
    assert configuration.status(app)["proposals"] == []


async def test_a_latency_field_an_older_index_holds_as_text_refuses_the_proposal(setup):
    app, fake, _ = setup
    _add(fake, seconds_ago=3000, elapsed="slow")  # older than the seed: the field list still says it is a number
    with pytest.raises(ToolInputError, match="'elapsed' is stored as text in some indices"):
        await fields(app, settings={"latency_fields": ["elapsed"]})


async def test_doubtful_values_are_proposed_with_warnings(setup):
    app, _, _ = setup
    settings = {
        "service_fields": ["tenant"],
        "trace_fields": ["req_uuid"],
        "latency_fields": ["took_s"],
        "latency_unit": "ms",
        "version_fields": ["rare"],
        "error_query": "level:<=7",
        "business_error_query": "svc:nothing",
        "group_fields.logger": "svc",
    }
    p = await fields(app, settings=settings)
    found = checked(p)
    assert all(r["status"] == "warning" for r in found.values()), found
    said = json.dumps({k: r["warnings"] for k, r in found.items()})
    for words in (
        "single value",
        "appears in two",
        "looks like seconds",
        "0.8% of the messages",
        "more than half",
        "matches nothing",
        "do not look like class names",
    ):
        assert words in said
    assert (await configuration.configure(app, action="approve", id=p["id"]))["status"] == "approved"


async def test_settings_touching_other_keys_stay_approvable_and_undo_only_restores_its_own(setup):
    app, _, path = setup
    service = await fields(app, settings={"service_fields": ["svc"]})
    trace = await fields(app, settings={"trace_fields": ["x_req_id"]})
    again = await fields(app, settings={"service_fields": ["svc", "source"]})
    await configuration.configure(app, action="approve", id=service["id"])
    await configuration.configure(app, action="approve", id=trace["id"])
    with pytest.raises(ToolInputError, match="have changed"):
        await configuration.configure(app, action="approve", id=again["id"])
    undoable = {p["id"]: p["undoable"] for p in configuration.status(app)["proposals"]}
    assert undoable[service["id"]] and undoable[trace["id"]]
    await configuration.configure(app, action="undo", id=service["id"])
    written = configfile.load_raw(path)["instances"]["main"]
    assert "service_fields" not in written and written["trace_fields"] == ["x_req_id"]
    assert app.gl(None).cfg.service_fields == tuple(DEFAULT_SERVICE_FIELDS)
    assert app.gl(None).cfg.trace_fields == ("x_req_id",)


async def test_an_empty_value_removes_the_setting_so_it_is_inherited(setup):
    app, _, path = setup
    data = configfile.load_raw(path)
    data["investigation"] = {"service_fields": ["svc"]}
    data["instances"]["main"]["service_fields"] = ["tenant"]
    configfile.save(path, data)
    configuration.refresh(app)
    p = await fields(app, settings={"service_fields": []})
    assert "removed at instance:main" in configuration.preview(app, "main", p["id"])["toml"]
    await configuration.configure(app, action="approve", id=p["id"])
    assert app.gl(None).cfg.service_fields == ("svc",)
    shown = (await configuration.configure(app, action="status"))["fields"]["service_fields"]
    assert shown == {"value": ["svc"], "from": "global"}


async def test_a_group_proposal_is_checked_on_every_environment_and_shown_for_each(grouped):
    app, _, path = grouped
    p = await fields(app, instance="pay/prod", settings={"service_fields": ["svc"]}, scope="group")
    assert p["scope"] == "group:pay"
    assert {v["instance"] for v in p["evidence"]["validation"]} == {"pay/prod", "pay/dev"}
    shown = configuration.status(app, "pay/dev")["proposals"]
    assert [x["id"] for x in shown] == [p["id"]] and shown[0]["scope"] == "group:pay"
    assert "[groups.pay]" in configuration.preview(app, "pay/dev", p["id"])["toml"]
    await configuration.configure(app, action="approve", instance="pay/dev", id=p["id"])
    assert configfile.load_raw(path)["groups"]["pay"]["service_fields"] == ["svc"]
    assert app.gl("pay/prod").cfg.service_fields == app.gl("pay/dev").cfg.service_fields == ("svc",)
    status = await configuration.configure(app, action="status", instance="pay/prod")
    assert status["fields"]["service_fields"]["from"] == "group"


async def test_group_scope_needs_a_group(setup):
    app, _, _ = setup
    with pytest.raises(ToolInputError, match="not in a group"):
        await fields(app, settings={"service_fields": ["svc"]}, scope="group")


async def test_where_each_setting_comes_from(grouped):
    app, _, path = grouped
    data = configfile.load_raw(path)
    data["investigation"] = {"error_query": "level:<=3"}
    data["environments"] = {"prod": {"trace_fields": ["x_req_id"]}}
    data["groups"]["pay"]["service_fields"] = ["svc"]
    data["groups"]["pay"]["environments"]["prod"]["latency_unit"] = "ms"
    configfile.save(path, data)
    shown = (await configuration.configure(app, action="status", instance="pay/prod"))["fields"]
    assert {k: shown[k]["from"] for k in ("error_query", "trace_fields", "service_fields", "latency_unit")} == {
        "error_query": "global",
        "trace_fields": "environment",
        "service_fields": "group",
        "latency_unit": "instance",
    }
    assert shown["change_query"]["from"] == "default"


async def test_a_masked_query_sent_back_unchanged_keeps_its_real_value(setup):
    app, _, path = setup
    real = 'message:"ops@example.com" OR level:<=3'
    data = configfile.load_raw(path)
    data["instances"]["main"]["error_query"] = real
    configfile.save(path, data)
    configuration.refresh(app)
    shown = (await configuration.configure(app, action="status"))["fields"]["error_query"]["value"]
    assert shown != real and "ops@example.com" not in shown
    p = await fields(app, settings={"error_query": shown, "service_fields": ["svc"]})
    with configuration.database() as con:
        stored = json.loads(con.execute("SELECT payload FROM proposals WHERE id=?", (p["id"],)).fetchone()[0])
    assert stored["error_query"] == real
    with pytest.raises(ToolInputError, match="masked value"):
        await fields(app, settings={"error_query": shown + " OR level:2"})


async def test_undo_keeps_what_was_approved_or_edited_between_proposing_and_approving(setup):
    app, _, path = setup
    services = await fields(app, settings={"service_fields": ["svc"]})
    traces = await fields(app, settings={"trace_fields": ["x_req_id"]})
    await configuration.configure(app, action="approve", id=traces["id"])
    path.write_text(path.read_text().replace("[instances.main]", "[instances.main]\ntimeout = 42"))
    await configuration.configure(app, action="approve", id=services["id"])
    await configuration.configure(app, action="undo", id=services["id"])
    written = configfile.load_raw(path)["instances"]["main"]
    assert written["trace_fields"] == ["x_req_id"] and written["timeout"] == 42 and "service_fields" not in written


async def test_approving_field_settings_keeps_monitor_states(setup):
    app, _, _ = setup
    key = configuration.target(app, "main")
    with configuration.database() as con, con:
        con.execute("INSERT INTO monitor_states VALUES (?,?,?)", (key, "op", json.dumps({"operation": "op"})))
    p = await fields(app, settings={"service_fields": ["svc"]})
    await configuration.configure(app, action="approve", id=p["id"])
    with configuration.database() as con:
        assert con.execute("SELECT COUNT(*) FROM monitor_states WHERE target=?", (key,)).fetchone()[0] == 1


async def test_a_tool_call_takes_up_settings_approved_in_another_process(setup):
    app, fake, _ = setup
    other = App.create(app.config, transport=fake.transport)
    other.config = replace(other.config, instances=dict(other.config.instances))
    p = await fields(other, settings={"service_fields": ["svc"]})
    await configuration.configure(other, action="approve", id=p["id"])
    assert app.gl(None).cfg.service_fields == tuple(DEFAULT_SERVICE_FIELDS)
    app.focus_cache["main"] = None
    configuration.sync(app)
    assert app.gl(None).cfg.service_fields == ("svc",) and "main" not in app.focus_cache


async def test_detect_fields_checks_its_suggestions_and_writes_nothing(setup):
    app, _, path = setup
    original = path.read_text()
    found = await configuration.configure(app, action="detect_fields")
    # names off its candidate lists (svc, x_req_id) are what the agent finds by looking at the values
    assert found["suggested"] == {"latency_fields": ["elapsed"], "error_query": "level:<=3"}
    assert {r["setting"]: r["status"] for r in found["validation"]} == {
        "latency_fields": "ready",
        "error_query": "ready",
    }
    assert found["current"]["service_fields"]["from"] == "default" and "propose_fields" in found["next"]
    assert path.read_text() == original and configuration.status(app)["proposals"] == []


async def test_check_reports_approved_field_settings_that_stopped_working(setup):
    app, _, path = setup
    data = configfile.load_raw(path)
    data["instances"]["main"].update(
        {"service_fields": ["gone"], "trace_fields": ["x_req_id", "gone"], "error_query": "svc:nothing"}
    )
    configfile.save(path, data)
    result = await configuration.configure(app, action="check")
    states = {f["setting"]: f["state"] for f in result["fields"]}
    # a candidate list with one field still there works; one with none does not
    assert states == {"service_fields": "broken", "trace_fields": "warning", "error_query": "warning"}
    assert not result["ok"]
    configuration.refresh(app)
    checks = {c.name: c for c in await doctor.check_instance(app, app.gl(None)) if c.name.startswith("field setting")}
    assert checks["field setting service_fields"].status == "fail"
    assert "set at instance" in checks["field setting error_query"].detail
    assert checks["field setting error_query"].status == "warn"
