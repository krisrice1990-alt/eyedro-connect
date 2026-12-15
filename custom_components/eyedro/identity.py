"""Stable identity and duplicate-host helpers.

Eyedro's local API returns no serial number. Identity therefore has to be
stable within a config entry rather than derived from the current address:
new entries store a generated device_id, and migrated entries keep their old
host:port unique ID as the device_id so existing device/entity registry
entries and restored energy values are preserved across Reconfigure.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Iterable, Mapping
from typing import Any

try:  # Normal package imports inside Home Assistant.
    from .api import EyedroInvalidHostError, normalize_host
    from .const import CONF_DEVICE_ID, CONF_HOST
except ImportError:  # pragma: no cover - standalone unit tests load by path
    from api import EyedroInvalidHostError, normalize_host  # type: ignore[no-redef]
    from const import CONF_DEVICE_ID, CONF_HOST  # type: ignore[no-redef]


def stable_device_id(
    data: Mapping[str, Any],
    unique_id: str | None = None,
    entry_id: str | None = None,
) -> str:
    """Return the immutable identity for an entry.

    Preference order matters for migration: an explicit stored device_id
    wins; otherwise the old config-entry unique_id is reused exactly so
    entity unique IDs do not change; entry_id is only a last resort.
    """
    stored = data.get(CONF_DEVICE_ID)
    if isinstance(stored, str) and stored:
        return stored
    if unique_id:
        return unique_id
    if entry_id:
        return entry_id
    raise ValueError("no stable Eyedro device identity available")


def migrated_entry_data(
    data: Mapping[str, Any],
    unique_id: str | None,
    entry_id: str,
) -> dict[str, Any]:
    """Return v2 entry data with stable identity and canonical host."""
    migrated = dict(data)
    migrated[CONF_DEVICE_ID] = stable_device_id(data, unique_id, entry_id)
    host = migrated.get(CONF_HOST)
    if isinstance(host, str):
        try:
            migrated[CONF_HOST] = normalize_host(host)
        except EyedroInvalidHostError:
            # Leave an invalid legacy host untouched; setup/config flow will
            # surface it clearly instead of migration guessing a replacement.
            pass
    return migrated


def _canonical_address(address: str) -> str | None:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return None
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped:
        return str(parsed.ipv4_mapped)
    return parsed.compressed


def _canonical_addresses(addresses: Iterable[str]) -> set[str]:
    canonical: set[str] = set()
    for address in addresses:
        parsed = _canonical_address(address)
        if parsed is not None:
            canonical.add(parsed)
    return canonical


async def async_resolve_host(host: str) -> set[str]:
    """Best-effort resolved IP addresses for duplicate/lock matching."""
    try:
        normalized = normalize_host(host)
    except EyedroInvalidHostError:
        return set()
    literal = _canonical_address(normalized)
    if literal is not None:
        return {literal}
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(2):
            infos = await loop.getaddrinfo(normalized, None, type=socket.SOCK_STREAM)
    except (OSError, TimeoutError, UnicodeError):
        return set()
    addresses: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        parsed = _canonical_address(str(sockaddr[0]))
        if parsed is not None:
            addresses.add(parsed)
    return addresses


def hosts_are_same(
    candidate_host: str,
    existing_host: str,
    *,
    candidate_addresses: Iterable[str] = (),
    existing_addresses: Iterable[str] = (),
) -> bool:
    """Whether two entered hosts identify the same device address.

    Exact canonical host equality always counts, regardless of port. When
    resolution results are supplied, a hostname and an IP literal that
    resolve to a common address also count. Unresolvable hosts are not
    guessed to be duplicates.
    """
    try:
        candidate = normalize_host(candidate_host)
        existing = normalize_host(existing_host)
    except EyedroInvalidHostError:
        return False
    if candidate == existing:
        return True
    candidate_ips = _canonical_addresses(candidate_addresses)
    existing_ips = _canonical_addresses(existing_addresses)
    # IP literals are their own resolved address even if the caller did not
    # run a resolver for them.
    for host, addresses in ((candidate, candidate_ips), (existing, existing_ips)):
        literal = _canonical_address(host)
        if literal is not None:
            addresses.add(literal)
    return bool(candidate_ips & existing_ips)
