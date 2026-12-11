"""Field settings through ``configure``: what each instance uses and where it comes from, detection as a starting
point, proposals checked against the logs, and upkeep of the approved ones. Writes only through a proposal."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from graylog_mcp.backends import Graylog
from graylog_mcp.config import ConfigError, InstanceConfig
from graylog_mcp.configuration import (
    clean_steps,
    config_path,
    propose,
    render_change,
    scope_instances,
)
from graylog_mcp.explorer import gate
from graylog_mcp.field_checks import FIELD_KEYS, check_settings, setting_value, verdict
from graylog_mcp.setup import configfile
from graylog_mcp.setup.detect import detect
from graylog_mcp.timerange import resolve_range
from graylog_mcp.tools import App, ToolInputError

UPKEEP_STATES = {"refused": "broken", "ready": "ok"}  # check reports an approved setting as broken/warning/ok


def _origin(raw: dict[str, Any], cfg: InstanceConfig, key: str) -> str:
    """The narrowest layer that writes the setting: instance, group, environment, global or default."""
    layers = [("instance", f"instance:{cfg.name}")]
    if cfg.group:
        layers.append(("group", f"group:{cfg.group}"))
    if cfg.environment:
        layers.append(("environment", f"env:{cfg.environment}"))
    layers.append(("global", "global"))
    return next((label for label, scope in layers if configfile.scope_value(raw, scope, key) is not None), "default")


def effective(app: App, cfg: InstanceConfig) -> dict[str, dict[str, Any]]:
    """Each field setting the instance uses and the layer it comes from ('loaded' without a config file)."""
    try:
        path = config_path(app)
        raw: dict[str, Any] | None = configfile.merged(configfile.load_raw(path), path.parent)
    except (ToolInputError, ConfigError):
        raw = None
    return {
        key: {"value": setting_value(cfg, key), "from": _origin(raw, cfg, key) if raw is not None else "loaded"}
        for key in FIELD_KEYS
    }


def _restore(app: App, key: str, value: Any, real: Any) -> Any:
    """A value read from status (masked there) and sent back unchanged keeps the real value. A mark that stands for
    nothing the instance uses is refused: written as it is, it would break the setting."""
    if isinstance(value, list):
        reals = real if isinstance(real, list) else []
        shown = {app.redactor.text(r): r for r in reals if isinstance(r, str)}
        return [_restore(app, key, v, shown.get(v, v)) if isinstance(v, str) else v for v in value]
    if not isinstance(value, str):
        return value
    if isinstance(real, str) and value == app.redactor.text(real):
        return real
    if app.redactor.masked(value):
        raise ToolInputError(
            f"{key} holds a masked value that stands for nothing this instance uses. Send it exactly as status "
            "shows it, or change it in the config file by hand"
        )
    return value


def _flat(suggested: dict[str, Any]) -> dict[str, Any]:
    """detect's suggestion with group_fields as group_fields.exception and group_fields.logger."""
    out = {k: v for k, v in suggested.items() if k != "group_fields"}
    out.update({f"group_fields.{k}": v for k, v in (suggested.get("group_fields") or {}).items()})
    return {k: v for k, v in out.items() if k in FIELD_KEYS}


def _with(cfg: InstanceConfig, settings: dict[str, Any]) -> InstanceConfig:
    """``cfg`` as it would be with these values set; for checking a suggestion that is not in any file."""
    changes: dict[str, Any] = {}
    groups = dict(cfg.group_fields)
    for key, value in settings.items():
        if key.startswith("group_fields."):
            groups[key.split(".", 1)[1]] = value
        else:
            changes[key] = tuple(value) if isinstance(value, list) else value
    return replace(cfg, group_fields=groups, **changes)


