"""Code mode, phase 0: can a script written by the model call the operations inside a Monty sandbox?

A spike, not a feature: the bridge below lives here until phase 1 moves it to ``src/graylog_mcp/codemode/``. It
checks what the plan rests on: the operations run as async host functions of a sandbox with no files, network or
environment; their results stay redacted and read-only; a wrong argument is refused before Graylog is asked; and
time, calls and printed text are capped. CI runs it on Linux, macOS and Windows.

Monty's type checker is off: on ordinary scripts over results typed ``dict[str, Any]`` it refuses code that runs
(``sorted(rows, key=lambda r: r["errors"])``). Arguments are checked on the host against the operation's signature
instead, and the stubs are what the model reads to learn the API.
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from typing import Any

import pytest

from graylog_mcp.client import requests_sent
from graylog_mcp.operations import OPERATIONS
from graylog_mcp.shaping import dumps
from tests.conftest import make_config
from tests.fake_graylog import FakeGraylog
from tests.test_tools_contract import LEAKS, assert_read_only

pm = pytest.importorskip("pydantic_monty")

# operations a script may call: everything that only reads; not configure (writes this machine's config) and not
# ask (may call an outside language model, once per loop iteration)
ALLOWED = (
    "search_logs",
    "count_logs",
    "log_histogram",
    "top_values",
    "error_summary",
    "extract_values",
    "get_message",
    "context_around",
    "trace_request",
    "compare_periods",
    "scan",
    "root_cause",
    "detect_changes",
    "service_map",
    "list_instances",
    "list_streams",
    "list_fields",
    "list_glossary",
    "list_presets",
    "list_scan_rules",
    "run_preset",
)
MAX_PRINTED = 2000  # characters of printed text returned with the result


def stubs() -> str:
    """The ``graylog`` module as the sandbox's type checker sees it: one async function per allowed operation."""
    lines = ["from typing import Any", ""]
    for name in ALLOWED:
        params = []
        for p in list(inspect.signature(OPERATIONS[name].fn).parameters.values())[1:]:
            text = f"{p.name}: {p.annotation}"
            if p.default is not inspect.Parameter.empty:
                text += f" = {p.default!r}"
            params.append(text)
        lines.append(f"async def {name}({', '.join(params)}) -> dict[str, Any]: ...")
    return "\n".join(lines) + "\n"


@dataclass
class Run:
    result: Any
    printed: str
    calls: int
    requests: int

    @property
    def text(self) -> str:
        return dumps({"result": self.result, "printed": self.printed})


