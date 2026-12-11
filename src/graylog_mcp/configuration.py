"""Pending local configuration changes, approval, and guarded undo. Never writes to Graylog."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
import tomllib
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import Any

import tomlkit

from graylog_mcp import field_checks
from graylog_mcp.backends import Graylog
from graylog_mcp.client import GraylogError
from graylog_mcp.config import (
    Config,
    ConfigError,
    InstanceConfig,
    Workload,
    parse_monitors,
    parse_workloads,
    workload_dict,
)
from graylog_mcp.explorer import gate, open_scope
from graylog_mcp.links import validate_links
from graylog_mcp.setup import configfile
from graylog_mcp.setup.service import home_dir
from graylog_mcp.tools import App, ToolInputError
from graylog_mcp.upkeep import broken_monitors, check, restore_masked
from graylog_mcp.wal_lock import wal_lock
from graylog_mcp.workloads import errors, validate_source

AUTHOR: ContextVar[str] = ContextVar("configuration_author", default="agent")
MAX_BODY = 512_000
MAX_STEPS = 30
MAX_STEP_TEXT = 200
LIST_KINDS = ("workloads", "monitors")  # proposal kinds whose payload is one instance's whole list
# InstanceConfig attributes the config file sets that a running server takes up without a restart
LOCAL_SETTINGS = (*LIST_KINDS, *dict.fromkeys(k.split(".")[0] for k in configfile.INVESTIGATION_SETTINGS))
STALE = "the settings this proposal changes have changed since it was made; propose again to preserve those edits"
log = logging.getLogger(__name__)


@contextmanager
def database():
    path = home_dir() / "operations.db"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with wal_lock(path):
        con = sqlite3.connect(path, timeout=10)
        try:
            path.chmod(0o600)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA journal_mode=WAL")
            con.execute(
                "CREATE TABLE IF NOT EXISTS proposals (id TEXT PRIMARY KEY, target TEXT NOT NULL, "
                "instance TEXT NOT NULL, created REAL NOT NULL, author TEXT NOT NULL, kind TEXT NOT NULL, "
                "status TEXT NOT NULL, payload TEXT NOT NULL, evidence TEXT NOT NULL, "
                "before_text TEXT NOT NULL, after_text TEXT, changed REAL, "
                "before_hash TEXT NOT NULL, after_hash TEXT)"
            )
            columns = {r["name"] for r in con.execute("PRAGMA table_info(proposals)")}
            if "steps" not in columns:
                con.execute("ALTER TABLE proposals ADD COLUMN steps TEXT NOT NULL DEFAULT '[]'")
            # Rows from before 'touched' keep the old rule: any change to the file makes them stale.
            if "touched" not in columns:
                con.execute("ALTER TABLE proposals ADD COLUMN touched TEXT NOT NULL DEFAULT ''")
            con.execute(
                "CREATE TABLE IF NOT EXISTS monitor_states (target TEXT NOT NULL, operation TEXT NOT NULL, "
                "body TEXT NOT NULL, PRIMARY KEY(target, operation))"
            )
        except BaseException:
            con.close()
            raise
    try:
        yield con
    finally:
        con.close()


def config_path(app: App, *, require_file: bool = True) -> Path:
    source = app.config.source
    if not source or source in ("env", "test", "editor") or (require_file and not Path(source).expanduser().is_file()):
        raise ToolInputError("configuration proposals need a config file; run graylog-mcp init first")
    return Path(source).expanduser().resolve()


def config_hash(path: Path) -> str:
    merged = configfile.merged(configfile.load_raw(path), path.parent)
    return hashlib.sha256(json.dumps(merged, sort_keys=True).encode()).hexdigest()


def _updates(app: App, current: Config, strict: bool) -> dict[str, InstanceConfig]:
    """The loaded instances with their local settings taken from ``current``; with ``strict``, an instance whose
    connection changed or that is gone refuses them all, else it is left as loaded."""
    updates = {}
    for name, old in app.config.instances.items():
        incoming = current.instances.get(name)
        if incoming is None or incoming.url != old.url:
            if strict:
                raise ToolInputError("instance connection changed; reload this server before configuring operations")
            continue
        updates[name] = replace(old, **{key: getattr(incoming, key) for key in LOCAL_SETTINGS})
    return updates


def _apply(app: App, updates: dict[str, InstanceConfig]) -> None:
    for name, updated in updates.items():
        if updated.service_fields != app.config.instances[name].service_fields:
            app.focus_cache.pop(name, None)  # resolved with the old service field
        app.config.instances[name] = updated
        app.instances[name].cfg = updated


def refresh(app: App, *, strict: bool = True) -> None:
    """An admin approval must be visible to already-running stdio and shared-server Apps."""
    try:
        try:
            path = config_path(app, require_file=False)
        except ToolInputError:
            return
        if not path.is_file():
            raise ConfigError("configuration file is missing")
        current = configfile.validate(configfile.load_raw(path), source=str(path), base_dir=path.parent)
        updates = _updates(app, current, strict=True)
    except (OSError, ConfigError, ToolInputError):
        if strict:
            raise
        log.warning("Cannot refresh operation settings; keeping the loaded configuration", exc_info=True)
        return
    # Apply only after every loaded instance has passed validation.
    _apply(app, updates)


def sync(app: App) -> None:
    """Take up settings approved in another process (the admin page, another client) when the file has changed
    since this App last looked. Called before every tool call, so it costs one stat when nothing changed."""
    try:
        path = config_path(app, require_file=False)
        stat = path.stat()
    except (ToolInputError, OSError):
        return
    stamp = (stat.st_mtime_ns, stat.st_size)
    # no stamp yet: the file may have changed between loading the App and its first tool call
    if app.config_stamp != stamp:
        refresh(app, strict=False)
    app.config_stamp = stamp


def target(app: App, instance: str, scope: str | None = None) -> str:
    """Where proposals for an instance, or for a whole group with ``scope='group:<g>'``, are kept."""
    if scope and scope.startswith("group:"):
        return hashlib.sha256(f"{config_path(app, require_file=False)}\0{scope}".encode()).hexdigest()
    cfg = app.config.instance(instance)
    # A proposal for a removed/replaced environment cannot cross to another target with the same name.
    return hashlib.sha256(f"{config_path(app, require_file=False)}\0{cfg.name}\0{cfg.url}".encode()).hexdigest()


def targets(app: App, instance: str) -> tuple[str, ...]:
    """The instance's own target, and its group's when it has one."""
    cfg = app.config.instance(instance)
    own = target(app, cfg.name)
    return (own, target(app, cfg.name, f"group:{cfg.group}")) if cfg.group else (own,)


def _row(con: sqlite3.Connection, app: App, instance: str, id: str) -> sqlite3.Row:
    keys = targets(app, instance)
    row = con.execute(
        f"SELECT * FROM proposals WHERE id=? AND target IN ({','.join('?' * len(keys))})", (id, *keys)
    ).fetchone()
    if row is None:
        raise ToolInputError("proposal not found for this configuration and instance")
    return row


def settings_hash(cfg: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            [[workload_dict(w) for w in cfg.workloads], [monitor_dict(m) for m in cfg.monitors]], sort_keys=True
        ).encode()
    ).hexdigest()


def setting_value(cfg: InstanceConfig, key: str) -> Any:
    """What one instance uses for a setting, as JSON; also its workloads and monitors."""
    if key == "workloads":
        return [workload_dict(w) for w in cfg.workloads]
    if key == "monitors":
        return [monitor_dict(m) for m in cfg.monitors]
    return field_checks.setting_value(cfg, key)


def scope_instances(config: Config, scope: str) -> list[InstanceConfig]:
    kind, _, name = scope.partition(":")
    return [c for c in config.instances.values() if (c.group == name if kind == "group" else c.name == name)]


class Snapshot:
    """The config file as it is now: the tables written in it, and what the server loads from it."""

    def __init__(self, path: Path):
        self.path = path
        self.text = path.read_text(encoding="utf-8")
        try:
            self.raw = tomllib.loads(self.text)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path}: invalid TOML: {exc}") from None
        self.config = configfile.validate(self.raw, source=str(path), base_dir=path.parent)
        self._digests: dict[tuple[str, tuple[str, ...]], str] = {}

    def values(self, scope: str, keys: list[str]) -> dict[str, Any]:
        return {key: configfile.scope_value(self.raw, scope, key) for key in keys}

    def digest(self, scope: str, keys: list[str]) -> str:
        """The settings as written at the scope and as each of its instances uses them, includes applied: a
        change anywhere else in the config leaves it as it is."""
        memo = (scope, tuple(keys))
        if memo not in self._digests:
            used = {c.name: {k: setting_value(c, k) for k in keys} for c in scope_instances(self.config, scope)}
            body = json.dumps([self.values(scope, keys), used], sort_keys=True, default=str)
            self._digests[memo] = hashlib.sha256(body.encode()).hexdigest()
        return self._digests[memo]


def _touched(row: sqlite3.Row) -> dict[str, Any] | None:
    return json.loads(row["touched"]) if row["touched"] else None


def _undoable(row: sqlite3.Row, snap: Snapshot, digest: str) -> bool:
    """Undo restores what an approval replaced, so only while what it wrote is still there."""
    if row["status"] != "approved":
        return False
    if (row["after_text"], row["after_hash"]) == (snap.text, digest):
        return True
    touched = _touched(row)
    return touched is not None and snap.digest(touched["scope"], touched["keys"]) == touched.get("after_digest")


def _view(row: sqlite3.Row) -> dict[str, Any]:
    touched = _touched(row)
    return {
        **{k: row[k] for k in ("id", "instance", "created", "author", "kind", "status", "changed")},
        "scope": touched["scope"] if touched else f"instance:{row['instance']}",
        "payload": json.loads(row["payload"]),
        "evidence": json.loads(row["evidence"]),
        "steps": json.loads(row["steps"]),
    }


def status(app: App, instance: str | None = None) -> dict[str, Any]:
    from graylog_mcp.field_settings import effective

    refresh(app)
    gl = app.gl(instance)
    workloads = [workload_dict(w) for w in gl.cfg.workloads]
    monitors = [monitor_dict(m) for m in gl.cfg.monitors]
    fields = effective(app, gl.cfg)
    # Status is still useful without a file, but there can be no writable proposals.
    try:
        keys = targets(app, gl.cfg.name)
    except ToolInputError:
        return {
            "instance": gl.cfg.name,
            "fields": fields,
            "workloads": workloads,
            "monitors": monitors,
            "proposals": [],
            "states": [],
            "writable": False,
        }
    path = config_path(app)
    snap, digest = Snapshot(path), config_hash(path)
    with database() as con:
        rows = con.execute(
            f"SELECT * FROM proposals WHERE target IN ({','.join('?' * len(keys))}) ORDER BY created DESC LIMIT 100",
            keys,
        ).fetchall()
        states = [json.loads(r[0]) for r in con.execute("SELECT body FROM monitor_states WHERE target=?", keys[:1])]
    proposals = [{**_view(r), "undoable": _undoable(r, snap, digest)} for r in rows]
    active = {m.operation for m in gl.cfg.monitors}
    signature = settings_hash(gl.cfg)
    return {
        "instance": gl.cfg.name,
        "fields": fields,
        "workloads": workloads,
        "monitors": monitors,
        "proposals": proposals,
        "states": [s for s in states if s["operation"] in active and s.get("settings_hash") == signature],
        "writable": True,
    }


def monitor_dict(m: Any) -> dict[str, Any]:
    return {
        "operation": m.operation,
        "source": m.source,
        "rules": list(m.rules),
        "for": m.window,
        "baseline": m.baseline,
    }


def _entry(data: Any, name: str, effective: dict[str, Any]) -> Any:
    if name in effective.get("instances", {}) or "/" not in name:
        return data.setdefault("instances", {}).setdefault(name, {})
    group, env = name.split("/", 1)
    return data.setdefault("groups", {}).setdefault(group, {}).setdefault("environments", {}).setdefault(env, {})


def _write(document: Any, scope: str, values: dict[str, Any], effective: dict[str, Any]) -> Any:
    """The document with each value set at the scope; None removes a setting so it is inherited."""
    kind, _, name = scope.partition(":")
    if kind == "instance":
        # The table an environment's own settings go in, also when the environment comes from an include.
        entry = _entry(document, name, effective)
        for key in LIST_KINDS:
            if key in values:
                if values[key] is None:
                    entry.pop(key, None)
                else:
                    entry[key] = values[key]
    rest = {k: "" if v is None else v for k, v in values.items() if k not in LIST_KINDS}
    return configfile.write_scope(document, scope, rest) if rest else document


def _changes(kind: str, payload: Any) -> dict[str, Any]:
    """A proposal's payload as settings to write; an empty field setting means: remove it here, inherit."""
    if kind in LIST_KINDS:
        return {kind: payload}
    return {key: None if value in (None, "", []) else value for key, value in payload.items()}


