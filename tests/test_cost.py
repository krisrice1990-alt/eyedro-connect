"""Cost accumulation: periods, reset, restore, export price."""

import unittest
from datetime import datetime, timedelta, timezone

from tests._load import load

cost = load("cost")
CostTracker = cost.CostTracker

TZ = timezone(timedelta(hours=-3, minutes=-30))


def at(day, hour=12, month=12, year=2026):
    return datetime(year, month, day, hour, tzinfo=TZ)


class TestCostTracker(unittest.TestCase):
    def test_disabled_without_price(self):
        self.assertFalse(CostTracker(0).enabled)
        self.assertTrue(CostTracker(0.145).enabled)

    def test_accumulates_today_and_month(self):
        tracker = CostTracker(0.20)
        tracker.update(10.0, 0.0, at(18))
        tracker.update(5.0, 0.0, at(18, hour=13))
        self.assertAlmostEqual(tracker.cost_today, 3.0)
        self.assertAlmostEqual(tracker.cost_month, 3.0)

    def test_export_defaults_to_import_price(self):
        tracker = CostTracker(0.20)
        tracker.update(10.0, 4.0, at(18))
        self.assertAlmostEqual(tracker.cost_today, 1.2)

    def test_export_price_zero_no_credit(self):
        tracker = CostTracker(0.20, export_price=0)
        tracker.update(10.0, 4.0, at(18))
        self.assertAlmostEqual(tracker.cost_today, 2.0)

    def test_day_reset_keeps_month(self):
        tracker = CostTracker(0.20)
        tracker.update(10.0, 0.0, at(18))
        tracker.update(1.0, 0.0, at(19, hour=0))
        self.assertAlmostEqual(tracker.cost_today, 0.2)
        self.assertAlmostEqual(tracker.cost_month, 2.2)

    def test_month_reset(self):
        tracker = CostTracker(0.20)
        tracker.update(10.0, 0.0, at(31))
        tracker.update(1.0, 0.0, at(1, hour=0, month=1, year=2027))
        self.assertAlmostEqual(tracker.cost_today, 0.2)
        self.assertAlmostEqual(tracker.cost_month, 0.2)

    def test_restore_current_period_only(self):
        tracker = CostTracker(0.20)
        tracker.restore(
            cost_today=1.50,
            day_key="2026-12-18",
            cost_month=40.0,
            month_key="2026-12",
            now=at(18),
        )
        self.assertAlmostEqual(tracker.cost_today, 1.50)
        self.assertAlmostEqual(tracker.cost_month, 40.0)
        tracker.update(1.0, 0.0, at(18, hour=13))
        self.assertAlmostEqual(tracker.cost_today, 1.70)

    def test_restore_stale_period_discarded(self):
        tracker = CostTracker(0.20)
        tracker.restore(
            cost_today=9.99,
            day_key="2026-12-17",
            cost_month=99.0,
            month_key="2026-11",
            now=at(18),
        )
        self.assertEqual(tracker.cost_today, 0.0)
        self.assertEqual(tracker.cost_month, 0.0)

    def test_cost_per_hour_import_and_export(self):
        tracker = CostTracker(0.20, export_price=0.10)
        self.assertAlmostEqual(tracker.cost_per_hour(2000), 0.40)
        self.assertAlmostEqual(tracker.cost_per_hour(-2000), -0.20)
        self.assertAlmostEqual(tracker.cost_per_hour(0), 0.0)

    def test_negative_deltas_ignored(self):
        tracker = CostTracker(0.20)
        tracker.update(-5.0, -5.0, at(18))
        self.assertEqual(tracker.cost_today, 0.0)


