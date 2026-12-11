---
name: graylog-setup
description: Explore Graylog logs and propose log field settings (service, trace, latency, error queries), operation sources and operation monitors with evidence for user approval. Use when setting up log fields, the Operations breakdown or Watchlist, or updating them after logs or failure rules changed.
---

Configure one environment through `configure`. Graylog remains read-only; proposals, approvals and monitor states
live on the local server. Begin with `configure(action="status", instance=...)` to see the field settings in use
(each with where it comes from: default, global, environment, group or instance), active sources and pending
proposals. This tool is available only on a server that this machine alone reaches, not to clients of a remote one. Reuse an existing pending
proposal when it covers the request.

## Fields

Set up the field settings first: root_cause, trace_request, `aggregate kind='errors'`, compare_periods and the
operation sources all read them. Do this when `status` shows them coming from `default`, when a tool reports a
missing service or trace field, or when the user asks.

1. `configure(action="detect_fields", instance=..., range="24h")` returns suggestions from candidate field names,
   each already checked, plus the current values. It is only a starting point: it finds nothing when a site names
   its fields differently (`svc`, `x_req_id`, `elapsed`) and never writes the business, technical or change queries.
2. Confirm each setting from the values, not the name. `describe(what="fields")` lists the fields;
   `aggregate(kind="top", field=...)` shows what one holds. A service field has a handful of names, not one value
   and not thousands of ids. A trace field links services: take a recent id and run `trace_request` on it; it must
   reach a second service. A latency field is numeric; its unit (`latency_unit`, ms or s) follows the values (a
   median of 0.2 is seconds). A status field holds HTTP codes. Exception and logger fields hold class names.
3. Write the queries with the user. `error_query` selects error lines; `business_error_query` the requests refused
   for a business reason (a rejected state, a domain exception), `technical_error_query` the technical failures, and
   `change_query` deploys and restarts. Read the project's logging code when you have it (log format, MDC keys, error
   codes). Ask the user only what the logs and code cannot answer, such as which codes are business failures.
4. `configure(action="propose_fields", instance=..., settings={...}, evidence=[...], steps=[...])` with only the
   keys to change; `''` or `[]` removes one at that scope so it is inherited. `scope="group"` sets it for every
   environment of the instance's group when they all log the same way; it is checked on each of them. Allowed keys:
   service_fields, trace_fields, version_fields, latency_fields, latency_unit, endpoint_fields, status_fields,
   error_query, business_error_query, technical_error_query, change_query, group_fields.exception,
   group_fields.logger, default_fields, slow_ms. Connection, redaction, timezone and auth settings are refused.
5. Validation refuses a field these logs lack, a latency field that is not numeric, a status field without HTTP
   codes and an invalid query. It warns about coverage under 1%, a service field with one value or 50 and more, a
   trace id that never spans two services, a latency unit that does not fit the values, a query that matches nothing
   or more than half of the logs, and exception or logger values that do not look like class names. Tell the user
   each warning; most mean the setting needs another look, some are fine (no business failure yet).
6. A masked value (`[EMAIL]`, `[REDACTED]`) in a query that `status` shows, sent back unchanged, keeps the real one;
   a mask inside an edited query is refused.

`configure(action="check")` also reports approved field settings that stopped working (`fields`: `broken` when a
field is gone or a query is refused, `warning` when coverage collapsed or a query matches nothing); the admin
Overview shows them too. Propose a fix the same way.

## Operations

**Updating approved sources.** When `status` already lists sources, change them rather than setting up again:

1. `configure(action="check", instance=..., range="24h")` searches the logs and says, per source, what no longer fits
   (`broken`: no messages, a mapped field gone; `warning`: a sparse field, a failure class or link that matched
   nothing; `unchecked`: Graylog did not answer, try a shorter range) and which monitors need attention.
2. Find the cause of each. For each of `uncounted_codes` (error codes on requests no failure rule counts), look at its
   lines and ask the user whether it is a failure; many are not. Rules that changed in the application do not show in
   the settings or always in the logs: ask what changed, and read the project's code for new codes or exceptions when
   you have it.
3. Propose the complete list, with every source and setting that still works exactly as `status` shows it. A masked
   value (`[EMAIL]`, `[REDACTED]`) sent back unchanged keeps the real one; a mask inside a rewritten query is refused,
   so leave such a query alone or ask the user to edit the config file. An unchanged source that no longer validates is
   carried over as `unverified`; tell the user. Keep source names: monitors are bound to them, and a list that would
   stop a working monitor is refused until the monitor is removed.

Explore the environment with `describe(what="fields")`, `aggregate(kind="top", field=...)` and `search_logs`.
Discover log types through a discriminator such as log_type, event_type or logger, then inspect each type separately.
Do not infer that fields observed anywhere in the environment coexist on the same messages. Use a broad enough
window to cover normal traffic, and record the total, field coverage and a few redacted samples per source.

Recognize these common shapes; confirm the actual names from the logs:

- A gateway carries a service, HTTP method, URL or route, status code and request duration.
- An interceptor carries a request path, a Class->method function and execution time. Represent it as a function
  source with fields.operation for the function and fields.parent for the request path; set service when present.
- A consumer carries a queue/topic or handler, service, duration and success/error result. Use kind="consumer".
- Workflow steps present only in message text need an extractor or pipeline installed by the Graylog administrator.
  Propose such a source anyway, with fields.operation set to the text field (for example `message`): validation
  reports `status: "needs_extractor"` with `extractor_fields`, example names for the fields to ask the Graylog
  administrator to set (a convention: they choose the real names, and you propose the source again mapping those).
  A proposal holding it stays pending and cannot be approved. When approving by whole list, propose the list that
  can be approved and report the needs_extractor source in chat with its guidance; propose it only when the user
  wants the guidance card on the page. Explain which structured fields are missing; this server never installs or
  changes Graylog processing.
