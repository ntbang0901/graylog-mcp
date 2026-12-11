"""Aggregations the log explorer needs: percentiles, groups ordered by a metric, two-field groups."""

from __future__ import annotations

from datetime import timedelta

import pytest

from graylog_mcp.backends.base import COUNT, Metric, is_number_type, normalize_value
from graylog_mcp.backends.views import build_pivot
from graylog_mcp.timerange import TimeRange
from tests.conftest import VERSIONS
from tests.test_regressions import _add

P50, P95 = Metric("percentile", "took_ms", 50), Metric("percentile", "took_ms", 95)
NEWEST = Metric("max", "timestamp", sort="desc")


def _window(fake) -> TimeRange:
    return TimeRange(fake.now - timedelta(hours=1), fake.now + timedelta(seconds=1), "1h")


def _seed(fake) -> None:
    for i in range(10):  # took_ms 100 .. 1000
        _add(fake, seconds_ago=600 + i, source="acme-api", endpoint="/pay", took_ms=100 * (i + 1),
             status=500 if i >= 8 else 200, trace_id="t-old")  # fmt: skip
    for i in range(3):
        _add(fake, seconds_ago=60 + i, source="acme-api", endpoint="/orders", status=200, trace_id="t-new")
    _add(fake, seconds_ago=300, source="acme-api", endpoint="/orders", status=404, trace_id="t-mid")


@pytest.mark.parametrize("version", VERSIONS)
async def test_percentiles_of_one_field_each_keep_their_own_value(make_app, version):
    app, fake = make_app(version)
    _seed(fake)
    result = await app.gl(None).aggregate("source:acme-api", _window(fake), (), ["endpoint"], 10, [COUNT, P50, P95])
    rows = {r.keys[0]: r.values for r in result.rows}
    assert rows["/pay"] == {"count()": 10, "percentile(took_ms,50)": 500, "percentile(took_ms,95)": 1000}
    # Graylog answers "NaN" for a percentile over no values
    assert rows["/orders"]["percentile(took_ms,50)"] is None


@pytest.mark.parametrize("version", VERSIONS)
async def test_groups_can_be_ordered_by_their_newest_message(make_app, version):
    app, fake = make_app(version)
    _seed(fake)
    result = await app.gl(None).aggregate("source:acme-api", _window(fake), (), ["trace_id"], 2, [COUNT, NEWEST])
    assert [r.keys[0] for r in result.rows] == ["t-new", "t-mid"]  # by count it would be t-old first


@pytest.mark.parametrize("version", VERSIONS)
async def test_two_field_groups_count_each_pair(make_app, version):
    app, fake = make_app(version)
    _seed(fake)
    result = await app.gl(None).aggregate("source:acme-api", _window(fake), (), ["endpoint", "status"], 10, [COUNT])
    pairs = {tuple(str(k) for k in r.keys): r.values["count()"] for r in result.rows}
    assert pairs == {("/pay", "200"): 8, ("/pay", "500"): 2, ("/orders", "200"): 3, ("/orders", "404"): 1}


async def test_the_views_pivot_gives_the_same_answer_when_the_scripting_api_is_refused(make_app):
    app, fake = make_app("7.0.1")
    _seed(fake)
    fake.forbidden.add("search/aggregate")
    gl = app.gl(None)
    result = await gl.aggregate("source:acme-api", _window(fake), (), ["endpoint"], 10, [COUNT, P50, P95, NEWEST])
    assert result.api == "views"
    assert [r.keys[0] for r in result.rows] == ["/orders", "/pay"]  # newest first
    assert result.rows[1].values["percentile(took_ms,95)"] == 1000


async def test_a_sampled_group_keeps_the_order_asked_for(make_app):
    app, fake = make_app("6.1.2")
    _add(fake, seconds_ago=500, source="acme-api", message="older line")
    _add(fake, seconds_ago=400, source="acme-api", message="older line")
    _add(fake, seconds_ago=30, source="acme-api", message="newest line")
    result = await app.gl(None).aggregate("source:acme-api", _window(fake), (), ["message"], 5, [COUNT, NEWEST])
    assert result.api == "sampled"
    assert [r.keys[0] for r in result.rows] == ["newest line", "older line"]


def test_a_metric_over_no_values_reads_as_none():
    assert [normalize_value(v) for v in ("NaN", "-Infinity", "Infinity", float("nan"), 0, "a")] == [
        None, None, None, None, 0, "a"
    ]  # fmt: skip
    assert Metric("percentile", "took_ms", 99.9).name == "percentile(took_ms,99.9)"


