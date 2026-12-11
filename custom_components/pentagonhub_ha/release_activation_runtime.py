"""Execute the fixed Live activation sequence and retain an outbox across restarts."""

from __future__ import annotations

import asyncio
import json
import logging
from math import isfinite
from pathlib import Path
import re
from uuid import uuid4

from .managed_configuration import managed_file_hash
from .managed_paths import iter_managed_files, safe_config_path
from .release_activation_journal import (
    PreparedActivationFiles,
    STATE_PATH,
    _operation_location,
    _mutate_file as atomic_write,
    _sync_directory as sync_directory,
    observe_activation_files,
    read_optional,
    restore_activation_files,
    verify_preserved_reload_inputs,
)
from .release_activation_yaml import ActivationDeclarationsError, read_helper_declarations
from .release_preview import may_affect_reload


_LOGGER = logging.getLogger(__name__)
_RUNS = ".pentagonhub_ha/activation-runtime"
_BASELINE = f"{_RUNS}/verified-reload-inputs.json"
_HELPERS = ("input_number", "input_select", "input_boolean")
_RELOAD_ORDER = (*_HELPERS, "template", "automation")
_UNAVAILABLE = {"unknown", "unavailable"}
_BOOT_ID = uuid4().hex


class ActivationError(ValueError):
    """A bounded activation diagnostic safe to send to Core."""


async def async_run_activation(hass, prepared: PreparedActivationFiles, *, progress=None, initialize=True) -> dict:
    """Apply the journaled files and activate the plan from the verified archive."""
    plan = prepared.activation_plan
    domains = [domain for domain in _RELOAD_ORDER if domain in plan["reload"]]
    run = _Run(prepared.config_dir, prepared.operation_id, prepared.target_id, prepared.operation_id, domains, "activate")
    await _file_job(hass, run.start)
    unsubscribe = None

    def verify_reload_inputs():
        if prepared.observe()["file_status"] != "applied":
            raise ActivationError("Managed files no longer match the activation release")
        prepared.verify_preserved_reload_inputs()

    try:
        await _step(hass, run, "preflight", progress)
        _require_reload_services(hass, domains)
        pending = await _preflight_helpers(hass, prepared, plan.get("initialize", []) if initialize else [], run)
        first_states = {}
        if pending:
            unsubscribe = _track_first_states(hass, list(pending), first_states)

        await _step(hass, run, "apply_files", progress)
        await _file_job(hass, prepared.apply)
        await _file_job(hass, prepared.verify_preserved_reload_inputs)
        reload_inputs = await _file_job(hass, _reload_inventory, prepared.config_dir)
        await _step(hass, run, "validate_yaml", progress)
        await _check_yaml(hass)
        if first_states or any(hass.states.get(entity_id) is not None for entity_id in pending):
            raise ActivationError("An initialization helper appeared before its reload")

        for domain in domains:
            if domain in _HELPERS:
                await _reload(hass, run, domain, progress, verify_reload_inputs)
        if pending:
            await _step(hass, run, "initialize_helpers", progress)
        for entity_id, value in pending.items():
            state = await _wait_for_state(hass, entity_id, lambda s: s.state not in _UNAVAILABLE)
            if state is not first_states.get(entity_id):
                raise ActivationError(f"Initialization helper changed after reload: {entity_id}")
            _check_loaded_helper(hass, entity_id, state)
            service, data = _helper_action(entity_id, value, state)
            domain = entity_id.split(".", 1)[0]
            run.record["helpers"][entity_id] = "intent"
            run.record["in_flight"] = True
            await _file_job(hass, run.save)
            if hass.states.get(entity_id) is not state:
                run.record["helpers"][entity_id] = "conflict"
                run.record["in_flight"] = False
                raise ActivationError(f"Initialization helper changed before its write: {entity_id}")
            await _call(hass, domain, service, data)
            await _wait_for_state(hass, entity_id, lambda s: _initial_value_matches(s.state, value))
            run.record["helpers"][entity_id] = "initialized"
            run.record["in_flight"] = False
            await _file_job(hass, run.save)

        for domain in domains:
            if domain not in _HELPERS:
                await _reload(hass, run, domain, progress, verify_reload_inputs)
        await _step(hass, run, "postflight", progress)
        async with asyncio.timeout(20):
            for check in plan.get("checks", []):
                entity_id = check["entity_id"]
                await _wait_for_state(hass, entity_id, lambda s: "state" not in check or s.state == check["state"])
                run.record["checks"].append(entity_id)
            for entity_id, value in pending.items():
                await _wait_for_state(hass, entity_id, lambda s: _initial_value_matches(s.state, value))
        await _file_job(hass, verify_reload_inputs)
        await _file_job(hass, _save_verified_baseline, prepared.config_dir, prepared.target_id, reload_inputs)
        return await _finish(hass, run, "succeeded", "verified")
    except Exception as error:
        return await _finish(hass, run, "failed", _runtime_status(run.record), _diagnostic(run, error))
    finally:
        if unsubscribe is not None:
            unsubscribe()


