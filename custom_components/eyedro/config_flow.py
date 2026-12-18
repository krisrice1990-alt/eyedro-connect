"""Config flow for Eyedro.

The local API has no authentication and returns no serial number. A config
entry therefore stores a stable generated device_id (migrated entries keep
their old unique ID as that device_id), while host/port are only the current
address and can change in Reconfigure without orphaning entities or history.
Give the device a DHCP reservation where possible; if its address changes,
use Reconfigure.
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .api import (
    EyedroClient,
    EyedroConnectionError,
    EyedroInvalidHostError,
    EyedroInvalidResponseError,
    normalize_host,
)
from .const import (
    CONF_CHANNEL_COUNT,
    CONF_DEVICE_ID,
    DEFAULT_NAME,
    DEFAULT_PORTS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    OPT_BILLING_DAY,
    OPT_CHANNEL_NAME,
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
    OPT_SUMMER_IMPORT_PRICE,
    OPT_SUMMER_OFFPEAK_PRICE,
    OPT_SUMMER_PEAK_PRICE,
    OPT_SUMMER_START_MONTH,
    OPT_TAX_PERCENT,
    OPT_TIER2_PRICE,
    OPT_TIER_THRESHOLD,
    OPT_WEEKEND_OFFPEAK,
    OPT_WINTER_IMPORT_PRICE,
    OPT_WINTER_OFFPEAK_PRICE,
    OPT_WINTER_PEAK_PRICE,
    OPT_WINTER_START_MONTH,
    PLAN_FLAT,
    PLAN_TIERED,
    PLAN_TIME_OF_USE,
    REQUEST_TIMEOUT,
)
from .device_lock import async_config_entry_lock, async_device_lock
from .identity import async_resolve_host, hosts_are_same, stable_device_id

_LOGGER = logging.getLogger(__name__)


_RESERVATIONS_KEY = f"{DOMAIN}_host_reservations"
_RESERVATION_TTL_SECONDS = 10.0


def _host_reservations(hass) -> dict[str, tuple[set[str], float]]:
    reservations: dict[str, tuple[set[str], float]] = hass.data.setdefault(
        _RESERVATIONS_KEY, {}
    )
    now = time.monotonic()
    for token, (_hosts, expiry) in list(reservations.items()):
        if expiry <= now:
            reservations.pop(token, None)
    return reservations


def _reserve_host(
    hass, token: str, host: str, addresses: set[str]
) -> None:
    _host_reservations(hass)[token] = ({host, *addresses}, float("inf"))


def _finish_host_reservation(hass, token: str, *, success: bool) -> None:
    reservations = _host_reservations(hass)
    if not success:
        reservations.pop(token, None)
        return
    hosts, _expiry = reservations.get(token, (set(), 0.0))
    if hosts:
        # Bridge the short gap between this flow returning create/update
        # and Home Assistant making the entry visible to another flow.
        reservations[token] = (hosts, time.monotonic() + _RESERVATION_TTL_SECONDS)


async def _async_is_duplicate(
    hass,
    host: str,
    *,
    exclude_entry_id: str | None = None,
    reservation_token: str | None = None,
) -> tuple[bool, set[str]]:
    """Whether another Eyedro entry/reservation already uses this device.

    Same canonical host is a duplicate on any port. Hostname-versus-IP is
    also blocked when both resolve to a common address. This check runs
    before validation so a duplicate attempt does not poll the device.
    Returns the candidate's resolved addresses for reservation/locking.
    """
    entries = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.entry_id != exclude_entry_id
    ]
    existing_hosts: list[str] = []
    for entry in entries:
        existing_host = entry.data.get(CONF_HOST)
        if not isinstance(existing_host, str):
            continue
        if hosts_are_same(host, existing_host):
            return True, set()
        existing_hosts.append(existing_host)

    reservations = {
        token: hosts
        for token, (hosts, _expiry) in _host_reservations(hass).items()
        if token != reservation_token
    }
    if any(host in hosts for hosts in reservations.values()):
        return True, set()
    if not existing_hosts and not reservations:
        return False, await async_resolve_host(host)

    candidate_addresses = await async_resolve_host(host)
    candidate_keys = {host, *candidate_addresses}
    if any(candidate_keys & hosts for hosts in reservations.values()):
        return True, candidate_addresses
    for existing_host in existing_hosts:
        existing_addresses = await async_resolve_host(existing_host)
        if hosts_are_same(
            host,
            existing_host,
            candidate_addresses=candidate_addresses,
            existing_addresses=existing_addresses,
        ):
            return True, candidate_addresses
    return False, candidate_addresses


async def _async_validate(
    hass,
    host: str,
    port: int | None,
    *,
    lock_hosts: tuple[str, ...] = (),
) -> tuple[int | None, int | None, str | None]:
    """Fetch /getdata once per candidate port.

    Returns (working_port, channel_count, None) or (None, None, error_key).
    Ports are tried one at a time, never in parallel, and the whole
    validation holds the per-host lock so it cannot overlap polling.
    """
    session = async_get_clientsession(hass)
    saw_invalid = False
    candidates = (port,) if port else DEFAULT_PORTS
    # Host at debug only (user enabled it; see api.py). This is the
    # line that answers "which port did setup actually try?".
    _LOGGER.debug(
        "Validating Eyedro at %s, trying port(s) %s one at a time",
        host,
        ", ".join(str(candidate) for candidate in candidates),
    )
    lock_keys = {host, *lock_hosts}
    for lock_host in tuple(lock_keys):
        lock_keys.update(await async_resolve_host(lock_host))
    async with async_device_lock(hass, lock_keys):
        for candidate in candidates:
            client = EyedroClient(session, host, candidate, timeout=REQUEST_TIMEOUT)
            try:
                readings = await client.async_fetch()
            except EyedroInvalidResponseError as err:
                # Something answered on this port but it was not /getdata
                # data; the real API may be on the other port.
                _LOGGER.debug(
                    "Port %s answered but not with Eyedro data (%s); "
                    "trying next port if any",
                    candidate,
                    err,
                )
                saw_invalid = True
                continue
            except EyedroConnectionError as err:
                _LOGGER.debug("Port %s did not answer (%s)", candidate, err)
                continue
            _LOGGER.debug(
                "Eyedro validation ok on port %s: %d channel(s)",
                candidate,
                len(readings),
            )
            return candidate, len(readings), None
    error = "invalid_response" if saw_invalid else "cannot_connect"
    _LOGGER.debug("Eyedro validation failed: %s", error)
    return None, None, error


class EyedroConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Eyedro."""

    VERSION = 2

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return await self._async_step_user_locked(None)
        async with async_config_entry_lock(self.hass):
            return await self._async_step_user_locked(user_input)

    async def _async_step_user_locked(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                host = normalize_host(user_input[CONF_HOST])
            except EyedroInvalidHostError:
                errors["base"] = "invalid_host"
            else:
                reservation_token = uuid.uuid4().hex
                duplicate, addresses = await _async_is_duplicate(
                    self.hass, host, reservation_token=reservation_token
                )
                if duplicate:
                    return self.async_abort(reason="already_configured")
                _reserve_host(self.hass, reservation_token, host, addresses)
                try:
                    port, channel_count, error = await _async_validate(
                        self.hass, host, user_input.get(CONF_PORT)
                    )
                except BaseException:
                    _finish_host_reservation(
                        self.hass, reservation_token, success=False
                    )
                    raise
                if error is None and port is not None and channel_count is not None:
                    device_id = uuid.uuid4().hex
                    await self.async_set_unique_id(device_id)
                    self._abort_if_unique_id_configured()
                    name = (user_input.get(CONF_NAME) or "").strip() or DEFAULT_NAME
                    _finish_host_reservation(
                        self.hass, reservation_token, success=True
                    )
                    return self.async_create_entry(
                        title=name,
                        data={
                            CONF_HOST: host,
                            CONF_PORT: port,
                            CONF_NAME: name,
                            CONF_DEVICE_ID: device_id,
                            CONF_CHANNEL_COUNT: channel_count,
                        },
                    )
                _finish_host_reservation(
                    self.hass, reservation_token, success=False
                )
                errors["base"] = error or "cannot_connect"

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST): str,
                    vol.Optional(CONF_PORT): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=65535)
                    ),
                    vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return await self._async_step_reconfigure_locked(None)
        async with async_config_entry_lock(self.hass):
            return await self._async_step_reconfigure_locked(user_input)

    async def _async_step_reconfigure_locked(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                host = normalize_host(user_input[CONF_HOST])
            except EyedroInvalidHostError:
                errors["base"] = "invalid_host"
            else:
                reservation_token = uuid.uuid4().hex
                duplicate, addresses = await _async_is_duplicate(
                    self.hass,
                    host,
                    exclude_entry_id=entry.entry_id,
                    reservation_token=reservation_token,
                )
                if duplicate:
                    return self.async_abort(reason="already_configured")
                _reserve_host(self.hass, reservation_token, host, addresses)
                old_host = entry.data.get(CONF_HOST)
                lock_hosts = (old_host,) if isinstance(old_host, str) else ()
                try:
                    port, channel_count, error = await _async_validate(
                        self.hass,
                        host,
                        user_input.get(CONF_PORT),
                        lock_hosts=lock_hosts,
                    )
                except BaseException:
                    _finish_host_reservation(
                        self.hass, reservation_token, success=False
                    )
                    raise
                if error is None and port is not None and channel_count is not None:
                    # Preserve identity exactly: do not change unique_id or
                    # device_id when only the address/channel count changes.
                    self.hass.config_entries.async_update_entry(
                        entry,
                        data={
                            **entry.data,
                            CONF_HOST: host,
                            CONF_PORT: port,
                            CONF_DEVICE_ID: stable_device_id(
                                entry.data, entry.unique_id, entry.entry_id
                            ),
                            CONF_CHANNEL_COUNT: channel_count,
                        },
                    )
                    # The entry update listener reloads a loaded entry.
                    # Do not also reload here: that double-reloads and can
                    # cause extra polls. An unloaded/retrying entry reads
                    # the new data on its next setup attempt.
                    _finish_host_reservation(
                        self.hass, reservation_token, success=True
                    )
                    return self.async_abort(reason="reconfigure_successful")
                _finish_host_reservation(
                    self.hass, reservation_token, success=False
                )
                errors["base"] = error or "cannot_connect"

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=entry.data[CONF_HOST]): str,
                    vol.Optional(CONF_PORT, default=entry.data[CONF_PORT]): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=65535)
                    ),
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return EyedroOptionsFlow()


