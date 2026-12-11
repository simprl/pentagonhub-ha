"""Write-ahead file transaction for an activation-enabled Live release."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
from stat import S_IMODE
from tempfile import NamedTemporaryFile
from typing import Any
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from .managed_configuration import managed_file_hash
from .managed_paths import is_managed_path, iter_managed_files, safe_config_path
from .release_preview import may_affect_reload, require_matching_preview


STATE_PATH = ".pentagonhub_ha/state.json"
SOURCE_PATH = ".pentagonhub_ha/managed-source/configuration.yaml"
RUNTIME_PATH = ".pentagonhub_ha/managed_runtime.json"
SOURCE_INDEX_PATH = ".pentagonhub_ha/managed-source/index.json"
_OPERATION_ROOT = ".pentagonhub_ha/activation-operations"
_STATUSES = {"pending", "applying", "applied", "restoring", "restored"}


@dataclass(slots=True)
class PreparedActivationFiles:
    config_dir: Path
    operation_id: str
    target_id: str
    writes: dict[str, bytes | None]
    recheck_preview: Callable[[], dict]
    activation_plan: dict[str, Any]

    def apply(self) -> dict[str, Any]:
        """Start the prepared write set once. Interrupted writes can only be recovered."""
        journal = _load_journal(self.config_dir, self.operation_id, self.target_id)
        if journal["file_phase"] != "prepared":
            raise ValueError("Activation file application cannot be replayed")
        require_matching_preview(journal["preview_fingerprint"], self.recheck_preview())
        _read_backup(self.config_dir, journal)
        if set(self.writes) != set(journal["files"]):
            raise ValueError("Activation candidate does not match the journal")
        for name, item in journal["files"].items():
            if item["status"] != "pending" or _digest(self.writes[name]) != item["after"]:
                raise ValueError("Activation candidate does not match the journal")
            _require_hash(self.config_dir, name, {item["before"]})
        _verify_guards(self.config_dir, journal)

        journal["file_phase"] = "applying"
        _save_journal(self.config_dir, journal)
        for name in _write_order(journal):
            if name == STATE_PATH:
                _verify_guards(self.config_dir, journal)
                _verify_managed_result(self.config_dir, journal)
            item = journal["files"][name]
            item["status"] = "applying"
            _save_journal(self.config_dir, journal)
            _require_hash(self.config_dir, name, {item["before"]})
            _mutate_file(safe_config_path(self.config_dir, name), self.writes[name])
            _require_hash(self.config_dir, name, {item["after"]})
            item["status"] = "applied"
            _save_journal(self.config_dir, journal)

        _verify_guards(self.config_dir, journal)
        for name, item in journal["files"].items():
            _require_hash(self.config_dir, name, {item["after"]})
        _verify_managed_result(self.config_dir, journal)
        journal["file_phase"] = "applied"
        _save_journal(self.config_dir, journal)
        return _result(journal, "applied")

    def observe(self) -> dict[str, Any]:
        return observe_activation_files(self.config_dir, self.operation_id, self.target_id)

    def verify_preserved_reload_inputs(self) -> None:
        verify_preserved_reload_inputs(self.config_dir, self.operation_id, self.target_id)


def prepare_activation_files(
    config_dir: Path,
    operation_id: str,
    target_id: str,
    artifact_sha256: str,
    preview_fingerprint: str,
    originals: dict[str, bytes | None],
    writes: dict[str, bytes | None],
    expected_managed: dict[str, str | None],
    guards: dict[str, str | None],
    recheck_preview: Callable[[], dict],
    activation_plan: dict[str, Any],
    preserved_reload_inputs: dict[str, str],
) -> PreparedActivationFiles:
    """Persist the before-image and intended hashes before permitting any writes."""
    require_matching_preview(preview_fingerprint, recheck_preview())
    if set(originals) != set(writes) or not target_id or not _is_hash(artifact_sha256):
        raise ValueError("Invalid activation file transaction")
    if not set(guards) <= {RUNTIME_PATH, SOURCE_INDEX_PATH} or len(preserved_reload_inputs) > 4096:
        raise ValueError("Invalid activation file guards")

    files = {}
    for name, content in originals.items():
        _validate_file_path(name)
        before, after = _digest(content), _digest(writes[name])
        _require_hash(config_dir, name, {before})
        if before != after:
            files[name] = {"before": before, "after": after, "status": "pending"}
    for name, expected in guards.items():
        _require_hash(config_dir, name, {expected})
    writes = {name: writes[name] for name in files}

    location = _operation_location(config_dir, operation_id)
    _ensure_directory(location.parent)
    location.mkdir(exist_ok=False)
    _sync_directory(location.parent)
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as backup:
        for name in files:
            if originals[name] is not None:
                backup.writestr(name, originals[name])
    backup_bytes = buffer.getvalue()
    _mutate_file(location / "backup.zip", backup_bytes)
    journal = {
        "schema_version": 1, "operation_id": operation_id, "target_id": target_id,
        "artifact_sha256": artifact_sha256, "preview_fingerprint": preview_fingerprint,
        "backup_sha256": _digest(backup_bytes), "file_phase": "prepared", "files": files,
        "expected_managed": expected_managed, "guards": guards, "preserved_reload_inputs": preserved_reload_inputs,
    }
    _save_journal(config_dir, journal)
    return PreparedActivationFiles(config_dir, operation_id, target_id, writes, recheck_preview, activation_plan)


def restore_activation_files(config_dir: Path, operation_id: str, target_id: str) -> dict[str, Any]:
    """Recover exactly the touched paths, refusing later edits before any restore write."""
    journal = _load_journal(config_dir, operation_id, target_id)
    originals = _read_backup(config_dir, journal)
    _verify_guards(config_dir, journal)
    for name, item in journal["files"].items():
        _require_hash(config_dir, name, _allowed_hashes(item))

    journal["file_phase"] = "restoring"
    _save_journal(config_dir, journal)
    for name in _write_order(journal):
        item = journal["files"][name]
        observed = _require_hash(config_dir, name, _allowed_hashes(item))
        if observed != item["before"]:
            item["status"] = "restoring"
            _save_journal(config_dir, journal)
            _require_hash(config_dir, name, {observed})
            _mutate_file(safe_config_path(config_dir, name), originals[name])
            _require_hash(config_dir, name, {item["before"]})
        item["status"] = "restored"
        _save_journal(config_dir, journal)

    for name, item in journal["files"].items():
        _require_hash(config_dir, name, {item["before"]})
    _verify_guards(config_dir, journal)
    journal["file_phase"] = "restored"
    _save_journal(config_dir, journal)
    return _result(journal, "restored")


def verify_preserved_reload_inputs(config_dir: Path, operation_id: str, target_id: str) -> None:
    journal = _load_journal(config_dir, operation_id, target_id)
    untouched = journal.get("preserved_reload_inputs")
    if not isinstance(untouched, dict) or len(untouched) > 4096:
        raise ValueError("The activation journal has no verified preserved reload inputs")
    observed = {}
    for name, _ in iter_managed_files(config_dir):
        if name not in journal["expected_managed"] and may_affect_reload(name):
            observed[name] = managed_file_hash(name, safe_config_path(config_dir, name))
            if len(observed) > len(untouched):
                break
    if observed != untouched:
        raise ValueError("Preserved managed YAML changed since the reviewed activation")


def observe_activation_files(config_dir: Path, operation_id: str, target_id: str) -> dict[str, Any]:
    journal = _load_journal(config_dir, operation_id, target_id)
    try:
        _verify_guards(config_dir, journal)
        observations = {
            _require_hash(config_dir, name, _allowed_hashes(item)) == item["after"]
            for name, item in journal["files"].items()
        }
        if observations == {True} or journal["file_phase"] == "applied":
            _verify_managed_result(config_dir, journal)
    except (OSError, ValueError):
        return _result(journal, "unknown")
    if observations == {True} or (not observations and journal["file_phase"] == "applied"):
        status = "applied"
    elif True in observations:
        status = "partial"
    elif journal["file_phase"] == "restored":
        status = "restored"
    else:
        status = "unchanged"
    return _result(journal, status)


def _allowed_hashes(item: dict) -> set[str | None]:
    if item["status"] in {"applying", "restoring"}:
        return {item["before"], item["after"]}
    return {item["after"] if item["status"] == "applied" else item["before"]}


def _operation_location(config_dir: Path, operation_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", operation_id):
        raise ValueError("Invalid activation operation ID")
    return safe_config_path(config_dir, f"{_OPERATION_ROOT}/{operation_id}", directory=True)


def _load_journal(config_dir: Path, operation_id: str, target_id: str) -> dict:
    location = _operation_location(config_dir, operation_id)
    path = safe_config_path(location, "journal.json")
    try:
        journal = json.loads(path.read_bytes())
    except (OSError, ValueError) as error:
        raise ValueError("Activation journal is missing or corrupt") from error
    if not isinstance(journal, dict) or journal.get("operation_id") != operation_id or journal.get("target_id") != target_id:
        raise ValueError("Activation journal does not match the operation and target")
    if (
        journal.get("schema_version") != 1
        or journal.get("file_phase") not in ("prepared", "applying", "applied", "restoring", "restored")
        or any(not _is_hash(journal.get(key)) for key in ("artifact_sha256", "backup_sha256", "preview_fingerprint"))
        or any(not isinstance(journal.get(key), dict) for key in ("files", "expected_managed", "guards"))
    ):
        raise ValueError("Activation journal is invalid")
    for name, item in journal["files"].items():
        _validate_file_path(name)
        if (
            not isinstance(item, dict) or set(item) != {"before", "after", "status"}
            or item["status"] not in _STATUSES or item["before"] == item["after"]
            or any(item[key] is not None and not _is_hash(item[key]) for key in ("before", "after"))
        ):
            raise ValueError("Activation journal has an invalid file entry")
    for name, digest in journal["expected_managed"].items():
        if not _is_release_path(name) or (digest is not None and not _is_hash(digest)):
            raise ValueError("Activation journal has an invalid manifest entry")
    for name, digest in journal["guards"].items():
        if name not in {RUNTIME_PATH, SOURCE_INDEX_PATH} or (digest is not None and not _is_hash(digest)):
            raise ValueError("Activation journal has an invalid guard")
    return journal


def _save_journal(config_dir: Path, journal: dict) -> None:
    location = _operation_location(config_dir, journal["operation_id"])
    _mutate_file(safe_config_path(location, "journal.json"), json.dumps(journal, sort_keys=True).encode())


def _read_backup(config_dir: Path, journal: dict) -> dict[str, bytes | None]:
    location = _operation_location(config_dir, journal["operation_id"])
    try:
        raw = safe_config_path(location, "backup.zip").read_bytes()
        if _digest(raw) != journal["backup_sha256"]:
            raise ValueError("Activation backup digest mismatch")
        originals = {}
        with ZipFile(BytesIO(raw)) as backup:
            expected = {name for name, item in journal["files"].items() if item["before"] is not None}
            names = backup.namelist()
            if len(names) != len(expected) or set(names) != expected:
                raise ValueError("Activation backup file list mismatch")
            for name, item in journal["files"].items():
                content = backup.read(name) if name in expected else None
                if _digest(content) != item["before"]:
                    raise ValueError("Activation backup file digest mismatch")
                originals[name] = content
        return originals
    except (BadZipFile, OSError, ValueError) as error:
        raise ValueError("Activation backup is missing or corrupt") from error


def _verify_guards(config_dir: Path, journal: dict) -> None:
    for name, digest in journal["guards"].items():
        _require_hash(config_dir, name, {digest})


def _verify_managed_result(config_dir: Path, journal: dict) -> None:
    for name, expected in journal["expected_managed"].items():
        if managed_file_hash(name, safe_config_path(config_dir, name)) != expected:
            raise ValueError(f"Applied activation manifest does not match: {name}")


def _validate_file_path(name: str) -> None:
    if name not in {STATE_PATH, SOURCE_PATH} and not _is_release_path(name):
        raise ValueError(f"Activation path is not managed: {name}")


def _is_release_path(name: str) -> bool:
    return not name.lower().startswith("config/") and is_managed_path(name)


def _write_order(journal: dict) -> list[str]:
    return sorted(journal["files"], key=lambda name: (name == STATE_PATH, name))


def _result(journal: dict, status: str) -> dict[str, str]:
    return {
        "operation_id": journal["operation_id"],
        "backup_id": f"activation-{journal['operation_id']}",
        "file_status": status,
    }


def read_optional(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _require_hash(config_dir: Path, name: str, expected: set[str | None]) -> str | None:
    observed = _digest(read_optional(safe_config_path(config_dir, name)))
    if observed not in expected:
        raise ValueError(f"Activation file conflict: {name}")
    return observed


def _digest(content: bytes | None) -> str | None:
    return sha256(content).hexdigest() if content is not None else None


def _is_hash(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _mutate_file(path: Path, content: bytes | None) -> None:
    if content is None:
        path.unlink()
        _sync_directory(path.parent)
        return
    _ensure_directory(path.parent)
    mode = S_IMODE(path.stat().st_mode) if path.exists() else None
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".pentagonhub-", delete=False) as stream:
            temporary = Path(stream.name)
            if mode is not None:
                temporary.chmod(mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _ensure_directory(path: Path) -> None:
    if path.is_dir():
        return
    _ensure_directory(path.parent)
    path.mkdir(exist_ok=True)
    _sync_directory(path.parent)


def _sync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
