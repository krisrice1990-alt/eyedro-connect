"""Per-host request locks.

The Eyedro local API is reported to crash under parallel requests. A single
coordinator already serialises its own polls; these locks also serialise
config-flow validation against polling, and duplicate entries for the same
canonical host against each other.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from typing import Any

try:  # Normal package imports inside Home Assistant.
    from .api import EyedroInvalidHostError, normalize_host
    from .const import DOMAIN
except ImportError:  # pragma: no cover - standalone unit tests load by path
    from api import EyedroInvalidHostError, normalize_host  # type: ignore[no-redef]
    from const import DOMAIN  # type: ignore[no-redef]

_LOCKS_KEY = f"{DOMAIN}_device_locks"
_CONFIG_ENTRY_LOCK_KEY = f"{DOMAIN}_config_entry_lock"


@asynccontextmanager
async def async_config_entry_lock(hass: Any) -> AsyncIterator[None]:
    """Serialise duplicate-check plus create/update across config flows."""
    lock = hass.data.setdefault(_CONFIG_ENTRY_LOCK_KEY, asyncio.Lock())
    async with lock:
        yield


@asynccontextmanager
async def async_device_lock(
    hass: Any, hosts: Iterable[str]
) -> AsyncIterator[None]:
    """Hold locks for one or more hosts, acquired in a stable order."""
    normalized: set[str] = set()
    for host in hosts:
        try:
            normalized.add(normalize_host(host))
        except EyedroInvalidHostError:
            continue

    locks_by_host: dict[str, asyncio.Lock] = hass.data.setdefault(_LOCKS_KEY, {})
    locks = [locks_by_host.setdefault(host, asyncio.Lock()) for host in sorted(normalized)]
    acquired: list[asyncio.Lock] = []
    try:
        for lock in locks:
            await lock.acquire()
            acquired.append(lock)
        yield
    finally:
        for lock in reversed(acquired):
            lock.release()