async def async_run_recovery(hass, config_dir: Path, operation_id: str, target_id: str, command_id: str, *, progress=None) -> dict:
    """Explicit recovery only; restore the before-image and never initialize helpers."""
    original = await _file_job(hass, _read_run, config_dir, target_id, operation_id)
    if original is None or original["kind"] != "activate" or original["operation_id"] != operation_id:
        raise ActivationError("Activation recovery has no matching runtime journal")
    if original["outcome"] not in {"failed", "interrupted"}:
        raise ActivationError("Only a failed or interrupted activation can be recovered")
    restart_may_have_loaded_files = original["boot_id"] != _BOOT_ID and original["report"]["file_status"] != "unchanged"
    domains = original["domains"] if original["runtime_attempted"] or restart_may_have_loaded_files else []
    run = _Run(config_dir, operation_id, target_id, command_id, domains, "recover")
    # The old runtime may still contain changes from the failed operation.
    run.record["runtime_attempted"] = bool(domains)
    await _file_job(hass, run.start)

    def verify_restored_inputs():
        if observe_activation_files(config_dir, operation_id, target_id)["file_status"] != "restored":
            raise ActivationError("Managed files changed during activation recovery")
        verify_preserved_reload_inputs(config_dir, operation_id, target_id)

    try:
        await _step(hass, run, "restore_files", progress)
        _require_reload_services(hass, domains)
        if domains:
            await _file_job(hass, verify_preserved_reload_inputs, config_dir, operation_id, target_id)
        await _file_job(hass, restore_activation_files, config_dir, operation_id, target_id)
        await _step(hass, run, "validate_restored_yaml", progress)
        await _check_yaml(hass)
        for domain in domains:
            await _reload(hass, run, domain, progress, verify_restored_inputs)
        if (await _file_job(hass, observe_activation_files, config_dir, operation_id, target_id))["file_status"] != "restored":
            raise ActivationError("Managed files changed during activation recovery")
        return await _finish(hass, run, "succeeded", "unknown" if domains else "not_attempted")
    except Exception as error:
        return await _finish(hass, run, "failed", _runtime_status(run.record), _diagnostic(run, error))


async def async_reconcile_reports(hass, config_dir: Path, target_id: str) -> list[dict]:
    """Finalize interrupted operations or return their already persisted terminal reports."""
    return await _file_job(hass, _reconcile_reports, config_dir, target_id)


async def async_acknowledge_report(hass, config_dir: Path, target_id: str, command_id: str) -> None:
    await _file_job(hass, _acknowledge_report, config_dir, target_id, command_id)


def activation_readiness(hass, plan):
    try:
        _require_reload_services(hass, plan["reload"])
    except ActivationError as error:
        return str(error)
    return None


def read_verified_baseline(config_dir, target_id):
    raw = read_optional(safe_config_path(config_dir, _BASELINE))
    if raw is None:
        return None
    record = json.loads(raw)
    if record["target_id"] != target_id:
        return None
    return record["files"]


