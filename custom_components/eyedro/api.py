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
import ipaddress
import json
import logging
import re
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

# Supported Eyedro electricity monitors have 1-4 current sensors.
MAX_CHANNELS = 4
# A valid /getdata response is tiny. Cap the body so a wrong local service
# cannot make Home Assistant buffer an arbitrarily large response.
MAX_RESPONSE_BYTES = 65_536

# Generous physical bounds for documented electricity readings. These are
# deliberately wider than residential models so legitimate business/3-phase
# hardware is not rejected, while nonsense from the wrong service or a
# corrupt response cannot enter totals or energy integration.
_MAX_POWER_FACTOR_MILLI = 1000
_MAX_VOLTAGE_CENTIVOLTS = 100_000  # 1,000 V
_MAX_CURRENT_MILLIAMPS = 5_000_000  # 5,000 A
_MAX_POWER_WATTS = 2_000_000
_POWER_TOLERANCE_RATIO = 1.10
_POWER_TOLERANCE_WATTS = 25.0

_HOST_LABEL_RE = re.compile(r"^[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?$")


class EyedroInvalidHostError(ValueError):
    """The supplied host is not a bare hostname or IP address."""


def normalize_host(value: Any) -> str:
    """Return a canonical bare hostname/IP, or raise EyedroInvalidHostError.

    Accepts IPv4, bare or bracketed IPv6, and DNS/mDNS hostnames. Rejects
    URLs, paths, ports, credentials, whitespace, and ambiguous numeric forms
    so config flow can show a clear invalid-host error instead of building a
    nonsense URL or leaking a URL-parser exception.
    """
    if not isinstance(value, str):
        raise EyedroInvalidHostError("host must be text")
    host = value.strip()
    if not host:
        raise EyedroInvalidHostError("host is empty")
    if any(ord(char) <= 32 or ord(char) == 127 for char in host):
        raise EyedroInvalidHostError("host contains whitespace or control characters")
    if "://" in host or any(char in host for char in "/\\?#@"):
        raise EyedroInvalidHostError("enter only the hostname or IP address")
    if "%" in host:
        raise EyedroInvalidHostError("IPv6 zone identifiers are not supported")

    # Bracketed IPv6 is accepted as input, but stored bare; URL formatting
    # adds brackets back where they are required.
    if host.startswith("[") or host.endswith("]"):
        if not (host.startswith("[") and host.endswith("]")):
            raise EyedroInvalidHostError("malformed bracketed IPv6 address")
        host = host[1:-1]
        try:
            address = ipaddress.IPv6Address(host)
            if address.ipv4_mapped is not None:
                return str(address.ipv4_mapped)
            return address.compressed
        except ValueError as err:
            raise EyedroInvalidHostError("malformed bracketed IPv6 address") from err

    try:
        address = ipaddress.ip_address(host)
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return address.compressed
    except ValueError:
        pass

    if ":" in host:
        raise EyedroInvalidHostError("enter the port separately, not in the host")

    # Reject ambiguous numeric forms such as 192.168.1, 999.1.1.1, or a
    # bare integer. Some resolvers interpret those differently from a plain
    # IPv4 address, which would also weaken duplicate detection.
    if re.fullmatch(r"[0-9.]+", host):
        raise EyedroInvalidHostError("malformed IP address")

    hostname = host[:-1] if host.endswith(".") else host
    if not hostname or hostname.endswith(".") or ".." in hostname:
        raise EyedroInvalidHostError("malformed hostname")
    try:
        ascii_hostname = hostname.encode("idna").decode("ascii").lower()
    except UnicodeError as err:
        raise EyedroInvalidHostError("malformed hostname") from err
    if len(ascii_hostname) > 253:
        raise EyedroInvalidHostError("hostname is too long")
    labels = ascii_hostname.split(".")
    if any(not _HOST_LABEL_RE.fullmatch(label) for label in labels):
        raise EyedroInvalidHostError("malformed hostname")
    if labels[-1].isdigit():
        raise EyedroInvalidHostError("malformed hostname")
    return ascii_hostname


