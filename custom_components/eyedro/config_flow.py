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
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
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
    """Poll interval option."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                data={"scan_interval": int(user_input["scan_interval"])}
            )
        current = self.config_entry.options.get(
            "scan_interval", DEFAULT_SCAN_INTERVAL
        )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required("scan_interval", default=current): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_SCAN_INTERVAL,
                            max=MAX_SCAN_INTERVAL,
                            step=5,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    )
                }
            ),
        )
