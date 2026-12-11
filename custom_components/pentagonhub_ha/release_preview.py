"""Read-only planning and state comparison for a versioned Live deployment."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path

from .managed_configuration import managed_file_hash
from .managed_paths import is_managed_path, safe_config_path

_ACTIONS = ("add", "update", "delete", "unchanged", "preserve")
_REPORT_BYTES = 64 * 1024


def plan_release(
    config_dir: Path,
    current_release: str | None,
    previous_files: dict,
    next_files: dict,
    artifact_hash: str,
    current_paths,
    *,
    activation: bool = False,
    reload_baseline: dict[str, str] | None = None,
    preserved_reload_inputs: dict[str, str] | None = None,
) -> dict:
    """Describe candidate changes and bind them to the observed config."""
    baseline_paths = set(reload_baseline or {}) if activation else set()
    paths = sorted(set(previous_files) | set(next_files) | set(current_paths) | baseline_paths)
    observed = []
    rows = []
    conflict_count = 0
    has_matching_drift = False
    blocking_drift = []
    counts = dict.fromkeys(_ACTIONS, 0)

    for path in paths:
        if activation and not is_managed_path(path):
            raise ValueError(f"Activation path is not managed: {path}")
        current_hash = managed_file_hash(path, safe_config_path(config_dir, path))
        past_hash = previous_files.get(path, {}).get("sha256")
        next_hash = next_files.get(path, {}).get("sha256")
        observed.append((path, past_hash, current_hash, next_hash))
        if path in next_files:
            action = "add" if current_hash is None else "unchanged" if current_hash == next_hash else "update"
        elif path in previous_files:
            action = "delete" if current_hash is not None else "unchanged"
        else:
            action = "preserve"

        if preserved_reload_inputs is not None and action == "preserve" and current_hash and may_affect_reload(path):
            preserved_reload_inputs[path] = current_hash

        if (
            activation and reload_baseline is not None and action == "preserve"
            and may_affect_reload(path) and reload_baseline.get(path) != current_hash
        ):
            blocking_drift.append(path)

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
    binding = [current_release, artifact_hash, observed]
    if activation:
        baseline = sorted(reload_baseline.items()) if reload_baseline is not None else None
        binding.append(["activation-v1", baseline, blocking_drift])
    fingerprint = sha256(json.dumps(binding, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()

    rows.sort(key=lambda row: (not row["conflict"], _ACTIONS.index(row["action"]), row["path"]))
    visible = []
    budget = _REPORT_BYTES
    for row in rows:
        budget -= len(json.dumps(row, ensure_ascii=True)) + 1
        if budget < 0:
            break
        visible.append(row)
    report = {
        "fingerprint": fingerprint,
        "current_release": current_release,
        "drift": drift,
        "files": visible,
        "counts": counts,
        "conflict_count": conflict_count,
        "truncated": len(visible) != len(rows),
    }
    if activation:
        report["activation"] = {
            "blocking_drift": blocking_drift[:20],
            "blocking_drift_count": len(blocking_drift),
            "reload_baseline_available": reload_baseline is not None,
        }
    return report


def require_matching_preview(expected: str, actual: dict) -> None:
    if expected != actual["fingerprint"]:
        raise ValueError("Live configuration changed since preview. Run Preview Deploy again.")


def may_affect_reload(path: str) -> bool:
    # A managed YAML file can be referenced by an include regardless of its name.
    return path.lower().endswith((".yaml", ".yml"))
