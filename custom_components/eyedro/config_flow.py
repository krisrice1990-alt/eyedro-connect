"""Config flow for Eyedro.

The local API has no authentication and returns no serial number, so an
entry is identified by host:port. Give the device a DHCP reservation so
its address does not change; if it does, use Reconfigure.
"""

from __future__ import annotations

import logging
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

from .api import EyedroClient, EyedroConnectionError, EyedroInvalidResponseError
from .const import (
    DEFAULT_NAME,
    DEFAULT_PORTS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    REQUEST_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)


async def _async_validate(
    hass, host: str, port: int | None
) -> tuple[int | None, str | None]:
    """Fetch /getdata once per candidate port.

    Returns (working_port, None) or (None, error_key). Ports are tried one
    at a time, never in parallel.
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
    for candidate in candidates:
        client = EyedroClient(session, host, candidate, timeout=REQUEST_TIMEOUT)
        try:
            readings = await client.async_fetch()
        except EyedroInvalidResponseError as err:
            # Something answered on this port but it was not /getdata data;
            # the real API may be on the other port.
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
        return candidate, None
    error = "invalid_response" if saw_invalid else "cannot_connect"
    _LOGGER.debug("Eyedro validation failed: %s", error)
    return None, error


class EyedroConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Eyedro."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port, error = await _async_validate(
                self.hass, host, user_input.get(CONF_PORT)
            )
            if error is None and port is not None:
                await self.async_set_unique_id(f"{host}:{port}")
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=user_input.get(CONF_NAME) or DEFAULT_NAME,
                    data={
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_NAME: user_input.get(CONF_NAME) or DEFAULT_NAME,
                    },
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
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port, error = await _async_validate(
                self.hass, host, user_input.get(CONF_PORT)
            )
            if error is None and port is not None:
                new_unique_id = f"{host}:{port}"
                if new_unique_id != entry.unique_id:
                    # Abort if another entry already uses this address.
                    await self.async_set_unique_id(new_unique_id)
                    self._abort_if_unique_id_configured()
                self.hass.config_entries.async_update_entry(
                    entry,
                    data={**entry.data, CONF_HOST: host, CONF_PORT: port},
                    unique_id=f"{host}:{port}",
                )
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reconfigure_successful")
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
