"""The Eyedro integration.

Local polling of an Eyedro energy monitor's documented /getdata API.
No cloud account is used by this integration.
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import EyedroClient, EyedroInvalidHostError
from .const import CONF_CHANNEL_COUNT, DEFAULT_SCAN_INTERVAL, DOMAIN, REQUEST_TIMEOUT
from .coordinator import EyedroCoordinator
from .frontend import async_register_card
from .identity import async_resolve_host, migrated_entry_data

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the bundled dashboard card once, at startup."""
    await async_register_card(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate v1 entries to stable device identity.

    The old host:port unique ID becomes the stored device_id unchanged, so
    existing device/entity registry entries and restored energy values keep
    matching after the address later changes in Reconfigure.
    """
    if entry.version > 2:
        return False
    if entry.version < 2:
        hass.config_entries.async_update_entry(
            entry,
            data=migrated_entry_data(entry.data, entry.unique_id, entry.entry_id),
            version=2,
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Eyedro from a config entry."""
    try:
        client = EyedroClient(
            async_get_clientsession(hass),
            entry.data[CONF_HOST],
            entry.data[CONF_PORT],
            timeout=REQUEST_TIMEOUT,
        )
    except (EyedroInvalidHostError, KeyError, ValueError) as err:
        raise ConfigEntryError(
            "Stored Eyedro host/port is invalid; use Reconfigure to fix it"
        ) from err
    scan_interval = entry.options.get("scan_interval", DEFAULT_SCAN_INTERVAL)
    # Port and interval, no host: this line is debug, but it is also
    # the one users paste first, so keep it shareable as-is.
    _LOGGER.debug(
        "Setting up Eyedro %s on port %s, polling every %d s",
        entry.title,
        entry.data[CONF_PORT],
        scan_interval,
    )
    channel_count = entry.data.get(CONF_CHANNEL_COUNT)
    if (
        not isinstance(channel_count, int)
        or isinstance(channel_count, bool)
        or not 1 <= channel_count <= 4
    ):
        channel_count = None
    resolved_addresses = await async_resolve_host(client.host)
    coordinator = EyedroCoordinator(
        hass,
        entry,
        client,
        scan_interval,
        expected_channel_count=channel_count,
        lock_hosts=(client.host, *sorted(resolved_addresses)),
    )

    # Raises ConfigEntryNotReady if the device is unreachable at startup,
    # so Home Assistant retries instead of creating dead entities.
    await coordinator.async_config_entry_first_refresh()

    if channel_count is None and coordinator.expected_channel_count is not None:
        # Persist a migrated entry's learned count before registering the
        # update listener, so this write does not trigger a reload and the
        # count remains locked across restarts.
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_CHANNEL_COUNT: coordinator.expected_channel_count,
            },
        )

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when options (poll interval) change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.debug("Unloading Eyedro %s", entry.title)
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unload_ok
