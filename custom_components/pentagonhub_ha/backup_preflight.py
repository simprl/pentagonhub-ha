"""Report metadata from the native Home Assistant backup catalog."""

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

BACKUP_CATALOG_TIMEOUT_SECONDS = 4
LOCAL_AGENTS = {"backup.local", "hassio.local"}
KNOWN_FOLDERS = {"addons/local", "media", "share", "ssl"}


def _utc_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


async def async_read_backup_preflight(hass: "HomeAssistant") -> dict[str, Any]:
    """Read catalog metadata, not archives; an unavailable catalog is advisory."""
    checked_at = _utc_timestamp(datetime.now(UTC))
    try:
        from homeassistant.components.backup import async_get_manager

        async with asyncio.timeout(BACKUP_CATALOG_TIMEOUT_SECONDS):
            backups, agent_errors = await async_get_manager(hass).async_get_backups()

        partial_catalog = bool(agent_errors)
        latest = None
        latest_date = None
        for backup in backups.values():
            if not backup.homeassistant_included or not backup.agents:
                continue
            try:
                created = datetime.fromisoformat(backup.date)
                if created.utcoffset() is None:
                    raise ValueError("Backup date has no time zone")
            except (TypeError, ValueError):
                partial_catalog = True
                continue
            if latest_date is None or created > latest_date:
                latest, latest_date = backup, created

        if latest is None or latest_date is None:
            return {"status": "unknown" if partial_catalog else "not_found", "checked_at": checked_at}

        agents = set(latest.agents)
        return {
            "status": "listed",
            "checked_at": checked_at,
            "created_at": _utc_timestamp(latest_date),
            "database_included": latest.database_included,
            "app_count": len(latest.addons),
            "folders": sorted(KNOWN_FOLDERS.intersection(latest.folders).difference(latest.failed_folders)),
            "on_device": bool(agents & LOCAL_AGENTS),
            "other_locations": len(agents - LOCAL_AGENTS),
            "partial_catalog": partial_catalog,
            "partial_contents": bool(latest.failed_addons or latest.failed_folders),
        }
    except Exception:
        # Catalog access or parsing must not fail the deploy preview or leak agent details.
        return {"status": "unknown", "checked_at": checked_at}