class EyedroOptionsFlow(OptionsFlow):
    """Poll interval, cost prices, alert threshold, channel names.

    Prices/threshold/names are the local equivalents of the MyEyedro
    cloud bill, alert-profile, and alias settings. Everything is
    optional: no price means no cost sensors, no threshold means no
    alert binary sensor, blank channel names keep "Channel N".
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        channel_count = entry.data.get(CONF_CHANNEL_COUNT)
        if (
            not isinstance(channel_count, int)
            or isinstance(channel_count, bool)
            or not 1 <= channel_count <= 4
        ):
            channel_count = 4
        if user_input is not None:
            data: dict[str, Any] = {
                OPT_SCAN_INTERVAL: int(user_input[OPT_SCAN_INTERVAL]),
                OPT_IMPORT_PRICE: float(
                    user_input.get(OPT_IMPORT_PRICE) or 0
                ),
                OPT_HIGH_POWER_THRESHOLD: float(
                    user_input.get(OPT_HIGH_POWER_THRESHOLD) or 0
                ),
            }
            data[OPT_PLAN_TYPE] = str(
                user_input.get(OPT_PLAN_TYPE) or PLAN_FLAT
            )
            for key in (
                OPT_PEAK_PRICE,
                OPT_OFFPEAK_PRICE,
                OPT_TIER_THRESHOLD,
                OPT_TIER2_PRICE,
                OPT_DAILY_CHARGE,
                OPT_TAX_PERCENT,
                OPT_SUMMER_IMPORT_PRICE,
                OPT_WINTER_IMPORT_PRICE,
                OPT_SUMMER_PEAK_PRICE,
                OPT_SUMMER_OFFPEAK_PRICE,
                OPT_WINTER_PEAK_PRICE,
                OPT_WINTER_OFFPEAK_PRICE,
            ):
                data[key] = float(user_input.get(key) or 0)
            for key, default in (
                (OPT_PEAK_START_HOUR, 17),
                (OPT_PEAK_END_HOUR, 21),
                (OPT_BILLING_DAY, 1),
                (OPT_SUMMER_START_MONTH, 6),
                (OPT_WINTER_START_MONTH, 11),
            ):
                value = user_input.get(key)
                data[key] = int(value) if value is not None else default
            data[OPT_WEEKEND_OFFPEAK] = bool(
                user_input.get(OPT_WEEKEND_OFFPEAK)
            )
            export_price = user_input.get(OPT_EXPORT_PRICE)
            if export_price is not None:
                data[OPT_EXPORT_PRICE] = float(export_price)
            for index in range(1, channel_count + 1):
                key = OPT_CHANNEL_NAME.format(index)
                name = (user_input.get(key) or "").strip()
                if name:
                    data[key] = name
            return self.async_create_entry(data=data)

        options = entry.options
        schema: dict[Any, Any] = {
            vol.Required(
                OPT_SCAN_INTERVAL,
                default=options.get(OPT_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=MIN_SCAN_INTERVAL,
                    max=MAX_SCAN_INTERVAL,
                    step=5,
                    unit_of_measurement="s",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                OPT_IMPORT_PRICE,
                default=options.get(OPT_IMPORT_PRICE, 0),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=100, step=0.0001, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_EXPORT_PRICE,
                default=options.get(OPT_EXPORT_PRICE),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=100, step=0.0001, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_PLAN_TYPE,
                default=options.get(OPT_PLAN_TYPE, PLAN_FLAT),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[PLAN_FLAT, PLAN_TIME_OF_USE, PLAN_TIERED],
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key="rate_plan_type",
                )
            ),
            vol.Optional(
                OPT_PEAK_PRICE,
                default=options.get(OPT_PEAK_PRICE, 0),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=100, step=0.0001, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_OFFPEAK_PRICE,
                default=options.get(OPT_OFFPEAK_PRICE, 0),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=100, step=0.0001, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_PEAK_START_HOUR,
                default=options.get(OPT_PEAK_START_HOUR, 17),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=23, step=1, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_PEAK_END_HOUR,
                default=options.get(OPT_PEAK_END_HOUR, 21),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=23, step=1, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_WEEKEND_OFFPEAK,
                default=bool(options.get(OPT_WEEKEND_OFFPEAK)),
            ): BooleanSelector(),
            vol.Optional(
                OPT_TIER_THRESHOLD,
                default=options.get(OPT_TIER_THRESHOLD, 0),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=1000000,
                    step=1,
                    unit_of_measurement="kWh",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                OPT_TIER2_PRICE,
                default=options.get(OPT_TIER2_PRICE, 0),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=100, step=0.0001, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_DAILY_CHARGE,
                default=options.get(OPT_DAILY_CHARGE, 0),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=1000, step=0.0001, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_BILLING_DAY,
                default=options.get(OPT_BILLING_DAY, 1),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=1, max=28, step=1, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_TAX_PERCENT,
                default=options.get(OPT_TAX_PERCENT, 0),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=100,
                    step=0.01,
                    unit_of_measurement="%",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                OPT_SUMMER_START_MONTH,
                default=options.get(OPT_SUMMER_START_MONTH, 6),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=1, max=12, step=1, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_WINTER_START_MONTH,
                default=options.get(OPT_WINTER_START_MONTH, 11),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=1, max=12, step=1, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_SUMMER_IMPORT_PRICE,
                default=options.get(OPT_SUMMER_IMPORT_PRICE, 0),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=100, step=0.0001, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_WINTER_IMPORT_PRICE,
                default=options.get(OPT_WINTER_IMPORT_PRICE, 0),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=100, step=0.0001, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_SUMMER_PEAK_PRICE,
                default=options.get(OPT_SUMMER_PEAK_PRICE, 0),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=100, step=0.0001, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_SUMMER_OFFPEAK_PRICE,
                default=options.get(OPT_SUMMER_OFFPEAK_PRICE, 0),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=100, step=0.0001, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_WINTER_PEAK_PRICE,
                default=options.get(OPT_WINTER_PEAK_PRICE, 0),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=100, step=0.0001, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_WINTER_OFFPEAK_PRICE,
                default=options.get(OPT_WINTER_OFFPEAK_PRICE, 0),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=100, step=0.0001, mode=NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                OPT_HIGH_POWER_THRESHOLD,
                default=options.get(OPT_HIGH_POWER_THRESHOLD, 0),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=100000,
                    step=10,
                    unit_of_measurement="W",
                    mode=NumberSelectorMode.BOX,
                )
            ),
        }
        for index in range(1, channel_count + 1):
            key = OPT_CHANNEL_NAME.format(index)
            schema[
                vol.Optional(key, default=options.get(key, ""))
            ] = TextSelector()
        return self.async_show_form(
            step_id="init", data_schema=vol.Schema(schema)
        )