async def detect_fields(app: App, gl: Graylog, range: str) -> dict[str, Any]:
    """detect's suggestions, each checked as proposing it would be: the agent's starting point. Writes nothing."""
    result = await detect(app, gl, range)
    suggested = _flat(result.get("suggested") or {})
    if suggested:
        tr = resolve_range(range, None, None, gl.cfg.tz)
        checked = await check_settings(app, gl, _with(gl.cfg, suggested), list(suggested), tr, suggested)
        result["validation"] = [{**r, "status": verdict(r)} for r in checked]
    result["current"] = effective(app, gl.cfg)
    result["next"] = (
        "Starting points from field names only. Confirm each with describe, aggregate kind='top' and trace_request "
        "on a sample id, then configure(action='propose_fields', settings={only the keys to change}, evidence=..., "
        "steps=...)"
    )
    return result


async def propose_fields(
    app: App,
    gl: Graylog,
    settings: dict[str, Any] | None,
    scope: str,
    evidence: Any,
    steps: list[dict[str, Any]] | None,
    range: str,
) -> dict[str, Any]:
    """A pending proposal setting ``settings`` for the instance, or for every environment of its group.

    An empty value removes the setting at that scope so it is inherited. Each value is checked on every instance
    the scope covers, as that instance would use it; a problem refuses the proposal, warnings travel with it."""
    if not settings:
        raise ToolInputError("settings: give only the keys to change, e.g. {'service_fields': ['svc']}")
    if unknown := sorted(set(settings) - set(FIELD_KEYS)):
        raise ToolInputError(
            f"cannot propose {', '.join(unknown)}: only field settings ({', '.join(FIELD_KEYS)}). Connection, "
            "redaction, timezone and auth settings are changed in the config file or on the admin page"
        )
    if scope == "group":
        if not gl.cfg.group:
            raise ToolInputError(f"{gl.cfg.name} is not in a group; propose with scope='instance'")
        where = f"group:{gl.cfg.group}"
    elif scope == "instance":
        where = f"instance:{gl.cfg.name}"
    else:
        raise ToolInputError("scope must be instance or group")
    settings = {key: _restore(app, key, value, setting_value(gl.cfg, key)) for key, value in settings.items()}
    done = clean_steps(app, steps)
    path = config_path(app)
    before = path.read_text(encoding="utf-8")
    try:
        after = configfile.validate_text(render_change(path, before, where, "fields", settings), path.parent)
    except ConfigError as exc:
        raise ToolInputError(app.redactor.text(str(exc))) from None
    written = [key for key, value in settings.items() if value not in (None, "", [])]
    validation: list[dict[str, Any]] = []
    for cfg in scope_instances(after, where):
        target = app.instances.get(cfg.name)
        if target is None:
            validation.append({"instance": cfg.name, "unchecked": "not loaded by this server"})
            continue
        tr = resolve_range(range, None, None, target.cfg.tz)
        async with gate(target):
            checked = await check_settings(app, target, cfg, list(settings), tr, written)
        validation.append({"instance": cfg.name, "settings": [{**r, "status": verdict(r)} for r in checked]})
    refused = [
        f"{v['instance']}: {r['setting']}: {problem}"
        for v in validation
        for r in v.get("settings", [])
        for problem in r["problems"]
    ]
    if refused:
        raise ToolInputError(app.redactor.text("refused: " + "; ".join(refused)))
    return propose(
        app,
        gl.cfg.name,
        "fields",
        settings,
        {"author_evidence": evidence, "validation": validation, "range": range},
        before,
        steps=done,
        scope=where,
    )


async def upkeep(app: App, gl: Graylog, range: str) -> list[dict[str, Any]]:
    """The field settings the config writes for this instance (defaults left out), each checked as when it was
    proposed: ``broken`` when a field is gone, a latency field is no longer numeric or a query is refused;
    ``warning`` when coverage fell under 1% or a query matches nothing; else ``ok`` or ``unchecked``."""
    used = effective(app, gl.cfg)
    keys = [key for key, value in used.items() if value["from"] not in ("default", "loaded")]
    if not keys:
        return []
    tr = resolve_range(range, None, None, gl.cfg.tz)
    checked = await check_settings(app, gl, gl.cfg, keys, tr, keys, strict=False)
    out = []
    for result in checked:
        state = verdict(result)
        out.append({**result, "from": used[result["setting"]]["from"], "state": UPKEEP_STATES.get(state, state)})
    return out
