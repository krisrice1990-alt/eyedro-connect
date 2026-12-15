"""Tests for per-host request serialisation."""

import asyncio
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _load import load  # noqa: E402

load("api")
load("const")
device_lock = load("device_lock")


class _FakeHass:
    def __init__(self):
        self.data = {}


class TestDeviceLock(unittest.TestCase):
    def test_same_host_requests_are_serialised(self):
        async def run():
            hass = _FakeHass()
            order = []

            async def worker(name, delay):
                async with device_lock.async_device_lock(hass, ("EYEDRO.local.",)):
                    order.append(f"{name}-start")
                    await asyncio.sleep(delay)
                    order.append(f"{name}-end")

            await asyncio.gather(worker("first", 0.02), worker("second", 0))
            return order

        self.assertEqual(
            asyncio.run(run()),
            ["first-start", "first-end", "second-start", "second-end"],
        )

    def test_multiple_hosts_lock_without_deadlock(self):
        async def run():
            hass = _FakeHass()
            async with device_lock.async_device_lock(
                hass, ("192.0.2.20", "192.0.2.10")
            ):
                pass
            async with device_lock.async_device_lock(
                hass, ("192.0.2.10", "192.0.2.20")
            ):
                return True

        self.assertTrue(asyncio.run(run()))


if __name__ == "__main__":
    unittest.main()
