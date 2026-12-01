"""Read-only planning and state comparison for a versioned Live deployment."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path

from .managed_configuration import managed_file_hash

_ACTIONS = ("add", "update", "delete", "unchanged", "preserve")
_REPORT_BYTES = 64 * 1024


def plan_release(
    config_dir: Path,
    current_release: str | None,
    previous_files: dict,
    next_files: dict,
    artifact_hash: str,
    current_paths,
) -> dict:
    """Describe candidate changes and bind them to the observed config."""
    paths = sorted(set(previous_files) | set(next_files) | set(current_paths))
    observed = []
    rows = []
    conflict_count = 0
    has_matching_drift = False
    counts = dict.fromkeys(_ACTIONS, 0)

    for path in paths:
        current_hash = managed_file_hash(path, _safe_path(config_dir, path))
        past_hash = previous_files.get(path, {}).get("sha256")
        next_hash = next_files.get(path, {}).get("sha256")
        observed.append((path, past_hash, current_hash, next_hash))
        if path in next_files:
            action = "add" if current_hash is None else "unchanged" if current_hash == next_hash else "update"
        elif path in previous_files:
            action = "delete" if current_hash is not None else "unchanged"
        else:
            action = "preserve"

        if path in previous_files:
            live_edit = past_hash != current_hash
            conflict = live_edit and current_hash != next_hash
            has_matching_drift |= live_edit and not conflict
        else:
            conflict = path in next_files and current_hash is not None and current_hash != next_hash
            live_edit = conflict
        conflict_count += int(conflict)
        counts[action] += 1
        rows.append({"path": path, "action": action, "conflict": conflict, "live_edit": live_edit})

    drift = "clean"
    if conflict_count:
        drift = "conflicting" if current_release is not None or previous_files else "initial_unmanaged"
    elif has_matching_drift:
        drift = "matching_target"
    fingerprint = sha256(json.dumps(
        [current_release, artifact_hash, observed], ensure_ascii=True, separators=(",", ":"),
    ).encode()).hexdigest()

    rows.sort(key=lambda row: (not row["conflict"], _ACTIONS.index(row["action"]), row["path"]))
    visible = []
    budget = _REPORT_BYTES
    for row in rows:
        budget -= len(json.dumps(row, ensure_ascii=True)) + 1
        if budget < 0:
            break
        visible.append(row)
    return {
        "fingerprint": fingerprint,
        "current_release": current_release,
        "drift": drift,
        "files": visible,
        "counts": counts,
        "conflict_count": conflict_count,
        "truncated": len(visible) != len(rows),
    }


def require_matching_preview(expected: str, actual: dict) -> None:
    if expected != actual["fingerprint"]:
        raise ValueError("Live configuration changed since preview. Run Preview Deploy again.")


def _safe_path(config_dir: Path, relative: str) -> Path:
    parts = relative.split("/")
    if any(p in ("", ".", "..") or "\\" in p or ":" in p or "\0" in p for p in parts):
        raise ValueError("Invalid managed path in release preview")
    current = config_dir
    for index, part in enumerate(parts):
        current = current / part
        final = index == len(parts) - 1
        if current.is_symlink() or (current.exists() and not (current.is_file() if final else current.is_dir())):
            raise ValueError(f"Managed path is linked or blocked: {relative}")
    return current