def render_change(path: Path, before: str, scope: str, kind: str, payload: Any, only_change: bool = False) -> str:
    """The config text after the change; with only_change, just the tables the change sets."""
    document = tomlkit.parse(before)
    effective = configfile.merged(document.unwrap(), path.parent)
    values = _changes(kind, payload)
    if not only_change:
        return tomlkit.dumps(_write(document, scope, values, effective))
    removed = sorted(k for k, v in values.items() if v is None and k not in LIST_KINDS)
    kept = {k: v for k, v in values.items() if v is not None or k in LIST_KINDS}
    text = tomlkit.dumps(_write(tomlkit.document(), scope, kept, effective)) if kept else ""
    return text + "".join(f"# {key}: removed at {scope}, inherited from a wider scope\n" for key in removed)


def _restore(path: Path, text: str, scope: str, values: dict[str, Any]) -> str:
    document = tomlkit.parse(text)
    return tomlkit.dumps(_write(document, scope, values, configfile.merged(document.unwrap(), path.parent)))


def _unchanged(path: Path, row: sqlite3.Row, undo: bool) -> str:
    """The config text, which must still be what the proposal (or its approval, for undo) started from."""
    current = path.read_text(encoding="utf-8")
    expected = row["after_text"] if undo else row["before_text"]
    expected_hash = row["after_hash"] if undo else row["before_hash"]
    if current != expected or config_hash(path) != expected_hash:
        raise ToolInputError("config has changed since this proposal; propose again to preserve those edits")
    return current


