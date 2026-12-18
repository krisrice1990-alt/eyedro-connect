"""High-power threshold: crossing, hysteresis, cooldown."""

import unittest

from tests._load import load

alerts = load("alerts")
ThresholdMonitor = alerts.ThresholdMonitor


class TestThresholdMonitor(unittest.TestCase):
    def test_disabled_at_zero(self):
        monitor = ThresholdMonitor(0)
        self.assertFalse(monitor.enabled)
        self.assertIsNone(monitor.update(99999, now=0))
        self.assertFalse(monitor.is_on)

    def test_crossing_and_clearing(self):
        monitor = ThresholdMonitor(5000)
        self.assertIsNone(monitor.update(4000, now=0))
        self.assertEqual(monitor.update(5000, now=10), "on")
        self.assertTrue(monitor.is_on)
        self.assertIsNone(monitor.update(6000, now=20))
        self.assertEqual(monitor.update(4000, now=30), "off")
        self.assertFalse(monitor.is_on)

    def test_hysteresis_no_flap(self):
        monitor = ThresholdMonitor(5000)  # clears below 4750
        monitor.update(5100, now=0)
        # Hovering just under the threshold stays on.
        self.assertIsNone(monitor.update(4900, now=10))
        self.assertIsNone(monitor.update(4760, now=20))
        self.assertTrue(monitor.is_on)
        self.assertEqual(monitor.update(4749, now=30), "off")

    def test_event_cooldown(self):
        monitor = ThresholdMonitor(5000, cooldown_seconds=60)
        monitor.update(6000, now=0)
        self.assertTrue(monitor.event_due(now=0))
        monitor.update(0, now=10)
        monitor.update(6000, now=20)
        self.assertFalse(monitor.event_due(now=20))
        monitor.update(0, now=30)
        monitor.update(6000, now=61)
        self.assertTrue(monitor.event_due(now=61))


if __name__ == "__main__":
    unittest.main()