- A source without a latency field is still worth proposing: validation reports `status: "partial"` (traffic and
  errors only, or traffic only when it has no status, ok or failure query; no latency) and approval works. Say so to the
  user. Percentile rules need a latency field.

Propose the complete source list with `configure(action="propose_operations", instance=..., sources=[...],
evidence=[...])`. Sources replace the active list on approval, so preserve existing sources that are still useful.
Each source is `{name, kind, query, fields, latency_unit, normalize, failure, links}` (failure and links are optional, below). kind is api, consumer, function or workflow;
fields.operation is required; optional roles are service, method, latency, status or ok, code, parent, child and parent_function (the field
naming the calling function; a function source that maps it is shown as a call tree, else as a flat list). Use
latency_unit="ms" or "s" based on observed values and the logging contract. normalize=true groups URLs after
removing hosts/query strings and replacing numeric IDs and UUID path segments. Prefer an existing route template
when available. Each evidence entry corresponds to one source. Validation must find matching messages, existing
fields within that type and numeric latency/status; review its coverage and route preview before presenting the proposal.
Map status to numeric HTTP codes, not a textual SUCCESS/FAILED field. Status-based errors count 5xx; 4xx are excluded.
Map code to the application's own error code or reason (for example `error_code`) when the logs carry one; the
operation page lists the most frequent codes the operation logged (every request that carries the field, 4xx
included) and the mix of 2xx/3xx/4xx/5xx from status. Validation requires each mapped field to exist in matching
messages of the validation window, so a sparse code field needs a window that contains it.

**Ask what a failure is here.** The status or ok rule only counts technical failures; a request refused with HTTP
200 (a domain exception, a rejected state change, a result code) is invisible to it. Before proposing, ask the user
what counts as a failure for each service, and look for the fields that say so: `error_code`, `result`, an exception
class, a state name (`aggregate(kind="top", ...)` on them, per log type). Add them as `failure`, a table of at most
four named Lucene queries such as `{"business": 'result:"REJECTED"'}`. Class names are lower case words; use
`technical` and `business` unless the user names others. Without a `technical` entry the status 5xx or ok false rule
stays the technical class. Never guess what a code means: show the top values and ask. Validation reports how many
lines each class matched (`failure_counts`) with one sample (`failure_samples`); a class that matched nothing is
fine if the failure simply has not happened yet, but check the query against a wider window first. A source with only
`failure` queries (no status or ok) can still carry an `err` monitor rule.

**Link the layers.** When the same request is logged at more than one layer (a gateway, the service behind it, the
services that one calls), give the caller's source `links`, at most three: `{to, by, ...}` naming another source of
the proposal that is not a function source. The operation page then shows a Path block with both directions.

- `by="route"` joins on the normalized route and needs no trace id. It compares the two operation fields; set
  `from_field` / `to_field` when another field holds the shared path (a gateway's backend path, say), and
  `service_from` + `service_to` (together) when both sides name the service, so equal routes of other services stay out.
- `by="trace"` samples recent trace ids of the operation and reads the other source for them. Before proposing it,
  check that one trace id really appears in both layers (`trace_request` on a recent one): many systems do not pass
  the id on.

An in-service operation source is often hidden in the interceptor log: the one line per request that describes the
entry point itself (told apart by its name field), with the request path as its operation. Validation reports what
each link found on a sample (`link_matches`: sampled and matched routes or trace ids). Nothing matching is not
refused, but say so to the user.

Also send `steps=[{tool, arguments, result}, ...]` with either propose action: the read-only calls that led to the
proposal (at most 30, the ones that mattered), each as one short line, for example `{tool: "aggregate",
arguments: "kind=top field=log_type range=24h", result: "gateway 9, consumer 3"}`. The proposal card shows them
under "What the agent did"; they are redacted and cut to 200 characters each.

Show the user the proposed fields, validation window, coverage, route preview and proposal id. A saved proposal
does not affect searches. Call `configure(action="approve", id=..., instance=...)` only when the user explicitly
approves that proposal in chat; they can also approve it on the Operation sources page (field settings on the Log
fields page). A proposal goes stale only when the settings it changes were edited since: then read status and
propose against the current settings. `reject` discards a pending proposal. `undo` puts back only the settings an
approval wrote, keeping other edits, and is refused when those settings were edited since.

After approving sources, propose monitors only for operation keys observed in the data: service + method +
normalized operation (omit roles absent from the source). Use `configure(action="propose_monitor", operation=...,
source=..., rules=[...], window="10m", baseline="1d", evidence=[...], instance=...)`. Pass the approved source name;
the proposal binds it so zero traffic remains measurable. Reuse the returned operation key verbatim: service and
method values containing spaces or quotes are JSON-quoted. Redacted identities cannot be monitored.
Supported rules are `p95 > 1000ms`,
`err > 2%`, `traffic < 50%` and `new error code`. Choose thresholds from the user's objective or measured healthy
periods, not invented defaults. baseline is 1d or 7d; compare like seasonal windows. rules=[] proposes removal.
Monitor changes need the same explicit approval. The monitor dialog on the page can test a rule set against the
last 24 hours (when it would have fired) before it is proposed; that read is for the user, not a tool. The admin
server checks every five minutes; each rule must breach continuously for the window. Missing data and retention
gaps are unknown. `scan(rules=["monitors"])` shows approved
monitor checks without advancing live timers, and the Watchlist page shows pending/breached/unknown state.
Only the periodic checker persists duration state. Notifications are not implemented.
