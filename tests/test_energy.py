"""Tests for energy integration math, gap handling, and restore."""

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _load import load  # noqa: E402

energy = load("energy")
EnergyIntegrator = energy.EnergyIntegrator


class TestEnergyIntegrator(unittest.TestCase):
    def test_first_sample_counts_nothing(self):
        integrator = EnergyIntegrator()
        integrator.update(1000, now=0)
        self.assertEqual(integrator.imported_kwh, 0.0)
        self.assertEqual(integrator.exported_kwh, 0.0)

    def test_steady_import_one_hour(self):
        # 1000 W for 3600 s in 30 s steps = exactly 1 kWh.
        integrator = EnergyIntegrator(max_gap_seconds=120)
        for step in range(121):
            integrator.update(1000, now=step * 30)
        self.assertAlmostEqual(integrator.imported_kwh, 1.0, places=9)
        self.assertEqual(integrator.exported_kwh, 0.0)

    def test_steady_export(self):
        integrator = EnergyIntegrator(max_gap_seconds=120)
        for step in range(121):
            integrator.update(-500, now=step * 30)
        self.assertAlmostEqual(integrator.exported_kwh, 0.5, places=9)
        self.assertEqual(integrator.imported_kwh, 0.0)

    def test_trapezoidal_ramp(self):
        # 0 W -> 1000 W over 60 s: average 500 W for 60 s.
        integrator = EnergyIntegrator(max_gap_seconds=120)
        integrator.update(0, now=0)
        integrator.update(1000, now=60)
        self.assertAlmostEqual(
            integrator.imported_kwh, 500 * 60 / 3_600_000, places=12
        )

    def test_sign_change_does_not_net_import_against_export(self):
        # +1000 W -> -1000 W over 60 s crosses zero at 30 s. Each side is
        # a triangle: 0.5 * 1000 W * 30 s. Both totals grow by that much,
        # neither nets out, and net energy is unchanged overall.
        integrator = EnergyIntegrator(max_gap_seconds=120)
        integrator.update(1000, now=0)
        integrator.update(-1000, now=60)
        expected = 0.5 * 1000 * 30 / 3_600_000
        self.assertAlmostEqual(integrator.imported_kwh, expected, places=12)
        self.assertAlmostEqual(integrator.exported_kwh, expected, places=12)
        self.assertAlmostEqual(integrator.net_kwh, 0.0, places=12)

    def test_zero_power_adds_nothing(self):
        integrator = EnergyIntegrator(max_gap_seconds=120)
        integrator.update(0, now=0)
        integrator.update(0, now=60)
        self.assertEqual(integrator.imported_kwh, 0.0)
        self.assertEqual(integrator.exported_kwh, 0.0)

    def test_offline_gap_not_counted(self):
        integrator = EnergyIntegrator(max_gap_seconds=120)
        integrator.update(1000, now=0)
        integrator.update(1000, now=30)  # 30 s counted
        integrator.update(1000, now=30 + 3600)  # 1 h outage: not counted
        integrator.update(1000, now=30 + 3600 + 30)  # counting resumes
        expected = 1000 * 60 / 3_600_000
        self.assertAlmostEqual(integrator.imported_kwh, expected, places=12)

    def test_gap_exactly_at_limit_counted_over_limit_not(self):
        integrator = EnergyIntegrator(max_gap_seconds=120)
        integrator.update(1000, now=0)
        integrator.update(1000, now=120)
        counted = integrator.imported_kwh
        self.assertGreater(counted, 0)
        integrator.update(1000, now=120 + 121)
        self.assertEqual(integrator.imported_kwh, counted)

    def test_non_positive_dt_ignored(self):
        integrator = EnergyIntegrator(max_gap_seconds=120)
        integrator.update(1000, now=100)
        integrator.update(1000, now=100)  # same instant
        integrator.update(1000, now=50)  # clock step backwards
        self.assertEqual(integrator.imported_kwh, 0.0)

    def test_restore_seeds_totals_and_skips_restart_gap(self):
        integrator = EnergyIntegrator(max_gap_seconds=120)
        integrator.restore(imported_kwh=12.5, exported_kwh=3.25)
        self.assertEqual(integrator.imported_kwh, 12.5)
        self.assertEqual(integrator.exported_kwh, 3.25)
        # First sample after restart is a fresh baseline, however much
        # wall-clock time passed while HA was down.
        integrator.update(1000, now=1_000_000)
        integrator.update(1000, now=1_000_030)
        self.assertAlmostEqual(
            integrator.imported_kwh, 12.5 + 1000 * 30 / 3_600_000, places=12
        )

    def test_restore_each_direction_once(self):
        integrator = EnergyIntegrator()
        integrator.restore(imported_kwh=10.0)
        integrator.restore(imported_kwh=99.0)  # second seed ignored
        integrator.restore(exported_kwh=2.0)
        self.assertEqual(integrator.imported_kwh, 10.0)
        self.assertEqual(integrator.exported_kwh, 2.0)

    def test_restore_ignores_non_positive_values(self):
        integrator = EnergyIntegrator()
        integrator.restore(imported_kwh=0, exported_kwh=-5)
        self.assertEqual(integrator.imported_kwh, 0.0)
        self.assertEqual(integrator.exported_kwh, 0.0)

    def test_totals_never_decrease(self):
        integrator = EnergyIntegrator(max_gap_seconds=120)
        samples = [(1000, 0), (-2000, 30), (0, 60), (500, 90), (-500, 120)]
        last_imported = last_exported = 0.0
        for power, now in samples:
            integrator.update(power, now=now)
            self.assertGreaterEqual(integrator.imported_kwh, last_imported)
            self.assertGreaterEqual(integrator.exported_kwh, last_exported)
            last_imported = integrator.imported_kwh
            last_exported = integrator.exported_kwh