class TestRatePlans(unittest.TestCase):
    def tou(self, **kw):
        return CostTracker(
            0, plan_type="time_of_use", peak_price=0.30,
            offpeak_price=0.10, peak_start_hour=17, peak_end_hour=21,
            **kw,
        )

    def test_tou_boundary_start_inclusive_end_exclusive(self):
        # 2026-12-18 is a Friday.
        tracker = self.tou()
        self.assertTrue(tracker.enabled)
        tracker.update(10.0, 0.0, at(18, hour=16))   # off-peak
        tracker.update(10.0, 0.0, at(18, hour=17))   # peak starts
        tracker.update(10.0, 0.0, at(18, hour=20))   # still peak
        tracker.update(10.0, 0.0, at(18, hour=21))   # peak ended
        self.assertAlmostEqual(tracker.cost_today, 1 + 3 + 3 + 1)
        self.assertAlmostEqual(
            tracker.cost_per_hour(1000, at(18, hour=18)), 0.30
        )
        self.assertAlmostEqual(
            tracker.cost_per_hour(1000, at(18, hour=22)), 0.10
        )

    def test_tou_weekend_all_offpeak(self):
        # 2026-12-19 is a Saturday.
        tracker = self.tou(weekend_offpeak=True)
        tracker.update(10.0, 0.0, at(19, hour=18))
        self.assertAlmostEqual(tracker.cost_today, 1.0)
        tracker2 = self.tou()
        tracker2.update(10.0, 0.0, at(19, hour=18))
        self.assertAlmostEqual(tracker2.cost_today, 3.0)

    def test_tou_export_defaults_to_current_price(self):
        tracker = self.tou()
        tracker.update(0.0, 10.0, at(18, hour=18))
        self.assertAlmostEqual(tracker.cost_today, -3.0)

    def test_tiered_crossing_split_and_month_reset(self):
        tracker = CostTracker(
            0.10, plan_type="tiered", tier_threshold_kwh=100,
            tier2_price=0.25,
        )
        tracker.update(90.0, 0.0, at(18))
        tracker.update(20.0, 0.0, at(18, hour=13))  # 10 @.10 + 10 @.25
        self.assertAlmostEqual(tracker.cost_month, 9 + 1 + 2.5)
        self.assertAlmostEqual(tracker.tier_kwh_used, 110.0)
        tracker.update(10.0, 0.0, at(1, hour=0, month=1, year=2027))
        self.assertAlmostEqual(tracker.tier_kwh_used, 10.0)
        self.assertAlmostEqual(tracker.cost_month, 1.0)

    def test_tiered_restore_counter(self):
        tracker = CostTracker(
            0.10, plan_type="tiered", tier_threshold_kwh=100,
            tier2_price=0.25,
        )
        tracker.restore(
            cost_month=20.0, month_key="2026-12",
            tier_kwh_used=95.0, now=at(18),
        )
        tracker.update(10.0, 0.0, at(18, hour=13))  # 5 @.10 + 5 @.25
        self.assertAlmostEqual(tracker.cost_month, 20 + 0.5 + 1.25)
        stale = CostTracker(
            0.10, plan_type="tiered", tier_threshold_kwh=100,
            tier2_price=0.25,
        )
        stale.restore(
            cost_month=20.0, month_key="2026-11",
            tier_kwh_used=95.0, now=at(18),
        )
        self.assertEqual(stale.tier_kwh_used, 0.0)

    def test_daily_charge_once_per_day_and_restore(self):
        tracker = CostTracker(0.20, daily_charge=0.50)
        tracker.update(10.0, 0.0, at(18))
        tracker.update(10.0, 0.0, at(18, hour=13))
        self.assertAlmostEqual(tracker.cost_today, 4.5)
        tracker.update(10.0, 0.0, at(19, hour=0))
        self.assertAlmostEqual(tracker.cost_today, 2.5)
        self.assertAlmostEqual(tracker.cost_month, 7.0)
        restored = CostTracker(0.20, daily_charge=0.50)
        restored.restore(
            cost_today=4.5, day_key="2026-12-18",
            daily_charge_applied=True, now=at(18, hour=14),
        )
        restored.update(10.0, 0.0, at(18, hour=15))
        self.assertAlmostEqual(restored.cost_today, 6.5)  # no double charge

    def test_flat_unchanged_with_plan_defaults(self):
        tracker = CostTracker(0.20, export_price=0.10)
        tracker.update(10.0, 4.0, at(18, hour=18))
        self.assertAlmostEqual(tracker.cost_today, 1.6)
        self.assertEqual(tracker.plan_type, "flat")


