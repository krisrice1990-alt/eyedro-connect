"""Diagnostics download for Eyedro.

Home Assistant exposes this at Settings -> Devices & services -> Eyedro
-> (three-dot menu next to the entry) -> Download diagnostics. It is
the one file we ask users to attach to a bug report alongside a debug
log, so it carries everything needed to reproduce a problem: versions,
settings, connection state, latest readings, and energy totals.

Privacy: the device host/IP is always redacted, including where it
might appear inside an error message. This integration stores no
credentials at all (the local API has no account, password, or token),
so there is nothing else secret to leak. The user-chosen device name
is kept so multi-unit homes can tell units apart; users can check the
file before posting it, as the README says.

The payload builder is a pure function (plain dicts in, plain dict
out) so redaction can be unit-tested without Home Assistant. That is
why redaction is done manually here instead of with HA's
``async_redact_data`` helper: same result, provable offline.
"""

from __future__ import annotations

from typing import Any

try:  # Normal package imports inside Home Assistant.
    from .api import scrub_host
    from .const import CONF_HOST, DOMAIN
except ImportError:  # pragma: no cover - standalone unit tests load by path
    from api import scrub_host  # type: ignore[no-redef]
    from const import CONF_HOST, DOMAIN  # type: ignore[no-redef]

try:  # Home Assistant is present in production, absent in unit tests.
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.loader import async_get_integration
except ImportError:  # pragma: no cover - exercised only outside HA
    ConfigEntry = Any  # type: ignore[assignment,misc]
    HomeAssistant = Any  # type: ignore[assignment,misc]
    async_get_integration = None  # type: ignore[assignment]

REDACTED = "**REDACTED**"


def _redact_config(data: dict[str, Any], host: str | None) -> dict[str, Any]:
    """Copy a config dict with the host removed and scrubbed."""
    redacted: dict[str, Any] = {}
    for key, value in data.items():
        if key == CONF_HOST:
            redacted[key] = REDACTED
        elif isinstance(value, str):
            redacted[key] = scrub_host(value, host)
        else:
            redacted[key] = value
    return redacted


def build_diagnostics_payload(
    *,
    integration_version: str,
    home_assistant_version: str | None,
    config_data: dict[str, Any],
    config_options: dict[str, Any],
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Build the diagnostics payload from plain data.

    ``snapshot`` comes from ``EyedroCoordinator.debug_snapshot()`` and
    already has the host scrubbed out of its error text; this builder
    scrubs again as a second line of defence, so the host cannot
    appear anywhere in the returned payload.
    """
    host = config_data.get(CONF_HOST)
    host = host if isinstance(host, str) else None

    connection = dict(snapshot.get("connection", {}))
    if isinstance(connection.get("last_error"), str):
        connection["last_error"] = scrub_host(connection["last_error"], host)

    return {
        "integration": {
            "domain": DOMAIN,
            "version": integration_version,
            "home_assistant_version": home_assistant_version,
            "credentials": (
                "none - the Eyedro local API has no account, password, "
                "or token, and this integration stores none"
            ),
        },
        "config_entry": {
            "data": _redact_config(dict(config_data), host),
            "options": _redact_config(dict(config_options), host),
        },
        "connection": connection,
        "latest_readings": snapshot.get("latest_readings"),
        "aggregates": snapshot.get("aggregates"),
        "energy_totals_kwh": snapshot.get("energy_totals_kwh"),
        "cost": snapshot.get("cost"),
        "high_power_alert": snapshot.get("high_power_alert"),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for one Eyedro config entry."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    snapshot = coordinator.debug_snapshot() if coordinator is not None else {}

    version = "unknown"
    if async_get_integration is not None:
        try:
            integration = await async_get_integration(hass, DOMAIN)
            version = str(integration.version or "unknown")
        except Exception:  # diagnostics must never fail over a version
            version = "unknown"

    return build_diagnostics_payload(
        integration_version=version,
        home_assistant_version=getattr(hass.config, "version", None),
        config_data=dict(entry.data),
        config_options=dict(entry.options),
        snapshot=snapshot,
    )