class TestNetTotalEnergy(unittest.TestCase):
    """Net total energy: the YAML Riemann-sum "total energy" sensor.

    Integrated from signed total power, so it rises while importing and
    falls while exporting. It is a plain ``total``, never
    ``total_increasing``.
    """

    def test_net_rises_importing_falls_exporting(self):
        integrator = EnergyIntegrator(max_gap_seconds=120)
        for step in range(121):  # +1000 W for 1 h
            integrator.update(1000, now=step * 30)
        self.assertAlmostEqual(integrator.net_kwh, 1.0, places=9)
        for step in range(121, 241):  # then -500 W
            integrator.update(-500, now=step * 30)
        # The first 30 s step goes +1000 -> -500 (signed trapezoid,
        # average +250 W); the remaining 119 steps are -500 W each.
        expected = (
            1.0 + 250 * 30 / 3_600_000 - 500 * 119 * 30 / 3_600_000
        )
        self.assertAlmostEqual(integrator.net_kwh, expected, places=9)
        self.assertLess(integrator.net_kwh, 1.0)

    def test_net_can_go_negative(self):
        integrator = EnergyIntegrator(max_gap_seconds=120)
        for step in range(121):  # -1000 W for 1 h, solar surplus home
            integrator.update(-1000, now=step * 30)
        self.assertAlmostEqual(integrator.net_kwh, -1.0, places=9)
        self.assertAlmostEqual(integrator.exported_kwh, 1.0, places=9)
        self.assertEqual(integrator.imported_kwh, 0.0)

    def test_net_equals_imported_minus_exported(self):
        integrator = EnergyIntegrator(max_gap_seconds=120)
        samples = [(1000, 0), (-2000, 30), (0, 60), (500, 90), (-500, 120),
                   (1500, 150), (-1500, 180)]
        for power, now in samples:
            integrator.update(power, now=now)
            self.assertAlmostEqual(
                integrator.net_kwh,
                integrator.imported_kwh - integrator.exported_kwh,
                places=12,
            )

    def test_net_offline_gap_not_counted(self):
        integrator = EnergyIntegrator(max_gap_seconds=120)
        integrator.update(1000, now=0)
        integrator.update(1000, now=30)
        integrator.update(1000, now=30 + 3600)  # outage: not counted
        integrator.update(-1000, now=30 + 3600 + 30)  # export resumes
        # +1000 W for 30 s, then a +1000 -> -1000 ramp (net zero).
        self.assertAlmostEqual(
            integrator.net_kwh, 1000 * 30 / 3_600_000, places=12
        )

    def test_net_restore_including_negative_and_zero(self):
        integrator = EnergyIntegrator(max_gap_seconds=120)
        integrator.restore(net_kwh=-4.25)
        self.assertEqual(integrator.net_kwh, -4.25)
        integrator.restore(net_kwh=99.0)  # second seed ignored
        self.assertEqual(integrator.net_kwh, -4.25)
        # Restart gap is not integrated.
        integrator.update(1000, now=1_000_000)
        integrator.update(1000, now=1_000_030)
        self.assertAlmostEqual(
            integrator.net_kwh,
            -4.25 + 1000 * 30 / 3_600_000,
            places=12,
        )

        zero = EnergyIntegrator()
        zero.restore(net_kwh=0.0)
        self.assertEqual(zero.net_kwh, 0.0)

    def test_restore_all_three_totals(self):
        integrator = EnergyIntegrator()
        integrator.restore(imported_kwh=12.5, exported_kwh=3.25, net_kwh=9.25)
        self.assertEqual(integrator.imported_kwh, 12.5)
        self.assertEqual(integrator.exported_kwh, 3.25)
        self.assertEqual(integrator.net_kwh, 9.25)


if __name__ == "__main__":
    unittest.main()