def _reload_inventory(config_dir):
    inventory = {}
    for name, _path in iter_managed_files(config_dir):
        if may_affect_reload(name):
            if len(inventory) >= 4096:
                raise ActivationError("Too many managed reload inputs to verify")
            value = managed_file_hash(name, safe_config_path(config_dir, name))
            if value is None:
                raise ActivationError("Managed reload inputs changed while verifying their hashes")
            inventory[name] = value
    return inventory


def _save_verified_baseline(config_dir, target_id, expected):
    if _reload_inventory(config_dir) != expected:
        raise ActivationError("Managed reload inputs changed during HA activation")
    atomic_write(safe_config_path(config_dir, _BASELINE), json.dumps({"target_id": target_id, "files": expected}).encode())


async def async_record_unstarted(hass, config_dir, operation_id, target_id, command_id, *, recovery=False, error=None):
    return await _file_job(hass, _record_unstarted, config_dir, operation_id, target_id, command_id, recovery, error)


def _record_unstarted(config_dir, operation_id, target_id, command_id, recovery, error):
    original = _read_run(config_dir, target_id, command_id)
    if original is not None:
        return
    run = _Run(config_dir, operation_id, target_id, command_id, [], "recover" if recovery else "activate")
    _finalize(config_dir, run.record, "failed" if error else "interrupted", "unknown" if recovery else "not_attempted",
              error or "HA lost the command before starting it; it was not replayed", unstarted=not recovery)


async def _preflight_helpers(hass, prepared, items, run) -> dict:
    if not items:
        return {}
    ids = {item["entity_id"] for item in items}
    before = await _file_job(hass, read_helper_declarations, prepared.config_dir, ids, {})
    after = await _file_job(hass, read_helper_declarations, prepared.config_dir, ids, prepared.writes)
    registry = _registry(hass)
    restored = _restored_ids(hass)
    pending = {}
    for item in items:
        entity_id, value = item["entity_id"], item["value"]
        domain, object_id = entity_id.split(".", 1)
        registered_id = registry.async_get_entity_id(domain, domain, object_id)
        current_entry = registry.async_get(entity_id)
        if entity_id not in after:
            raise ActivationError(f"Activation candidate has no managed declaration: {entity_id}")
        if registered_id not in (None, entity_id) or (current_entry is not None and registered_id != entity_id):
            raise ActivationError(f"Activation helper registry conflict: {entity_id}")
        if (entity_id in before or current_entry is not None or registered_id == entity_id or entity_id in restored
                or (domain, domain, object_id) in getattr(registry, "deleted_entities", {})
                or hass.states.get(entity_id) is not None):
            run.record["helpers"][entity_id] = "existing"
        else:
            pending[entity_id] = value
            run.record["helpers"][entity_id] = "pending"
            _require_service(hass, domain, _helper_service(domain, value))
    return pending


def _check_loaded_helper(hass, entity_id, state) -> None:
    domain, object_id = entity_id.split(".", 1)
    registry = _registry(hass)
    if (registry.async_get_entity_id(domain, domain, object_id) != entity_id
            or state.attributes.get("editable") is not False):
        raise ActivationError(f"New helper is not the expected YAML entity: {entity_id}")


def _helper_service(domain, value) -> str:
    if domain == "input_number":
        return "set_value"
    if domain == "input_select":
        return "select_option"
    if domain == "input_boolean":
        return "turn_on" if value else "turn_off"
    raise ActivationError("Invalid activation helper domain")


def _helper_action(entity_id, value, state):
    domain = entity_id.split(".", 1)[0]
    attributes = state.attributes
    data = {"entity_id": entity_id}
    if domain == "input_number":
        minimum, maximum = attributes.get("min"), attributes.get("max")
        if not all(type(n) in (int, float) and isfinite(n) for n in (minimum, maximum)) or not minimum <= value <= maximum:
            raise ActivationError(f"Activation helper value is outside its loaded range: {entity_id}")
        data["value"] = value
    elif domain == "input_select":
        options = attributes.get("options")
        if not isinstance(options, (list, tuple)) or value not in options:
            raise ActivationError(f"Activation helper option is not declared: {entity_id}")
        data["option"] = value
    return _helper_service(domain, value), data


def _initial_value_matches(state, value):
    if isinstance(value, bool):
        return state == ("on" if value else "off")
    if isinstance(value, str):
        return state == value
    try:
        return float(state) == value
    except (TypeError, ValueError):
        return False


