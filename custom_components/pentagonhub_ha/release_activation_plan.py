"""Validate activation metadata without invoking Home Assistant services."""

from math import isfinite
import re
from typing import Any

_RELOAD_DOMAINS = {"input_number", "input_select", "input_boolean", "template", "automation"}
_ENTITY_ID = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")


def parse_activation_plan(manifest: dict[str, Any]) -> dict[str, Any] | None:
    """Return validated v2 activation metadata; v1 must not contain a plan."""
    version = manifest.get("schema_version")
    if type(version) in (int, float) and version == 1:
        if "activation" in manifest:
            raise ValueError("Release activation is not allowed in manifest v1")
        return None
    if type(version) not in (int, float) or version != 2:
        raise ValueError("Release artifact manifest version is unsupported")

    plan = manifest.get("activation")
    if (
        not isinstance(plan, dict)
        or set(plan) - {"schema_version", "reload", "initialize", "checks"}
        or type(plan.get("schema_version")) not in (int, float)
        or plan["schema_version"] != 1
    ):
        raise ValueError("Invalid release activation plan")
    reload = plan.get("reload")
    if (
        not isinstance(reload, list) or not 1 <= len(reload) <= 5
        or any(not isinstance(domain, str) or domain not in _RELOAD_DOMAINS for domain in reload)
        or len(set(reload)) != len(reload)
    ):
        raise ValueError("Invalid release activation reload domains")

    for entry in _entries(plan, "initialize", {"entity_id", "value"}, 32):
        domain = entry["entity_id"].split(".", 1)[0]
        value = entry.get("value")
        if domain not in reload or not _valid_initial_value(domain, value):
            raise ValueError("Invalid release activation initial value")

    for entry in _entries(plan, "checks", {"entity_id", "state"}, 64):
        if "state" in entry and (
            not _valid_state(entry["state"])
            or (entry["entity_id"].startswith("automation.") and entry["state"] not in ("on", "off"))
        ):
            raise ValueError("Invalid release activation expected state")
    return plan


def _entries(plan: dict[str, Any], field: str, keys: set[str], limit: int) -> list[dict[str, Any]]:
    entries = plan.get(field, [])
    if not isinstance(entries, list) or len(entries) > limit:
        raise ValueError(f"Invalid release activation {field}")
    seen = set()
    for entry in entries:
        entity_id = entry.get("entity_id") if isinstance(entry, dict) else None
        if (
            not isinstance(entity_id, str) or len(entity_id) > 128 or not _ENTITY_ID.fullmatch(entity_id)
            or entity_id in seen or set(entry) - keys
        ):
            raise ValueError(f"Invalid release activation {field} entity")
        seen.add(entity_id)
    return entries


def _valid_initial_value(domain: str, value: Any) -> bool:
    if domain == "input_number" and type(value) in (int, float):
        try:
            return isfinite(value)
        except OverflowError:
            return False
    if domain == "input_select":
        return _valid_state(value)
    return domain == "input_boolean" and isinstance(value, bool)


def _valid_state(value: Any) -> bool:
    return isinstance(value, str) and len(value) <= 255