def _approvable(path: Path, row: sqlite3.Row) -> tuple[str, str]:
    """The config text a pending proposal applies to, and its scope; refused when what it touches has changed."""
    touched = _touched(row)
    if touched is None:
        return _unchanged(path, row, undo=False), f"instance:{row['instance']}"
    snap = Snapshot(path)
    if snap.digest(touched["scope"], touched["keys"]) != touched["before_digest"]:
        raise ToolInputError(STALE)
    return snap.text, touched["scope"]


def needing_extractor(row: sqlite3.Row) -> list[str]:
    """Names of the sources in a proposal that validation found usable only after a Graylog extractor is added."""
    evidence = json.loads(row["evidence"])
    checked = evidence.get("validation", []) if isinstance(evidence, dict) else []
    return [v["source"]["name"] for v in checked if v.get("status") == "needs_extractor"]


def refuse_unready(row: sqlite3.Row) -> None:
    if names := needing_extractor(row):
        raise ToolInputError(
            f"cannot approve: {', '.join(names)} needs a Graylog extractor first, and this server never writes to "
            "Graylog. Propose again without it, or once the extractor sets the field the source maps"
        )


def preview(app: App, instance: str, id: str) -> dict[str, Any]:
    """The TOML that approving a pending proposal would write, as the same rendering approval uses. Writes nothing."""
    refresh(app)
    path = config_path(app)
    with database() as con:
        row = _row(con, app, instance, id)
    if row["status"] != "pending":
        raise ToolInputError(f"a {row['status']} proposal writes nothing")
    refuse_unready(row)
    current, scope = _approvable(path, row)
    payload = json.loads(row["payload"])
    text = render_change(path, current, scope, row["kind"], payload, only_change=True)
    return {"id": id, "kind": row["kind"], "toml": text}