def format_host_for_url(host: str) -> str:
    """Format a stored host for a URL, bracketing IPv6 addresses."""
    normalized = normalize_host(host)
    return f"[{normalized}]" if ":" in normalized else normalized


def scrub_host(text: str, host: str | None) -> str:
    """Remove a device host/IP from text meant to be shared.

    Connection errors from the HTTP library often embed the address
    (``Cannot connect to host 192.168.1.50:8080``). Diagnostics and
    shareable log lines run error text through here so the address
    never leaves the user's network in a bug report.
    """
    if not host:
        return text
    variants = {host}
    try:
        normalized = normalize_host(host)
    except EyedroInvalidHostError:
        normalized = None
    if normalized:
        variants.add(normalized)
        variants.add(format_host_for_url(normalized))
        variants.add(normalized.upper())
    for variant in sorted(variants, key=len, reverse=True):
        text = text.replace(variant, "**REDACTED**")
    return text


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


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def ensure_channel_count(
    readings: list[ChannelReading], expected_channel_count: int | None
) -> int:
    """Return the row count, rejecting a change from the configured count.

    A transient short/long response must not silently shrink or grow totals
    and energy. A legitimate hardware/channel change is handled by
    Reconfigure, which validates and stores the new count.
    """
    actual = len(readings)
    if expected_channel_count is not None and actual != expected_channel_count:
        raise EyedroInvalidResponseError(
            f"channel count changed: expected {expected_channel_count}, "
            f"device reported {actual}; use Reconfigure if the hardware changed"
        )
    return actual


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
        if not all(
            _is_integer(v) for v in (pf_milli, voltage_cv, current_ma, watts)
        ):
            raise EyedroInvalidResponseError(
                f"data row fields must be scaled integers: {row!r}"
            )
        if not -_MAX_POWER_FACTOR_MILLI <= pf_milli <= _MAX_POWER_FACTOR_MILLI:
            raise EyedroInvalidResponseError(
                f"implausible power factor in data row: {row!r}"
            )
        if not 0 <= voltage_cv <= _MAX_VOLTAGE_CENTIVOLTS:
            raise EyedroInvalidResponseError(
                f"implausible voltage in data row: {row!r}"
            )
        if not 0 <= current_ma <= _MAX_CURRENT_MILLIAMPS:
            raise EyedroInvalidResponseError(
                f"implausible current in data row: {row!r}"
            )
        if not -_MAX_POWER_WATTS <= watts <= _MAX_POWER_WATTS:
            raise EyedroInvalidResponseError(
                f"implausible power in data row: {row!r}"
            )
        apparent_power_w = (voltage_cv / 100.0) * (current_ma / 1000.0)
        if abs(watts) > (
            apparent_power_w * _POWER_TOLERANCE_RATIO + _POWER_TOLERANCE_WATTS
        ):
            raise EyedroInvalidResponseError(
                f"power exceeds voltage/current in data row: {row!r}"
            )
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
        if not _is_integer(port) or not 1 <= port <= 65535:
            raise ValueError("port must be an integer from 1 to 65535")
        self._session = session
        self.host = normalize_host(host)
        self.port = port
        self._timeout = timeout

    @property
    def url(self) -> str:
        return f"http://{format_host_for_url(self.host)}:{self.port}/getdata"

    async def async_fetch(self) -> list[ChannelReading]:
        """Fetch and parse one /getdata response."""
        # Host at debug only: the user enabled it on purpose, and in a
        # multi-unit home it is how units are told apart in the log.
        _LOGGER.debug("GET %s", self.url)
        try:
            async with asyncio.timeout(self._timeout):
                # Never follow a redirect to a different host/path: that
                # would bypass duplicate checks and per-host locking.
                async with self._session.get(
                    self.url, allow_redirects=False
                ) as response:
                    if response.status != 200:
                        raise EyedroInvalidResponseError(
                            f"device answered HTTP {response.status}"
                        )
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(8192):
                        body.extend(chunk)
                        if len(body) > MAX_RESPONSE_BYTES:
                            raise EyedroInvalidResponseError(
                                "device response is too large"
                            )
                    try:
                        payload = json.loads(body.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as err:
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
