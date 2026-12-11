"""Managed configuration paths shared by release and file commands."""

from pathlib import Path


_ALLOWED_EXACT = {"configuration.yaml", "automations.yaml", "scripts.yaml", "scenes.yaml"}
_ALLOWED_DIRS = ("packages/", "includes/", "lovelace/", "themes/", "www/managed/")
_DENIED_EXACT = {"secrets.yaml", ".uuid", ".ha_version", "home-assistant.log"}
_DENIED_DIRS = (".storage/", ".cloud/", "deps/", "tts/", ".pentagonhub_ha/")


def is_managed_path(path: str) -> bool:
    normalized = path.replace("\\", "/").lstrip("/").lower().removeprefix("config/")
    if normalized in _DENIED_EXACT or normalized.startswith(_DENIED_DIRS):
        return False
    filename = normalized.rsplit("/", 1)[-1]
    if filename == "home-assistant.log" or filename.startswith("home-assistant.log."):
        return False
    if filename.endswith(".db") or ".db-" in filename:
        return False
    return normalized in _ALLOWED_EXACT or normalized.startswith(_ALLOWED_DIRS)


def iter_managed_files(config_dir: Path):
    for relative_path in sorted(_ALLOWED_EXACT):
        absolute_path = config_dir / relative_path
        if absolute_path.is_file() and not absolute_path.is_symlink():
            yield relative_path, absolute_path

    for prefix in _ALLOWED_DIRS:
        directory = config_dir / prefix
        if not directory.is_dir() or directory.is_symlink():
            continue
        for absolute_path in sorted(directory.rglob("*")):
            if not absolute_path.is_file() or absolute_path.is_symlink():
                continue
            relative_path = absolute_path.relative_to(config_dir).as_posix()
            if is_managed_path(relative_path):
                yield relative_path, absolute_path


def safe_config_path(config_dir: Path, relative: str, *, directory: bool = False) -> Path:
    parts = relative.split("/")
    if any(p in ("", ".", "..") or "\\" in p or ":" in p or "\0" in p for p in parts):
        raise ValueError("Invalid managed path")
    current = config_dir
    for index, part in enumerate(parts):
        current = current / part
        needs_dir = directory or index < len(parts) - 1
        if current.is_symlink() or (current.exists() and not (current.is_dir() if needs_dir else current.is_file())):
            raise ValueError(f"Managed path is linked or blocked: {relative}")
    return current
