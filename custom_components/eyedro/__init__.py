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
from .const import (
    CONF_CHANNEL_COUNT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    OPT_BILLING_DAY,
    OPT_DAILY_CHARGE,
    OPT_EXPORT_PRICE,
    OPT_HIGH_POWER_THRESHOLD,
    OPT_IMPORT_PRICE,
    OPT_OFFPEAK_PRICE,
    OPT_PEAK_END_HOUR,
    OPT_PEAK_PRICE,
    OPT_PEAK_START_HOUR,
    OPT_PLAN_TYPE,
    OPT_SCAN_INTERVAL,
    OPT_TIER2_PRICE,
    OPT_SUMMER_IMPORT_PRICE,
    OPT_SUMMER_OFFPEAK_PRICE,
    OPT_SUMMER_PEAK_PRICE,
    OPT_SUMMER_START_MONTH,
    OPT_TAX_PERCENT,
    OPT_TIER_THRESHOLD,
    OPT_WEEKEND_OFFPEAK,
    OPT_WINTER_IMPORT_PRICE,
    OPT_WINTER_OFFPEAK_PRICE,
    OPT_WINTER_PEAK_PRICE,
    OPT_WINTER_START_MONTH,
    REQUEST_TIMEOUT,
)
from .coordinator import EyedroCoordinator
from .frontend import async_register_card
from .identity import async_resolve_host, migrated_entry_data

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]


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
    scan_interval = entry.options.get(OPT_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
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
    def _option_float(key: str) -> float | None:
        try:
            value = entry.options.get(key)
            return None if value is None else float(value)
        except (TypeError, ValueError):
            return None

    coordinator = EyedroCoordinator(
        hass,
        entry,
        client,
        scan_interval,
        expected_channel_count=channel_count,
        lock_hosts=(client.host, *sorted(resolved_addresses)),
        import_price=_option_float(OPT_IMPORT_PRICE) or 0.0,
        export_price=_option_float(OPT_EXPORT_PRICE),
        plan_type=str(entry.options.get(OPT_PLAN_TYPE) or "flat"),
        peak_price=_option_float(OPT_PEAK_PRICE) or 0.0,
        offpeak_price=_option_float(OPT_OFFPEAK_PRICE) or 0.0,
        peak_start_hour=int(_option_float(OPT_PEAK_START_HOUR) or 17),
        peak_end_hour=int(_option_float(OPT_PEAK_END_HOUR) or 21),
        weekend_offpeak=bool(entry.options.get(OPT_WEEKEND_OFFPEAK)),
        tier_threshold_kwh=_option_float(OPT_TIER_THRESHOLD) or 0.0,
        tier2_price=_option_float(OPT_TIER2_PRICE) or 0.0,
        daily_charge=_option_float(OPT_DAILY_CHARGE) or 0.0,
        billing_day=int(_option_float(OPT_BILLING_DAY) or 1),
        tax_percent=_option_float(OPT_TAX_PERCENT) or 0.0,
        summer_start_month=int(
            _option_float(OPT_SUMMER_START_MONTH) or 6
        ),
        winter_start_month=int(
            _option_float(OPT_WINTER_START_MONTH) or 11
        ),
        summer_import_price=_option_float(OPT_SUMMER_IMPORT_PRICE) or 0.0,
        winter_import_price=_option_float(OPT_WINTER_IMPORT_PRICE) or 0.0,
        summer_peak_price=_option_float(OPT_SUMMER_PEAK_PRICE) or 0.0,
        summer_offpeak_price=_option_float(OPT_SUMMER_OFFPEAK_PRICE) or 0.0,
        winter_peak_price=_option_float(OPT_WINTER_PEAK_PRICE) or 0.0,
        winter_offpeak_price=_option_float(OPT_WINTER_OFFPEAK_PRICE) or 0.0,
        high_power_threshold_w=_option_float(OPT_HIGH_POWER_THRESHOLD) or 0.0,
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
    """Reload the entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.debug("Unloading Eyedro %s", entry.title)
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unload_ok
