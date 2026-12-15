"""Tests for diagnostics payload redaction and debug logging.

The promise to users is: attach the diagnostics file to a public bug
report and your device's IP address is not in it. These tests prove
that, including when the address is hiding inside an error message.
"""

import asyncio
import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _load import load  # noqa: E402

api = load("api")
load("const")  # diagnostics falls back to plain imports outside HA
diagnostics = load("diagnostics")
energy = load("energy")

HOST = "192.168.1.50"


def _snapshot(**overrides):
    snapshot = {
        "connection": {
            "port": 8080,
            "poll_interval_seconds": 10,
            "current_interval_seconds": 10.0,
            "last_update_success": True,
            "last_attempt_time": "2026-12-12T04:00:00+00:00",
            "last_success_time": "2026-12-12T04:00:00+00:00",
            "consecutive_failures": 0,
            "last_error_type": None,
            "last_error": None,
            "channel_count": 2,
        },
        "latest_readings": [
            {
                "channel": 1,
                "power_w": 1360.0,
                "voltage_v": 116.65,
                "current_a": 11.8,
                "power_factor": 0.988,
            },
            {
                "channel": 2,
                "power_w": 560.0,
                "voltage_v": 116.65,
                "current_a": 4.854,
                "power_factor": 0.989,
            },
        ],
        "aggregates": {
            "total_power_w": 1920.0,
            "total_current_a": 16.654,
            "average_voltage_v": 116.65,
            "average_power_factor_percent": 98.85,
        },
        "energy_totals_kwh": {"imported": 12.5, "exported": 1.25, "net_total": 11.25},
    }
    snapshot.update(overrides)
    return snapshot


def _payload(snapshot=None, config_data=None):
    return diagnostics.build_diagnostics_payload(
        integration_version="0.1.0",
        home_assistant_version="2026.12.0",
        config_data=config_data
        or {"host": HOST, "port": 8080, "name": "Grid"},
        config_options={"scan_interval": 10},
        snapshot=_snapshot() if snapshot is None else snapshot,
    )


class TestDiagnosticsPayload(unittest.TestCase):
    def test_host_redacted_everywhere(self):
        payload = _payload()
        self.assertNotIn(HOST, json.dumps(payload))
        self.assertEqual(
            payload["config_entry"]["data"]["host"], diagnostics.REDACTED
        )

    def test_useful_settings_kept(self):
        payload = _payload()
        self.assertEqual(payload["config_entry"]["data"]["port"], 8080)
        self.assertEqual(payload["config_entry"]["data"]["name"], "Grid")
        self.assertEqual(
            payload["config_entry"]["options"]["scan_interval"], 10
        )
        self.assertEqual(payload["integration"]["version"], "0.1.0")
        self.assertEqual(
            payload["integration"]["home_assistant_version"], "2026.12.0"
        )
        self.assertIn("none", payload["integration"]["credentials"])

    def test_readings_aggregates_energy_carried_through(self):
        payload = _payload()
        self.assertEqual(len(payload["latest_readings"]), 2)
        self.assertEqual(payload["latest_readings"][0]["power_w"], 1360.0)
        self.assertEqual(payload["aggregates"]["total_power_w"], 1920.0)
        self.assertEqual(payload["energy_totals_kwh"]["net_total"], 11.25)
        self.assertEqual(payload["connection"]["channel_count"], 2)
        self.assertTrue(payload["connection"]["last_update_success"])

    def test_error_state_with_host_in_message_is_scrubbed(self):
        snapshot = _snapshot()
        snapshot["connection"].update(
            last_update_success=False,
            consecutive_failures=3,
            current_interval_seconds=80.0,
            last_error_type="EyedroConnectionError",
            # aiohttp-style message with the address embedded, and the
            # coordinator scrub deliberately bypassed to prove the
            # diagnostics builder scrubs on its own too.
            last_error=f"Cannot connect to host {HOST}:8080 ssl:default",
        )
        payload = _payload(snapshot=snapshot)
        self.assertNotIn(HOST, json.dumps(payload))
        self.assertIn(diagnostics.REDACTED, payload["connection"]["last_error"])
        self.assertEqual(payload["connection"]["consecutive_failures"], 3)
        self.assertEqual(
            payload["connection"]["last_error_type"], "EyedroConnectionError"
        )

    def test_host_hidden_in_name_is_scrubbed(self):
        payload = _payload(
            config_data={"host": HOST, "port": 80, "name": f"Eyedro {HOST}"}
        )
        self.assertNotIn(HOST, json.dumps(payload))

    def test_empty_snapshot_does_not_crash(self):
        # Coordinator missing (entry failed setup): diagnostics must
        # still download, that is exactly when users need it.
        payload = _payload(snapshot={})
        self.assertEqual(payload["connection"], {})
        self.assertIsNone(payload["latest_readings"])
        self.assertNotIn(HOST, json.dumps(payload))

    def test_scrub_host(self):
        self.assertEqual(
            api.scrub_host(f"host {HOST}:8080 down", HOST),
            "host **REDACTED**:8080 down",
        )
        self.assertEqual(api.scrub_host("no address here", HOST), "no address here")
        self.assertEqual(api.scrub_host("unchanged", None), "unchanged")
        self.assertEqual(api.scrub_host("unchanged", ""), "unchanged")


class _FakeContent:
    async def iter_chunked(self, size):
        yield json.dumps(
            {"data": [[988, 11665, 11800, 1360], [989, 11665, 4854, 560]]}
        ).encode()


class _FakeResponse:
    status = 200
    content = _FakeContent()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def get(self, url, **kwargs):
        return _FakeResponse()


class TestDebugLogging(unittest.TestCase):
    def test_fetch_logs_request_and_summary_at_debug(self):
        client = api.EyedroClient(_FakeSession(), HOST, 8080, timeout=5)
        with self.assertLogs("api", level="DEBUG") as logs:
            readings = asyncio.run(client.async_fetch())
        self.assertEqual(len(readings), 2)
        text = "\n".join(logs.output)
        self.assertIn("GET http://", text)
        self.assertIn("2 channel(s)", text)
        self.assertIn("total 1920 W", text)
        # Nothing above debug: enabling debug is the user's choice.
        self.assertTrue(all(line.startswith("DEBUG") for line in logs.output))

    def test_energy_gap_skip_logs_at_debug(self):
        integrator = energy.EnergyIntegrator(max_gap_seconds=120)
        integrator.update(1000.0, 0.0)
        with self.assertLogs("energy", level="DEBUG") as logs:
            integrator.update(1000.0, 3600.0)  # 1 h gap: not counted
        self.assertIn("gap skipped", "\n".join(logs.output).lower())
        self.assertEqual(integrator.imported_kwh, 0.0)

    def test_energy_restore_logs_totals_at_debug(self):
        integrator = energy.EnergyIntegrator()
        with self.assertLogs("energy", level="DEBUG") as logs:
            integrator.restore(imported_kwh=12.5, exported_kwh=1.25, net_kwh=11.25)
        text = "\n".join(logs.output)
        self.assertIn("restored", text)
        self.assertIn("12.500", text)


if __name__ == "__main__":
    unittest.main()