async def _wait_for_state(hass, entity_id, matches):
    try:
        async with asyncio.timeout(8):
            while True:
                state = hass.states.get(entity_id)
                if state is not None and not state.attributes.get("restored") and matches(state):
                    return state
                await asyncio.sleep(0.05)
    except TimeoutError as error:
        raise ActivationError(f"Activation state check did not pass: {entity_id}") from error


def _registry(hass):
    from homeassistant.helpers import entity_registry

    return entity_registry.async_get(hass)


def _restored_ids(hass):
    from homeassistant.helpers import restore_state

    return restore_state.async_get(hass).last_states


def _track_first_states(hass, entity_ids, first_states):
    from homeassistant.core import callback
    from homeassistant.helpers.event import async_track_state_change_event

    @callback
    def store(event):
        state = event.data["new_state"]
        if state is not None and not state.attributes.get("restored") and state.state not in _UNAVAILABLE:
            first_states.setdefault(event.data["entity_id"], state)

    return async_track_state_change_event(hass, entity_ids, store)


async def _validate_config(hass):
    from homeassistant.config import async_check_ha_config_file

    return await async_check_ha_config_file(hass)


async def _check_yaml(hass):
    async with asyncio.timeout(45):
        if await _validate_config(hass):
            raise ActivationError("Home Assistant configuration validation failed; see the HA log")


def _require_reload_services(hass, domains):
    for domain in domains:
        if domain not in _RELOAD_ORDER:
            raise ActivationError("Invalid activation reload domain")
        _require_service(hass, domain, "reload")


def _require_service(hass, domain, service):
    if not hass.services.has_service(domain, service):
        raise ActivationError(f"Required Home Assistant service is unavailable: {domain}.{service}")


async def _call(hass, domain, service, data=None):
    _require_service(hass, domain, service)
    async with asyncio.timeout(30):
        await hass.services.async_call(domain, service, data, blocking=True)


async def _reload(hass, run, domain, progress, verify_inputs):
    phase = f"reload_{domain}"
    await _step(hass, run, phase, progress)
    await _file_job(hass, verify_inputs)
    run.record["runtime_attempted"] = True
    run.record["in_flight"] = True
    await _file_job(hass, run.save)
    await _call(hass, domain, "reload")
    run.record["reloaded_domains"].append(domain)
    run.record["in_flight"] = False
    await _file_job(hass, run.save)


async def _step(hass, run, phase, progress):
    run.record["phase"] = phase
    await _file_job(hass, run.save)
    if progress is not None:
        await progress(phase)


async def _finish(hass, run, outcome, status, error=None):
    return await _file_job(hass, _finalize, run.config_dir, run.record, outcome, status, error)


def _diagnostic(run, error):
    if isinstance(error, (ActivationError, ActivationDeclarationsError)):
        return str(error)
    _LOGGER.warning("PentagonHub activation stopped in %s (%s)", run.record["phase"], type(error).__name__)
    return f"Activation failed during {run.record['phase']}; see the HA log"


def _runtime_status(record):
    if record["in_flight"]:
        return "unknown"
    return "partial" if record["runtime_attempted"] else "not_attempted"


async def _file_job(hass, function, *args):
    pending = hass.async_add_executor_job(function, *args)
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        # Keep the HA command lock until the in-flight atomic filesystem work stops.
        try:
            await asyncio.shield(pending)
        except Exception:
            pass
        raise


class _Run:
    def __init__(self, config_dir, operation_id, target_id, command_id, domains, kind):
        self.config_dir = config_dir
        self.record = {
            "schema_version": 1, "command_id": command_id, "operation_id": operation_id,
            "target_id": target_id, "kind": kind, "domains": domains, "outcome": "running",
            "boot_id": _BOOT_ID,
            "phase": "preflight", "runtime_attempted": False, "in_flight": False,
            "helpers": {}, "checks": [], "reloaded_domains": [],
        }

    def start(self):
        if _read_run(self.config_dir, self.record["target_id"], self.record["command_id"]) is not None:
            raise ActivationError("Activation command cannot be replayed")
        self.save()

    def save(self):
        _save_run(self.config_dir, self.record)


