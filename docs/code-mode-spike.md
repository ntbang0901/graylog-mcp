# Code mode, phase 0: what the Monty spike showed

Code mode lets a model write a short Python script that calls the read-only operations as functions, filters and
combines their results inside a sandbox, and returns only the answer. This spike checks that the plan holds before
any of it reaches `src/`. The bridge and its checks are in `tests/test_code_mode_spike.py`; nothing a model sees
changes yet (`tests/snapshots/model_surface.json` is untouched).

## Verdict

Keep [Monty](https://github.com/pydantic/monty) (`pydantic-monty` 1.7.0) as the sandbox and go on to phase 1. Every
check passes on Linux; CI on this pull request runs the same checks on macOS and Windows.

## What works

- **The operations as a module.** `ExternalModule` exposes the 21 read-only operations as `import graylog`; each is an
  async host function, so scripts `await graylog.count_logs(...)` and `asyncio.gather` several at once.
- **Results stay what the tools return.** Each call returns `json.loads(dumps(result))`: the same redacted, size-capped
  result a tool call gives. A script returning raw `search_logs` and `trace_request` results leaks none of the
  planted secrets, on Graylog 4.3 to 7.0, and every request is still a GET or a read-only POST.
- **Request counting.** The `requests_sent` context variable reaches the host calls, so `limits.max_requests` can cover
  a whole script.
- **Errors.** A `ToolInputError` reaches the script as a catchable exception with its message.
- **The language.** Comprehensions, lambdas, f-strings, small classes, `json`, `re` and `datetime` all run.
- **Cost.** A pool starts and runs a trivial script in about 10 ms.
- **Size.** "Errors per environment over 2 hours, busiest first" over three environments: 214 characters back to the
  model in one call, against 2,884 characters in four tool calls. The stubs describing all 21 functions are 4,346
  characters, against 55,807 for today's instructions and 11 tool declarations.

## What the sandbox refuses

`os.environ` ("not supported"), `open()` (`PermissionError`), `import socket` (`ModuleNotFoundError`),
`graylog.configure` and `graylog.ask` (not in the module), an endless loop (`TimeoutError` at
`max_feed_duration_secs`), more operation calls than the host allows.

## What changes in the plan

1. **Monty runs in worker subprocesses, not in this process.** `AsyncMonty` keeps a pool of `monty` worker processes,
   so a crash in the interpreter cannot take the server down (`MontyCrashedError`, worker replaced). The worker
   binary ships as `pydantic-monty-runtime` wheels for macOS (x86_64, arm64), Linux glibc and musl (x86_64,
   aarch64 and more) and Windows (win32, win_amd64); the client has wheels for CPython 3.11 to 3.15. The Docker
   image (`python:3.13-slim`, amd64 and arm64) is covered by the manylinux_2_28 wheels but was not built here: the
   extra is not installed in the image until phase 2.
2. **Type checking stays off.** Monty's bundled checker refuses ordinary scripts over results typed `dict[str, Any]`
   (`sorted(rows, key=lambda r: r["errors"], reverse=True)` fails with no-matching-overload). Arguments are checked
   on the host instead: `inspect.signature(fn).bind(...)` refuses `count_logs(querry=...)` before Graylog is asked.
   The stubs remain what the model reads to learn the API.
3. **Printed text must always go to a callback.** Without `print_callback`, `print()` in a script writes to the
   server's stdout, which is the MCP channel under stdio. `CollectString(max_bytes=...)` ends the script with
   `MemoryError` at its cap, so the bridge uses its own callback that keeps the first 2,000 characters.
4. **Wall-clock time needs a host timeout.** `max_feed_duration_secs` counts only interpreter time, not the time a
   script waits for Graylog. Phase 3 wraps the whole run in `asyncio.timeout`, with `request_timeout` as the pool's
   backstop.
5. **Result shapes belong in the stubs.** Scripts break on shapes the model has to guess: `log_histogram` buckets are
   `[label, count]` pairs and `error_summary` groups carry `value`, not a query. Phase 1 adds the main keys of each
   result to its stub (a `TypedDict` or a docstring).

## Packaging

`pydantic-monty>=1.7,<2` is an optional extra (`graylog-mcp[code]`) and in the dev group, so CI runs the spike on
every platform. Without the extra, the test module is skipped and the server is unchanged.