async def run_code(app: Any, code: str, *, max_calls: int = 40, seconds: float = 5.0) -> Run:
    calls = [0]

    def host(name: str) -> Any:
        fn = OPERATIONS[name].fn
        signature = inspect.signature(fn)

        async def call(*args: Any, **kwargs: Any) -> Any:
            try:
                signature.bind(app, *args, **kwargs)
            except TypeError as exc:
                raise TypeError(f"{name}: {exc}") from None
            calls[0] += 1
            if calls[0] > max_calls:
                raise RuntimeError(f"a script may call Graylog operations at most {max_calls} times")
            result = fn(app, *args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            return json.loads(dumps(result))  # exactly what the tool would have returned, as plain JSON values

        return call

    module = pm.ExternalModule({name: host(name) for name in ALLOWED}, stubs=stubs())
    printed: list[str] = []

    def collect(_stream: str, text: str) -> None:
        # CollectString(max_bytes=...) ends the script with MemoryError at the cap; a script that prints too much
        # should still return its result, with its printed text cut
        room = MAX_PRINTED - sum(map(len, printed))
        if room > 0:
            printed.append(text[:room])

    sent = [0]
    token = requests_sent.set(sent)
    try:
        async with (
            pm.AsyncMonty(request_timeout=seconds + 5) as pool,
            pool.checkout(
                limits={"max_feed_duration_secs": seconds, "max_suspensions": max_calls + 10},
                external_modules={"graylog": module},
            ) as session,
        ):
            result = await session.feed_run(code, print_callback=collect)
    finally:
        requests_sent.reset(token)
    return Run(result, "".join(printed), calls[0], sent[0])


def two_environments() -> tuple[Any, FakeGraylog]:
    from graylog_mcp.tools import App

    fake = FakeGraylog("5.2.4")
    instance = {"url": "https://graylog.test", "token_env": "TEST_GRAYLOG_TOKEN"}
    app = App.create(make_config(instances={"acme/uat": instance, "acme/prod": instance}), transport=fake.transport)
    return app, fake


MULTI_ENV = """
import graylog

envs = [i["name"] for i in (await graylog.list_instances())["instances"]]
rows = []
for env in envs:
    h = await graylog.log_histogram(query="level:<=3", range="2h", instance=env)
    rows.append({"env": env, "errors": sum(count for _, count in h["buckets"]), "peak": h.get("peak")})
sorted(rows, key=lambda r: r["errors"], reverse=True)
"""


async def test_a_loop_over_environments_returns_only_the_summary():
    app, fake = two_environments()
    run = await run_code(app, MULTI_ENV)
    assert [r["env"] for r in run.result] and all(r["errors"] > 0 for r in run.result)
    envs = {"main", "acme/uat", "acme/prod"}  # make_config keeps its own instance beside the two added
    assert {r["env"] for r in run.result} == envs
    assert run.calls == 4
    assert run.requests > 0  # the request count of the call still sees the sandbox's requests

    # the same answer through tools: every result goes through the model
    one_by_one = [dumps(await OPERATIONS["list_instances"].fn(app))]
    for env in sorted(envs):
        one_by_one.append(dumps(await OPERATIONS["log_histogram"].fn(app, "level:<=3", "2h", instance=env)))
    assert len(run.text) * 5 < sum(map(len, one_by_one)), (len(run.text), sum(map(len, one_by_one)))
    assert_read_only(fake)
    await app.close()


async def test_a_chain_of_dependent_steps(make_app):
    app, fake = make_app("6.1.2")
    code = """
import graylog
groups = (await graylog.error_summary(range="2h"))["groups"]
top = max(groups, key=lambda g: g["count"])
h = await graylog.log_histogram(query=f'exception_class:"{top["value"]}"', range="2h")
{"group": top["value"], "count": top["count"], "onset": h.get("onset")}
"""
    run = await run_code(app, code)
    assert run.result["count"] >= 25 and "SocketTimeout" in run.result["group"]
    assert run.calls == 2
    assert_read_only(fake)


async def test_raw_results_returned_by_a_script_stay_redacted(make_app, version):
    app, fake = make_app(version)
    code = """
import graylog
out = []
for q in ["*", "level:<=3", "trace_id:req-7f3a9c"]:
    out.append(await graylog.search_logs(query=q, range="2h", limit=100, dedup_lines=False, fields=["*"]))
out.append(await graylog.trace_request("req-7f3a9c", range="1h"))
print(out[-1])
out
"""
    run = await run_code(app, code)
    for leak in LEAKS:
        assert leak not in run.text, f"leaked {leak!r}"
    assert_read_only(fake)


@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("import os\nos.environ", "not supported"),
        ("open('/etc/passwd').read()", "PermissionError"),
        ("import socket", "ModuleNotFoundError"),
        ("import graylog\nawait graylog.configure(action='status')", "configure"),
        ("import graylog\nawait graylog.ask('what broke?')", "ask"),
        ("while True:\n    pass", "TimeoutError"),
    ],
)
async def test_what_a_script_cannot_do(make_app, code, error):
    app, fake = make_app()
    with pytest.raises(pm.MontyError) as caught:
        await run_code(app, code, seconds=1.0)
    assert error in str(caught.value)
    assert fake.requests == []


async def test_a_wrong_argument_is_refused_before_graylog_is_asked(make_app):
    app, fake = make_app()
    with pytest.raises(pm.MontyError) as caught:
        await run_code(app, "import graylog\nawait graylog.count_logs(querry='level:3')")
    assert "count_logs" in str(caught.value) and "querry" in str(caught.value)
    assert fake.requests == []


async def test_an_operation_error_reaches_the_script_with_its_message(make_app):
    app, _ = make_app()
    code = """
import graylog
try:
    await graylog.search_logs(query="*", offset=-1)
    r = "no error"
except Exception as exc:
    r = str(exc)
r
"""
    run = await run_code(app, code)
    assert "offset" in run.result


async def test_calls_are_capped(make_app):
    app, _ = make_app()
    code = "import graylog\nfor _ in range(10):\n    await graylog.count_logs(range='1h')"
    with pytest.raises(pm.MontyError) as caught:
        await run_code(app, code, max_calls=3)
    assert "at most 3" in str(caught.value)


async def test_printed_text_is_collected_and_capped(make_app, capsys):
    app, _ = make_app()
    run = await run_code(app, "for i in range(1000):\n    print('line', i)\n1")
    assert run.result == 1 and run.printed.startswith("line 0")
    assert len(run.printed) == MAX_PRINTED
    assert capsys.readouterr().out == ""  # nothing reaches stdout, the MCP stdio channel


async def test_operations_run_concurrently(make_app):
    app, _ = make_app()
    code = """
import asyncio, graylog
counts = await asyncio.gather(*[graylog.count_logs(query=q, range="2h") for q in ["level:3", "level:4", "level:6"]])
[c["count"] for c in counts]
"""
    run = await run_code(app, code)
    assert len(run.result) == 3 and run.calls == 3


def test_every_allowed_operation_has_a_stub_the_checker_reads():
    text = stubs()
    for name in ALLOWED:
        assert f"async def {name}(" in text
    assert "configure" not in text and "async def ask(" not in text
