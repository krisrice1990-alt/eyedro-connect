"""Tests for whole-device aggregates (the YAML workaround's entities).

The community YAML hard-coded 2 channels:
- total power kW:      (data[0][3] + data[1][3]) / 1000
- total current A:     (data[0][2] + data[1][2]) / 1000
- average voltage V:   (data[0][1] + data[1][1]) / 200
- average PF %:        (data[0][0] + data[1][0]) / 20

These tests check the integration's aggregates reproduce those formulas
exactly for 2 channels and generalise to 1/3/4 channels.
"""

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _load import load  # noqa: E402

api = load("api")


def aggregate(rows):
    return api.aggregate_readings(api.parse_getdata({"data": rows}))


class TestAggregates(unittest.TestCase):
    def test_two_channels_match_yaml_formulas(self):
        rows = [[988, 11665, 11800, 1360], [989, 11665, 4854, 560]]
        result = aggregate(rows)
        # YAML total power was kW; integration total power is W.
        self.assertAlmostEqual(
            result.total_power_w / 1000.0,
            (rows[0][3] + rows[1][3]) / 1000.0,
        )
        self.assertEqual(result.total_power_w, 1920.0)
        self.assertAlmostEqual(
            result.total_current_a, (rows[0][2] + rows[1][2]) / 1000.0
        )
        self.assertAlmostEqual(result.total_current_a, 16.654)
        self.assertAlmostEqual(
            result.average_voltage_v, (rows[0][1] + rows[1][1]) / 200.0
        )
        self.assertAlmostEqual(result.average_voltage_v, 116.65)
        self.assertAlmostEqual(
            result.average_power_factor_percent,
            (rows[0][0] + rows[1][0]) / 20.0,
        )
        self.assertAlmostEqual(result.average_power_factor_percent, 98.85)

    def test_single_channel(self):
        result = aggregate([[950, 24000, 10000, -2280]])
        self.assertEqual(result.total_power_w, -2280.0)
        self.assertAlmostEqual(result.total_current_a, 10.0)
        self.assertAlmostEqual(result.average_voltage_v, 240.0)
        self.assertAlmostEqual(result.average_power_factor_percent, 95.0)

    def test_three_channels_node_red_style(self):
        # Node-RED flow in the thread exposed channels 1-3 individually;
        # aggregates must cover all three, not stop at two.
        rows = [
            [1000, 12000, 1000, 120],
            [900, 12100, 2000, 218],
            [800, 11900, 3000, 286],
        ]
        result = aggregate(rows)
        self.assertEqual(result.total_power_w, 624.0)
        self.assertAlmostEqual(result.total_current_a, 6.0)
        self.assertAlmostEqual(result.average_voltage_v, 120.0)
        self.assertAlmostEqual(result.average_power_factor_percent, 90.0)

    def test_four_channels(self):
        row = [990, 23000, 5000, 1138]
        result = aggregate([row, row, row, row])
        self.assertEqual(result.total_power_w, 4552.0)
        self.assertAlmostEqual(result.total_current_a, 20.0)
        self.assertAlmostEqual(result.average_voltage_v, 230.0)
        self.assertAlmostEqual(result.average_power_factor_percent, 99.0)

    def test_negative_watts_export_aggregates(self):
        # One leg importing, one exporting (solar): totals are signed,
        # current still sums, averages still mean.
        rows = [[980, 12000, 5000, 588], [990, 12000, 10000, -1188]]
        result = aggregate(rows)
        self.assertEqual(result.total_power_w, -600.0)
        self.assertAlmostEqual(result.total_current_a, 15.0)
        self.assertAlmostEqual(result.average_voltage_v, 120.0)
        self.assertAlmostEqual(result.average_power_factor_percent, 98.5)

    def test_legacy_five_field_rows_aggregate(self):
        result = aggregate([[988, 11665, 11800, 1360, 0], [989, 11665, 4854, 560, 7]])
        self.assertEqual(result.total_power_w, 1920.0)
        self.assertAlmostEqual(result.average_power_factor_percent, 98.85)

    def test_no_channels_returns_none(self):
        self.assertIsNone(api.aggregate_readings([]))


if __name__ == "__main__":
    unittest.main()
