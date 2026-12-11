# PentagonHub for Home Assistant

Home Assistant custom integration for PentagonHub deploy, capture, and release
workflows.

HACS repository layout:

```text
custom_components/pentagonhub_ha/
```

## Role

- pair with the PentagonHub Core;
- report connection state through sensors and diagnostics;
- expose local diagnostics HTTP API;
- manage release storage under `/config/.pentagonhub_ha`;
- apply and export managed files;
- detect drift and create backups before apply.

The integration should not require git or GitHub credentials on Live HA. It
must not create containers or manage Cloudflare/Caddy routes.

## Installation

Add this repository to HACS as a custom integration repository:

```text
https://github.com/simprl/pentagonhub-ha
```

Then install `PentagonHub` from HACS and restart Home Assistant.

After restart, add the integration from:

```text
Settings -> Devices & services -> Add integration -> PentagonHub
```

By default the integration connects to:

```text
https://center.pentagonhub.com/api
```

For development or managed installs, provide the Core API URL assigned by
PentagonHub Center or Worker.

## Live Release Activation

PentagonHub HA 0.7.0 adds support for releases with an explicit activation
plan. On a compatible Core, preview the plan before applying it. The plan can
reload supported Home Assistant domains, initialize newly created helpers
without resetting existing values, and verify the resulting entity states.
If the files were applied but activation failed, Center can request recovery
from the managed-file backup. This backup is not a full Home Assistant backup.

## Current MVP Surface

Implemented now:

- config flow for HA-first device-code pairing;
- storage of the scoped PentagonHub installation token in the Home Assistant
  config entry;
- immediate and periodic heartbeat to PentagonHub Core;
- outbound SSE command notifications with authenticated HTTP command draining
  and heartbeat polling fallback;
- connection-state sensor;
- redacted diagnostics;
- local `/api/pentagonhub_ha/status` endpoint for authenticated HA users.

Still deferred:

- release apply/export/rollback services and buttons.
