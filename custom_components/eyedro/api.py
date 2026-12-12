"""Client and response parsing for the Eyedro local API.

Documented by Eyedro:
- https://eyedro.com/local-api-data-integration/
- https://eyedro.com/eyedro-getdata-api-command-sample-code/

``GET http://<device-ip>/getdata`` (port 80 on Gen6+, typically 8080 on
Gen5 / EYEFI-2 era devices) returns JSON like::

    {"data": [[988, 11665, 11800, 1360], [989, 11665, 4854, 560]]}

One row per current sensor (channel). Each row is::

    [power_factor_milli, voltage_centivolts, current_milliamps, signed_watts]

Legacy devices append a 5th reserved field, which is ignored. There is no
authentication, API key, or serial number in the response.

This module deliberately has no Home Assistant imports so the parsing can be
unit-tested on its own.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from typing import Any

# Debug logging for the whole integration lives under
# custom_components.eyedro.* so HA's "Enable debug logging" button
# (which sets that logger tree) captures every module. The host/IP is
# only ever logged at debug level, which the user turns on purpose
# and can check before sharing; info/warning lines never carry it.
_LOGGER = logging.getLogger(__name__)

try:  # aiohttp always ships with Home Assistant; guard for standalone tests.
    import aiohttp

    _CONNECTION_ERRORS: tuple[type[BaseException], ...] = (
        aiohttp.ClientError,
        TimeoutError,
        OSError,
    )
except ImportError:  # pragma: no cover - exercised only outside HA
    aiohttp = None  # type: ignore[assignment]
    _CONNECTION_ERRORS = (TimeoutError, OSError)

# Sanity bound: real Eyedro electricity monitors have 1-4 current sensors.
MAX_CHANNELS = 16


def scrub_host(text: str, host: str | None) -> str:
    """Remove a device host/IP from text meant to be shared.

    Connection errors from the HTTP library often embed the address
    (``Cannot connect to host 192.168.1.50:8080``). Diagnostics and
    shareable log lines run error text through here so the address
    never leaves the user's network in a bug report.
    """
    if not host:
        return text
    return text.replace(host, "**REDACTED**")


class EyedroError(Exception):
    """Base error for the Eyedro client."""


class EyedroConnectionError(EyedroError):
    """The device could not be reached or did not answer in time."""


class EyedroInvalidResponseError(EyedroError):
    """The device answered, but the payload was not valid /getdata data."""


@dataclass(frozen=True)
class ChannelReading:
    """One current sensor's reading, converted to plain units."""

    power_factor: float  # ratio, e.g. 0.988
    voltage_v: float  # volts
    current_a: float  # amps
    power_w: float  # signed watts; negative means export / generation


@dataclass(frozen=True)
class AggregateReading:
    """Whole-device aggregates across all channels.

    These match the community YAML workaround's entities, generalised
    from its hard-coded 2 channels to any channel count:

    - total power: sum of signed watts (YAML showed this in kW)
    - total current: sum of channel currents
    - average voltage: mean of channel voltages
    - average power factor: mean of channel power factors, in percent
      (YAML: ``(data[0][0] + data[1][0]) / 20`` for 2 channels)
    """

    total_power_w: float
    total_current_a: float
    average_voltage_v: float
    average_power_factor_percent: float


def aggregate_readings(readings: list[ChannelReading]) -> AggregateReading | None:
    """Aggregate channel readings; ``None`` when there are no channels."""
    if not readings:
        return None
    count = len(readings)
    return AggregateReading(
        total_power_w=sum(reading.power_w for reading in readings),
        total_current_a=sum(reading.current_a for reading in readings),
        average_voltage_v=sum(reading.voltage_v for reading in readings) / count,
        average_power_factor_percent=(
            sum(reading.power_factor for reading in readings) / count * 100.0
        ),
    )


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def parse_getdata(payload: Any) -> list[ChannelReading]:
    """Parse a decoded /getdata JSON payload into channel readings.

    Raises EyedroInvalidResponseError on anything that does not match the
    documented shape.
    """
    if not isinstance(payload, dict):
        raise EyedroInvalidResponseError("response is not a JSON object")
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        raise EyedroInvalidResponseError("response has no 'data' rows")
    if len(data) > MAX_CHANNELS:
        raise EyedroInvalidResponseError(
            f"response has {len(data)} rows, more than the {MAX_CHANNELS} expected"
        )

    _LOGGER.debug(
        "Parsing /getdata payload: %d channel row(s), %s field(s) per row",
        len(data),
        "/".join(str(len(row)) for row in data if isinstance(row, (list, tuple)))
        or "?",
    )
    readings: list[ChannelReading] = []
    for row in data:
        if not isinstance(row, (list, tuple)) or len(row) not in (4, 5):
            raise EyedroInvalidResponseError(f"malformed data row: {row!r}")
        # A 5th field on legacy devices is reserved and ignored.
        pf_milli, voltage_cv, current_ma, watts = row[:4]
        if not all(_is_number(v) for v in (pf_milli, voltage_cv, current_ma, watts)):
            raise EyedroInvalidResponseError(f"non-numeric data row: {row!r}")
        readings.append(
            ChannelReading(
                power_factor=pf_milli / 1000.0,
                voltage_v=voltage_cv / 100.0,
                current_a=current_ma / 1000.0,
                power_w=float(watts),
            )
        )
    return readings


class EyedroClient:
    """Minimal client: exactly one GET per fetch, nothing parallel.

    Multiple/parallel requests have been reported to crash a device's local
    API, so callers must fetch once and share the result across entities.
    """

    def __init__(self, session: Any, host: str, port: int, timeout: float = 5) -> None:
        self._session = session
        self.host = host
        self.port = port
        self._timeout = timeout

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/getdata"

    async def async_fetch(self) -> list[ChannelReading]:
        """Fetch and parse one /getdata response."""
        # Host at debug only: the user enabled it on purpose, and in a
        # multi-unit home it is how units are told apart in the log.
        _LOGGER.debug("GET http://%s:%s/getdata", self.host, self.port)
        try:
            async with asyncio.timeout(self._timeout):
                async with self._session.get(self.url) as response:
                    if response.status != 200:
                        raise EyedroConnectionError(
                            f"device answered HTTP {response.status}"
                        )
                    try:
                        payload = await response.json(content_type=None)
                    except ValueError as err:
                        raise EyedroInvalidResponseError(
                            "device did not return JSON"
                        ) from err
        except EyedroError:
            raise
        except _CONNECTION_ERRORS as err:
            raise EyedroConnectionError(str(err) or type(err).__name__) from err
        readings = parse_getdata(payload)
        _LOGGER.debug(
            "Eyedro on port %s answered: %d channel(s), total %.0f W",
            self.port,
            len(readings),
            sum(reading.power_w for reading in readings),
        )
        return readings