class TestBillingTaxSeasonal(unittest.TestCase):
    def test_billing_day_reset_and_tier(self):
        tracker = CostTracker(
            0.10, plan_type="tiered", tier_threshold_kwh=100,
            tier2_price=0.25, billing_day=15,
        )
        tracker.update(90.0, 0.0, at(14))          # cycle from Nov 15
        self.assertEqual(tracker.month_key, "2026-11-15")
        tracker.update(10.0, 0.0, at(15, hour=0))  # new cycle resets
        self.assertEqual(tracker.month_key, "2026-12-15")
        self.assertAlmostEqual(tracker.cost_month, 1.0)
        self.assertAlmostEqual(tracker.tier_kwh_used, 10.0)
        # January before the 15th still belongs to the Dec 15 cycle.
        tracker.update(10.0, 0.0, at(10, month=1, year=2027))
        self.assertEqual(tracker.month_key, "2026-12-15")
        self.assertAlmostEqual(tracker.cost_month, 2.0)

    def test_billing_day_restore_current_and_stale(self):
        tracker = CostTracker(0.20, billing_day=15)
        tracker.restore(
            cost_month=40.0, month_key="2026-12-15", now=at(18)
        )
        self.assertAlmostEqual(tracker.cost_month, 40.0)
        stale = CostTracker(0.20, billing_day=15)
        stale.restore(
            cost_month=40.0, month_key="2026-11-15", now=at(18)
        )
        self.assertEqual(stale.cost_month, 0.0)
        # Default billing day keeps the old YYYY-MM key.
        self.assertEqual(CostTracker(0.2).billing_period_key(at(18)),
                         "2026-12")

    def test_tax_on_energy_daily_charge_and_per_hour(self):
        tracker = CostTracker(0.20, daily_charge=0.50, tax_percent=15)
        tracker.update(10.0, 0.0, at(18))  # (2.00 + 0.50) * 1.15
        self.assertAlmostEqual(tracker.cost_today, 2.875)
        self.assertAlmostEqual(tracker.cost_month, 2.875)
        self.assertAlmostEqual(
            tracker.cost_per_hour(1000, at(18)), 0.20 * 1.15
        )
        self.assertAlmostEqual(tracker.current_rate(at(18)), 0.23)
        # Export credit is netted before tax.
        net = CostTracker(0.20, export_price=0.10, tax_percent=10)
        net.update(10.0, 4.0, at(18))  # (2.00 - 0.40) * 1.10
        self.assertAlmostEqual(net.cost_today, 1.76)

    def test_current_rate_tou_boundary_and_next_change(self):
        tracker = CostTracker(
            0, plan_type="time_of_use", peak_price=0.30,
            offpeak_price=0.10, peak_start_hour=17, peak_end_hour=21,
        )
        # 2026-12-18 is a Friday.
        self.assertAlmostEqual(tracker.current_rate(at(18, hour=16)), 0.10)
        self.assertAlmostEqual(tracker.current_rate(at(18, hour=17)), 0.30)
        self.assertAlmostEqual(tracker.current_rate(at(18, hour=21)), 0.10)
        self.assertEqual(
            tracker.next_rate_change(at(18, hour=16)), at(18, hour=17)
        )
        self.assertEqual(
            tracker.next_rate_change(at(18, hour=18)), at(18, hour=21)
        )
        self.assertIsNone(CostTracker(0.20).next_rate_change(at(18)))

    def test_seasonal_flat_switch(self):
        tracker = CostTracker(
            0.20, summer_start_month=6, winter_start_month=11,
            summer_import_price=0.30, winter_import_price=0.12,
        )
        self.assertEqual(tracker.season(at(18)), "winter")
        self.assertAlmostEqual(tracker.current_rate(at(18)), 0.12)
        july = at(15, month=7)
        self.assertEqual(tracker.season(july), "summer")
        self.assertAlmostEqual(tracker.current_rate(july), 0.30)
        tracker.update(10.0, 0.0, july)
        self.assertAlmostEqual(tracker.cost_today, 3.0)
        self.assertEqual(
            tracker.next_rate_change(at(18)),
            at(1, hour=0, month=6, year=2027),
        )

    def test_seasonal_tou_and_tiered_uses_base(self):
        tracker = CostTracker(
            0, plan_type="time_of_use", peak_price=0.30,
            offpeak_price=0.10, peak_start_hour=17, peak_end_hour=21,
            summer_peak_price=0.40, winter_peak_price=0.25,
        )
        # December peak uses winter override; off-peak keeps base.
        self.assertAlmostEqual(tracker.current_rate(at(18, hour=18)), 0.25)
        self.assertAlmostEqual(tracker.current_rate(at(18, hour=12)), 0.10)
        tiered = CostTracker(
            0.10, plan_type="tiered", tier_threshold_kwh=100,
            tier2_price=0.25, summer_import_price=0.99,
            winter_import_price=0.99,
        )
        self.assertAlmostEqual(tiered.current_rate(at(18)), 0.10)

    def test_seasonal_only_price_enables(self):
        self.assertTrue(
            CostTracker(0, summer_import_price=0.30).enabled
        )
        self.assertFalse(CostTracker(0).enabled)


if __name__ == "__main__":
    unittest.main()