def clean_steps(app: App, steps: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """The read-only calls the agent made, redacted and cut to a line each, as the proposal card lists them."""
    if not steps:
        return []
    if len(steps) > MAX_STEPS:
        raise ToolInputError(f"give at most {MAX_STEPS} steps; summarize the rest in the evidence")
    out = []
    for step in steps:
        if not isinstance(step, dict) or not isinstance(step.get("tool"), str) or not step["tool"].strip():
            raise ToolInputError("each step needs a tool name: {tool, arguments, result}")
        entry = {}
        for key in ("tool", "arguments", "result"):
            value = step.get(key, "")
            if not isinstance(value, str):
                raise ToolInputError(f"step {key} must be a short string")
            # Redact before cutting, so a cut cannot leave half a secret that no rule matches.
            text = " ".join(app.redactor.text(value).split())
            entry[key] = text if len(text) <= MAX_STEP_TEXT else text[: MAX_STEP_TEXT - 1] + "…"
        out.append(entry)
    return out


def propose(
    app: App,
    instance: str,
    kind: str,
    payload: Any,
    evidence: Any,
    before: str,
    author: str | None = None,
    steps: list[dict[str, str]] | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    """Save a pending change of ``kind`` at ``scope`` (default the instance; 'group:<g>' for field settings)."""
    path = config_path(app)
    snap = Snapshot(path)
    if snap.text != before:
        raise ToolInputError("config changed during validation; propose again against the current config")
    if len(json.dumps([payload, evidence]).encode()) > MAX_BODY:
        raise ToolInputError("proposal is too large (maximum 512 KB)")
    scope = scope or f"instance:{instance}"
    text = render_change(path, before, scope, kind, payload)
    configfile.validate_text(text, base_dir=path.parent)
    keys = [kind] if kind in LIST_KINDS else list(payload)
    touched = {
        "scope": scope,
        "keys": keys,
        "before": snap.values(scope, keys),
        "before_digest": snap.digest(scope, keys),
    }
    id = uuid.uuid4().hex[:16]
    with database() as con, con:
        con.execute(
            "INSERT INTO proposals "
            "(id,target,instance,created,author,kind,status,payload,evidence,before_text,before_hash,steps,touched) "
            "VALUES (?,?,?,?,?,?,'pending',?,?,?,?,?,?)",
            (
                id,
                target(app, instance, scope),
                instance,
                time.time(),
                author or AUTHOR.get(),
                kind,
                json.dumps(payload),
                json.dumps(app.redactor.value(evidence)),
                before,
                config_hash(path),
                json.dumps(steps or []),
                json.dumps(touched),
            ),
        )
    return {
        "id": id,
        "status": "pending",
        "instance": instance,
        "scope": scope,
        "kind": kind,
        "payload": payload,
        "evidence": evidence,
        "next": "Review and approve this proposal; it has no effect until then.",
    }


def decide(app: App, instance: str, id: str, action: str) -> dict[str, Any]:
    path = config_path(app)
    with database() as con:
        # The write transaction serializes approve/reject/undo across CLI, MCP and admin processes.
        con.execute("BEGIN IMMEDIATE")
        row = _row(con, app, instance, id)
        expected_status = "approved" if action == "undo" else "pending"
        new_status = {"approve": "approved", "reject": "rejected", "undo": "undone"}[action]
        if row["status"] == new_status:
            return {"id": id, "status": new_status}  # retry after a lost response
        if row["status"] != expected_status:
            raise ToolInputError(f"cannot {action} a {row['status']} proposal")
        touched = _touched(row)
        if action == "approve":
            refuse_unready(row)
            current, scope = _approvable(path, row)
            text = render_change(path, current, scope, row["kind"], json.loads(row["payload"]))
        elif action == "undo":
            current = path.read_text(encoding="utf-8")
            if current == row["after_text"]:
                text = row["before_text"]  # nothing else changed: the exact file it replaced
            elif touched is None:
                current = _unchanged(path, row, undo=True)
                text = row["before_text"]
            elif Snapshot(path).digest(touched["scope"], touched["keys"]) != touched.get("after_digest"):
                raise ToolInputError(STALE.replace("this proposal changes", "this approval wrote"))
            else:
                text = _restore(path, current, touched["scope"], touched["before"])
        if action == "approve":
            # what this approval replaces, which the undo shortcut puts back whole: an unrelated edit made between
            # proposing and approving is in it, so undo keeps that edit
            con.execute(
                "UPDATE proposals SET before_text=?, before_hash=? WHERE id=?", (current, config_hash(path), id)
            )
        if action != "reject":
            # save_text validates includes and repository restrictions and keeps a backup.
            configfile.save_text(path, text)
            con.execute("UPDATE proposals SET after_text=? WHERE id=?", (text if action == "approve" else current, id))
            if action == "approve":
                con.execute("UPDATE proposals SET after_hash=? WHERE id=?", (config_hash(path), id))
                if touched is not None:
                    touched["after_digest"] = Snapshot(path).digest(touched["scope"], touched["keys"])
                    con.execute("UPDATE proposals SET touched=? WHERE id=?", (json.dumps(touched), id))
        con.execute("UPDATE proposals SET status=?, changed=? WHERE id=?", (new_status, time.time(), id))
        if action != "reject" and row["kind"] in LIST_KINDS:
            con.execute("DELETE FROM monitor_states WHERE target=?", (row["target"],))
        con.commit()
    # A stdio App lives across calls. Apply the approved local settings immediately there too.
    current_config = configfile.validate(configfile.load_raw(path), source=str(path), base_dir=path.parent)
    _apply(app, _updates(app, current_config, strict=False))
    return {"id": id, "status": new_status}


async def _verify_sources(
    app: App, gl: Graylog, sources: Any, evidence: list[dict[str, Any]] | None, range: str
) -> tuple[tuple[Workload, ...], list[dict[str, Any]], Any]:
    """The sources of a proposal, each checked against the logs of the window, and that window.

    A source sent exactly as it is approved, linking only to such sources, does not hold the proposal back when it no
    longer validates (its logs stopped, say): it is carried over as ``unverified``, so one stale source cannot block a
    change to another."""
    workloads = parse_workloads(restore_masked(app.redactor, gl.cfg.workloads, sources))
    if workloads and (not evidence or len(evidence) != len(workloads)):
        raise ToolInputError("give per-source evidence (coverage and samples) for every proposed source")
    if broken := broken_monitors(gl.cfg.monitors, gl.cfg.workloads, workloads):
        raise ToolInputError(
            f"these sources would stop approved monitors working: {'; '.join(broken)}. Keep the source name and its "
            "fields, or remove the monitors first with configure(action='propose_monitor', operation=..., rules=[])"
        )
    s = await open_scope(app, gl.cfg.name, "*", None, range, None, None)
    by_name = {w.name: w for w in workloads}
    kept = {w.name for w in gl.cfg.workloads if by_name.get(w.name) == w}
    verified: list[dict[str, Any]] = []
    async with gate(gl):
        for w in workloads:
            try:
                found = await validate_source(s, w)
                if w.links:
                    found["link_matches"] = await validate_links(s, w, by_name)
            except (ToolInputError, GraylogError) as exc:
                if w.name not in kept or any(link.to not in kept for link in w.links):
                    raise
                found = {
                    "source": workload_dict(w),
                    "status": "unverified",
                    "note": f"kept as it is approved; it could not be checked: {exc}",
                }
            verified.append(found)
    return workloads, verified, s.tr.display(gl.cfg.tz)


async def configure(
    app: App,
    action: str = "status",
    instance: str | None = None,
    sources: list[dict[str, Any]] | None = None,
    operation: str = "",
    source: str = "",
    rules: list[str] | None = None,
    window: str = "10m",
    baseline: str = "1d",
    evidence: list[dict[str, Any]] | None = None,
    steps: list[dict[str, Any]] | None = None,
    id: str = "",
    range: str = "24h",
    settings: dict[str, Any] | None = None,
    scope: str = "instance",
) -> dict[str, Any]:
    from graylog_mcp import field_settings

    refresh(app)
    gl = app.gl(instance)
    if action == "check":
        result = await check(app, gl.cfg.name, range)
        async with gate(gl):
            result["fields"] = await field_settings.upkeep(app, gl, range)
        result["ok"] = result["ok"] and all(f["state"] in ("ok", "unchecked") for f in result["fields"])
    elif action == "status":
        result = status(app, gl.cfg.name)
        for proposal in result["proposals"]:
            if proposal["status"] != "pending":
                del proposal["steps"]  # the admin page's record; they would crowd older history out of the answer
    elif action == "detect_fields":
        result = await field_settings.detect_fields(app, gl, range)
    elif action == "propose_fields":
        result = await field_settings.propose_fields(app, gl, settings, scope, evidence, steps, range)
    elif action in ("approve", "reject", "undo"):
        if not id:
            raise ToolInputError(f"{action} requires id")
        result = decide(app, gl.cfg.name, id, action)
    elif action in ("propose_operations", "propose_monitor"):
        before = config_path(app).read_text(encoding="utf-8")
        done = clean_steps(app, steps)
        if action == "propose_operations":
            try:
                workloads, verified, window = await _verify_sources(app, gl, sources, evidence, range)
            except (ConfigError, ToolInputError, GraylogError) as exc:
                # Values restored from the approved list were never shown to the caller: an error must not quote them.
                raise ToolInputError(app.redactor.text(str(exc))) from None
            result = propose(
                app,
                gl.cfg.name,
                "workloads",
                [workload_dict(w) for w in workloads],
                {"author_evidence": evidence, "validation": verified, "range": window},
                before,
                steps=done,
            )
        else:
            if rules == []:
                remaining = [m for m in gl.cfg.monitors if m.operation != operation]
                if len(remaining) == len(gl.cfg.monitors):
                    raise ToolInputError("no approved monitor for this operation")
                result = propose(
                    app,
                    gl.cfg.name,
                    "monitors",
                    [monitor_dict(m) for m in remaining],
                    evidence or [],
                    before,
                    steps=done,
                )
                return bounded(app, result)
            incoming = parse_monitors(
                [{"operation": operation, "rules": rules, "for": window or "10m", "baseline": baseline or "1d"}]
            )[0]
            from graylog_mcp.monitors import resolve_operation

            s = await open_scope(app, gl.cfg.name, "*", None, range, None, None)
            async with gate(gl):
                matched, _query = await resolve_operation(s, incoming.operation, source)
                if not await gl.count(_query, s.tr, s.streams):
                    raise ToolInputError("operation has no matching messages in the validation window")
            roles = matched.fields
            from graylog_mcp.config import parse_monitor_rule

            for rule in incoming.rules:
                kind, _ = parse_monitor_rule(rule)
                if kind == "p95" and "latency" not in roles:
                    raise ToolInputError("p95 needs a latency field on the operation source")
                if kind == "new_code" and "status" not in roles:
                    raise ToolInputError("the new error code rule needs a status field on the operation source")
                if kind == "err" and not errors(matched):
                    raise ToolInputError("err needs status, ok or a failure query on the operation source")
            incoming = replace(incoming, source=matched.name)
            monitors = [m for m in gl.cfg.monitors if m.operation != incoming.operation] + [incoming]
            result = propose(
                app, gl.cfg.name, "monitors", [monitor_dict(m) for m in monitors], evidence or [], before, steps=done
            )
    else:
        raise ToolInputError(
            "action must be status, check, detect_fields, propose_fields, propose_operations, propose_monitor, "
            "approve, reject or undo"
        )
    return bounded(app, result)


def bounded(app: App, result: dict[str, Any]) -> dict[str, Any]:
    clean = app.redactor.value(result)
    for key in ("id", "status", "instance", "kind"):
        if key in result:
            clean[key] = result[key]
    for original, proposal in zip(result.get("proposals", []), clean.get("proposals", []), strict=True):
        proposal["id"] = original["id"]
    # Keep lists bounded using the same budget as the read tools.
    budget = app.budget()
    out = {k: v for k, v in clean.items() if not isinstance(v, list | dict)}
    budget.take(out)
    for key, value in clean.items():
        if isinstance(value, list):
            out[key] = budget.fit(value)
        elif isinstance(value, dict) and budget.take(value):
            out[key] = value
    out["truncated"] = budget.truncated
    return out
