"""The admin page's log explorer API: dashboard, messages, traces, one trace."""

from __future__ import annotations

import httpx
import pytest

from graylog_mcp import tools, usage
from graylog_mcp.client import GraylogError
from graylog_mcp.usage_store import store
from tests.conftest import make_config
from tests.fake_graylog import FakeGraylog
from tests.test_regressions import _add

CARD = "4111 1111 1111 1111"
VERSIONS = ["4.3.15+1234567", "6.1.2", "7.0.1"]
Q = {"q": "source:acme-api", "range": "1h"}


def _seed(fake: FakeGraylog) -> None:
    def add(ago: int, **fields) -> None:
        _add(fake, seconds_ago=ago, source="acme-api", **fields)

    pay = [(200, 100), (200, 200), (200, 300), (200, 400), (404, 1500), (503, 4000)]
    for i, (status, took) in enumerate(pay):
        add(600 - i, service="payment", route="/pay", http_status=status, took_ms=took,
            trace_id="t1" if i < 3 else "t2", level=3 if status == 503 else 6)  # fmt: skip
    for i in range(3):
        add(60 - i, service="orders", route="/orders", http_status=200, took_ms=50, trace_id="t3")
    add(599, service="payment", trace_id="t1", message=f"charging card {CARD} password=fake-secret")


@pytest.fixture(params=VERSIONS)
def explorer(request, tmp_path):
    from graylog_mcp.admin.app import AdminState, build_app

    fake = FakeGraylog(request.param)
    _seed(fake)
    cfg = tmp_path / ".graylog-mcp.toml"
    cfg.write_text('[instances.main]\nurl = "https://graylog.test"\ntoken_env = "TEST_GRAYLOG_TOKEN"\n', "utf-8")
    state = AdminState(tmp_path, cfg, "tok", transport=fake.transport, allowed_hosts=("testserver",))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app(state)), base_url="http://testserver",
                               headers={"X-Admin-Token": "tok"})  # fmt: skip
    return client, fake


@pytest.mark.parametrize("version", VERSIONS)
async def test_a_latency_field_logged_as_text_gives_way_to_a_numeric_one(tmp_path, version):
    from graylog_mcp.admin.app import AdminState, build_app

    fake = FakeGraylog(version)
    for i, took in enumerate((100, 200, 300)):
        _add(fake, seconds_ago=60 - i, source="acme-api", route="/pay", duration_ms=f"{took} ms", elapsed_ms=took)
    cfg = tmp_path / ".graylog-mcp.toml"
    cfg.write_text('[instances.main]\nurl = "https://graylog.test"\ntoken_env = "TEST_GRAYLOG_TOKEN"\n', "utf-8")
    state = AdminState(tmp_path, cfg, "tok", transport=fake.transport, allowed_hosts=("testserver",))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app(state)), base_url="http://testserver",
                                 headers={"X-Admin-Token": "tok"}) as client:  # fmt: skip
        response = await client.get("/api/explorer/dashboard", params={"range": "1h"})
    assert response.status_code == 200, response.text
    d = response.json()
    assert d["fields"]["latency"] == "elapsed_ms"
    assert d["endpoints"]["rows"][0]["latency_ms"]["p50"] == 200


async def test_a_latency_field_one_index_holds_as_text_leaves_the_dashboard_working_without_percentiles(explorer):
    client, fake = explorer
    # older than the rest: the field list reports the newest index, which holds it as a number
    _add(fake, seconds_ago=1200, source="acme-api", service="payment", route="/pay", took_ms="slow")
    async with client:
        response = await client.get("/api/explorer/dashboard", params=Q)
    assert response.status_code == 200, response.text
    d = response.json()
    pay = {r["endpoint"]: r for r in d["endpoints"]["rows"]}["/pay"]
    assert pay["count"] == 7 and pay["latency_ms"] == {"p50": None, "p95": None, "p99": None} and pay["slow"] == {}
    assert "'took_ms' is stored as text" in d["endpoints"]["note"]


def _clean(response: httpx.Response) -> None:
    assert CARD not in response.text and "fake-secret" not in response.text