def _path(config_dir, command_id, status):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", command_id):
        raise ActivationError("Invalid activation command ID")
    return safe_config_path(config_dir, f"{_RUNS}/{command_id}.{status}.json")


def _read_run(config_dir, target_id, command_id):
    for status in ("pending", "reported"):
        raw = read_optional(_path(config_dir, command_id, status))
        if raw is not None:
            record = json.loads(raw)
            if (not isinstance(record, dict) or record.get("schema_version") != 1
                    or record.get("command_id") != command_id or record.get("target_id") != target_id):
                raise ActivationError("Activation report does not match the target or command")
            domains = record.get("domains")
            if (not isinstance(domains, list) or domains != [d for d in _RELOAD_ORDER if d in domains]
                    or record.get("kind") not in ("activate", "recover")
                    or record.get("outcome") not in ("running", "succeeded", "failed", "interrupted")):
                raise ActivationError("Invalid activation runtime record")
            return record
    return None


def _save_run(config_dir, record):
    atomic_write(_path(config_dir, record["command_id"], "pending"), json.dumps(record, sort_keys=True).encode())


def _finalize(config_dir, record, outcome, status, error, *, unstarted=False):
    try:
        files = observe_activation_files(config_dir, record["operation_id"], record["target_id"])
    except (ValueError, OSError) as err:
        no_prepared_transaction = (unstarted and isinstance(err.__cause__, FileNotFoundError)
                                   and not _operation_location(config_dir, record["operation_id"]).exists())
        files = {"operation_id": record["operation_id"], "file_status": "unchanged" if no_prepared_transaction else "unknown",
                 "backup_id": None}
    if files["file_status"] in {"applied", "restored"}:
        raw = read_optional(safe_config_path(config_dir, STATE_PATH))
        applied = json.loads(raw) if raw is not None else {}
        files["file_release"] = {"current": applied.get("current_release"), "previous": applied.get("previous_release"),
                                 "backup_id": applied.get("last_backup_id"), "managed_file_count": len(applied.get("files", {}))}
    if outcome == "succeeded" and files["file_status"] != ("applied" if record["kind"] == "activate" else "restored"):
        outcome, status, error = "failed", _runtime_status(record), "Managed files changed before the result was recorded"
    report = {
        **files, "command_id": record["command_id"], "phase": "complete" if outcome == "succeeded" else record["phase"],
        "runtime_status": status, "outcome": outcome, "helpers": {
            name: "uncertain" if result == "intent" else result for name, result in record["helpers"].items()
        }, "checks": record["checks"], "reloaded_domains": record["reloaded_domains"],
    }
    if error is not None:
        report["error"] = error
    record.update(outcome=outcome, report=report)
    _save_run(config_dir, record)
    return report


def _reconcile_reports(config_dir, target_id):
    directory = safe_config_path(config_dir, _RUNS, directory=True)
    reports = []
    for path in sorted(directory.glob("*.pending.json")):
        command_id = path.name.removesuffix(".pending.json")
        raw = read_optional(_path(config_dir, command_id, "pending"))
        record = json.loads(raw) if raw is not None else None
        if not isinstance(record, dict) or record.get("target_id") != target_id:
            continue
        record = _read_run(config_dir, target_id, command_id)
        if record["outcome"] == "running":
            # A new HA process can have loaded files before the coordinator reconnects.
            status = "unknown" if record["runtime_attempted"] or record["boot_id"] != _BOOT_ID else "not_attempted"
            _finalize(config_dir, record, "interrupted", status, "HA activation was interrupted; it was not replayed")
        reports.append(record["report"])
    return reports


def _acknowledge_report(config_dir, target_id, command_id):
    record = _read_run(config_dir, target_id, command_id)
    if record is None or record["outcome"] == "running":
        raise ActivationError("Only a terminal activation report can be acknowledged")
    pending = _path(config_dir, command_id, "pending")
    if pending.exists():
        pending.replace(_path(config_dir, command_id, "reported"))
        sync_directory(pending.parent)