def test_a_date_histogram_split_by_several_fields_is_one_time_group_and_the_fields_as_the_version_wants_them():
    modern = build_pivot((5, 2, 4), ["endpoint", "status"], 7, [COUNT], interval="1m")["row_groups"]
    assert modern == [
        {"type": "time", "interval": {"type": "timeunit", "timeunit": "1m"}, "fields": ["timestamp"]},
        {"type": "values", "fields": ["endpoint", "status"], "limit": 7},
    ]
    legacy = build_pivot((4, 3, 15), ["endpoint", "status"], 7, [COUNT], interval="1m")["row_groups"]
    assert legacy == [
        {"type": "time", "interval": {"type": "timeunit", "timeunit": "1m"}, "field": "timestamp"},
        {"type": "values", "field": "endpoint", "limit": 7},
        {"type": "values", "field": "status", "limit": 7},
    ]


@pytest.mark.parametrize("version", VERSIONS)
async def test_a_histogram_split_by_a_field_list_keys_its_rows_by_bucket_then_each_value(make_app, version):
    app, fake = make_app(version)
    _seed(fake)
    result = await app.gl(None).histogram_by(
        "source:acme-api", _window(fake), (), "1h", ["endpoint", "status"], 10, [COUNT]
    )
    pairs = {tuple(str(k) for k in r.keys[1:]): r.values["count()"] for r in result.rows}
    assert pairs == {("/pay", "200"): 8, ("/pay", "500"): 2, ("/orders", "200"): 3, ("/orders", "404"): 1}
    assert all(len(r.keys) == 3 for r in result.rows)
    single = await app.gl(None).histogram_by("source:acme-api", _window(fake), (), "1h", "endpoint", 10, [COUNT])
    assert all(len(r.keys) == 2 for r in single.rows)


@pytest.mark.parametrize("version", VERSIONS)
async def test_a_field_the_field_list_calls_text_loses_its_value_metrics_before_any_search(make_app, version):
    app, fake = make_app(version)
    for i in range(3):
        _add(fake, seconds_ago=60 + i, source="acme-api", endpoint="/pay", took_ms=f"{100 * (i + 1)} ms")
    result = await app.gl(None).aggregate("source:acme-api", _window(fake), (), ["endpoint"], 10, [COUNT, P50, P95])
    assert result.dropped == ("took_ms",) and "'took_ms' is stored as text" in (result.note or "")
    assert result.rows[0].values == {"count()": 3}
    assert not any(b"took_ms" in r.content for r in fake.requests if r.method == "POST")


@pytest.mark.parametrize("version", VERSIONS)
async def test_a_field_one_index_maps_as_text_is_left_out_when_the_search_refuses_it(make_app, version):
    app, fake = make_app(version)
    _seed(fake)
    _add(fake, seconds_ago=1200, source="acme-api", endpoint="/pay", took_ms="slow")  # an older index: keyword
    gl = app.gl(None)
    assert (await gl.field_types())["took_ms"] == "long"  # the field list reports the newest index
    result = await gl.aggregate("source:acme-api", _window(fake), (), ["endpoint"], 10, [COUNT, P50, NEWEST])
    assert result.dropped == ("took_ms",)
    rows = {r.keys[0]: r.values for r in result.rows}
    assert rows["/pay"]["count()"] == 11 and "percentile(took_ms,50)" not in rows["/pay"]
    assert rows["/pay"]["max(timestamp)"]  # metrics over other fields are kept
    by_bucket = await gl.histogram("source:acme-api", _window(fake), (), "1h", [COUNT, P95])
    assert by_bucket.dropped == ("took_ms",) and sum(r.values["count()"] for r in by_bucket.rows) == 15


@pytest.mark.parametrize("version", VERSIONS)
async def test_numeric_fields_keep_their_metrics_and_report_nothing_dropped(make_app, version):
    app, fake = make_app(version)
    _seed(fake)
    result = await app.gl(None).aggregate("source:acme-api", _window(fake), (), ["endpoint"], 10, [COUNT, P50])
    assert result.dropped == () and result.note is None


@pytest.mark.parametrize(
    ("kind", "number"),
    [("long", True), (None, True), ("string", False), ("date", False),
     ("compound(long,double)", True), ("compound(long,string)", False)],
)  # fmt: skip
def test_a_field_type_is_a_number_only_when_every_index_maps_it_as_one(kind, number):
    assert is_number_type(kind) is number