async def test_the_dashboard_counts_every_api_from_aggregations(explorer):
    client, _ = explorer
    async with client:
        response = await client.get("/api/explorer/dashboard", params=Q)
    assert response.status_code == 200, response.text
    _clean(response)
    d = response.json()
    assert d["total"] == 10 and d["fields"]["endpoint"] == "route" and d["fields"]["status"] == "http_status"
    assert {a["app"]: (a["count"], a["business_errors"], a["technical_errors"]) for a in d["apps"]} == {
        "payment": (7, 1, 1), "orders": (3, 0, 0)
    }  # fmt: skip
    assert d["status"] == {"2xx": 7, "4xx": 1, "5xx": 1, "none": 1}
    assert sum(b["count"] for b in d["histogram"]["buckets"]) == 10
    assert sum(b["errors"] for b in d["histogram"]["buckets"]) == 1
    rows = {r["endpoint"]: r for r in d["endpoints"]["rows"]}
    pay = rows["/pay"]
    assert (pay["count"], pay["business_errors"], pay["technical_errors"], pay["error_pct"]) == (6, 1, 1, 33.3)
    assert pay["latency_ms"]["p50"] == 300 and pay["latency_ms"]["p95"] == 4000
    assert pay["slow"] == {"1000": 2, "3000": 1, "10000": 0}
    assert rows["/orders"]["error_pct"] == 0 and d["endpoints"]["more"] is False
    assert d["error_queries"]["business"] == "http_status:[400 TO 499]"


async def test_a_page_of_messages_says_how_many_match(explorer):
    client, _ = explorer
    async with client:
        page = await client.get("/api/explorer/messages", params={**Q, "limit": 2, "offset": 2})
        capped = await client.get("/api/explorer/messages", params={**Q, "limit": 10000})
        too_far = await client.get("/api/explorer/messages", params={**Q, "offset": 9950})
    body = page.json()
    assert (body["total"], body["offset"], len(body["messages"])) == (10, 2, 2)
    assert capped.json()["limit"] == 500 and len(capped.json()["messages"]) == 10
    _clean(capped)
    assert too_far.status_code == 400 and "10000" in too_far.json()["error"]


async def test_an_empty_search_matches_everything(explorer):
    client, _ = explorer
    everything = {"range": "1h"}
    async with client:
        responses = [await client.get(f"/api/explorer/{view}", params=everything)
                     for view in ("dashboard", "messages", "traces")]  # fmt: skip
    assert [r.status_code for r in responses] == [200, 200, 200], [r.text for r in responses]
    assert responses[0].json()["total"] == responses[1].json()["total"] > 10  # more than source:acme-api holds


async def test_traces_newest_first_and_one_trace_in_order(explorer):
    client, _ = explorer
    async with client:
        listing = (await client.get("/api/explorer/traces", params=Q)).json()
        one = await client.get("/api/explorer/trace/t1", params={"range": "1h"})
    assert [t["trace"] for t in listing["traces"]] == ["t3", "t2", "t1"]
    t1 = next(t for t in listing["traces"] if t["trace"] == "t1")
    assert t1["count"] == 4 and t1["duration_ms"] == 2000 and t1["services"] == ["payment"]
    assert t1["first_endpoint"] == "/pay" and t1["worst_level"] == 6
    assert next(t for t in listing["traces"] if t["trace"] == "t2")["worst_level"] == 3
    _clean(one)
    detail = one.json()
    assert detail["total"] == 4 and detail["duration_ms"] == 2000
    assert [m["offset_ms"] for m in detail["messages"]] == [0, 1000, 1000, 2000]


async def test_bad_requests_are_refused_and_reads_are_recorded_apart(explorer):
    client, _ = explorer
    async with client:
        unknown = await client.get("/api/explorer/dashboard", params={**Q, "instance": "nope"})
        bad_query = await client.get("/api/explorer/messages", params={"q": "level:(3", "range": "1h"})
        bad_number = await client.get("/api/explorer/messages", params={"limit": "many"})
        await client.get("/api/explorer/traces", params=Q)
        refreshed = await client.get("/api/explorer/dashboard", params={**Q, "refresh": "1"})
    assert refreshed.status_code == 200 and refreshed.json()["total"] == 10
    assert not [c for c in store().read(0, 2e9) if c.get("tool") == "explorer_dashboard" and c.get("ok")]
    assert unknown.status_code == 400 and "nope" in unknown.json()["error"]
    assert bad_query.status_code == 400
    assert bad_number.status_code == 400 and "limit" in bad_number.json()["error"]
    (call,) = [c for c in store().read(0, 2e9) if c.get("tool") == "explorer_traces"]
    assert call["source"] == "explorer" and call["conversation"] == "explorer"
    assert call["args"]["query"] == "source:acme-api"
    assert "explorer_traces" not in {t["tool"] for t in usage.summarize(24)["tools"]}  # not one of the model's


def test_error_queries_follow_the_status_field_and_the_config():
    cfg = make_config().instance(None)
    assert tools.error_queries(cfg, None) == (None, cfg.error_query)
    assert tools.error_queries(cfg, "http_status") == (
        "http_status:[400 TO 499]",
        f"http_status:[500 TO 599] OR ({cfg.error_query})",
    )
    own = make_config(investigation={"business_error_query": "message:declined", "technical_error_query": "level:<=2"})
    assert tools.error_queries(own.instance(None), "http_status") == ("message:declined", "level:<=2")


async def test_the_service_breakdown_adds_a_series_and_the_change_against_yesterday_only_when_asked(explorer):
    client, fake = explorer
    for i in range(2):
        _add(fake, seconds_ago=86400 + 100 + i, source="acme-api", service="orders", route="/orders")
    async with client:
        before = len([r for r in fake.requests if r.method == "POST"])
        plain = (await client.get("/api/breakdown", params={"instance": "main"})).json()
        middle = len([r for r in fake.requests if r.method == "POST"])
        asked = (await client.get("/api/breakdown", params={"instance": "main", "trend": "1"})).json()
        after = len([r for r in fake.requests if r.method == "POST"])
    assert "trend" not in plain and all("trend" not in s for s in plain["services"])
    assert asked["trend"] == {"interval_s": 1800, "against": "yesterday"}
    rows = {s["value"]: s for s in asked["services"]}
    orders = rows["orders"]["trend"]
    assert len(orders["spark"]) in (47, 48) and 0 < sum(orders["spark"]) <= rows["orders"]["count"]
    assert orders["before"] == 2 and orders["change_pct"] == (rows["orders"]["count"] - 2) * 50.0
    assert rows["payment"]["trend"]["before"] == 0 and rows["payment"]["trend"]["change_pct"] is None
    # one date histogram and one baseline count for all services, on top of the breakdown's own searches
    assert after - middle == middle - before + 2


async def test_a_week_of_services_is_compared_with_the_week_before(explorer):
    client, fake = explorer
    _add(fake, seconds_ago=86400 * 7 + 100, source="acme-api", service="orders", route="/orders")
    async with client:
        body = (await client.get("/api/breakdown", params={"instance": "main", "range": "7d", "trend": "1"})).json()
    assert body["trend"]["against"] == "previous period"
    assert {s["value"]: s["trend"]["before"] for s in body["services"]}["orders"] == 1


@pytest.mark.parametrize("failure", [GraylogError("Graylog refused the request"), TimeoutError()])
async def test_the_card_survives_a_failed_trend(explorer, monkeypatch, failure):
    from graylog_mcp import explorer as module

    client, _ = explorer

    async def fails(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(module, "service_trends", fails)
    async with client:
        body = (await client.get("/api/breakdown", params={"instance": "main", "trend": "1"})).json()
    assert body["services"] and "trend" not in body and all("trend" not in s for s in body["services"])


def test_a_value_the_histogram_never_saw_has_no_trend_but_a_quiet_one_has_zeros():
    from datetime import UTC, datetime, timedelta

    from graylog_mcp.explorer import Trend
    from graylog_mcp.timerange import TimeRange

    end = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    at = {int((end - timedelta(minutes=5)).timestamp() * 1000): 4}
    trend = Trend(TimeRange(end - timedelta(hours=1), end, "last 1h"), 600, "yesterday", {("a",): at}, {("a",): 2})
    row = trend.row([("a",)], 4)
    assert row and row["spark"] == [0, 0, 0, 0, 0, 4] and row["before"] == 2 and row["change_pct"] == 100.0
    assert trend.row([("[REDACTED]",)], 4) is None  # counted, but not matched by the search for it
    quiet = trend.row([("b",)], 0)
    assert quiet and quiet["spark"] == [0] * 6 and quiet["change_pct"] is None


def test_only_whole_buckets_are_plotted_so_the_edges_do_not_draw_a_false_drop():
    from datetime import UTC, datetime, timedelta

    from graylog_mcp.explorer import Trend
    from graylog_mcp.timerange import TimeRange

    end = datetime(2026, 11, 27, 12, 4, 30, tzinfo=UTC)  # 12:04:30, buckets of ten minutes
    start = end - timedelta(hours=1)  # 11:04:30
    ms = lambda h, m: int(datetime(2026, 11, 27, h, m, tzinfo=UTC).timestamp() * 1000)  # noqa: E731
    seen = {ms(11, 0): 1, ms(11, 10): 7, ms(11, 50): 7, ms(12, 0): 2}  # the first and the last bucket are partial
    trend = Trend(TimeRange(start, end, "last 1h"), 600, "yesterday", {("a",): seen}, {})
    row = trend.row([("a",)], 17)
    assert row and row["spark"] == [7, 0, 0, 0, 7]  # 11:10 to 12:00, whole buckets only
