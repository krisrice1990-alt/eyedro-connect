"""Local cost accumulation from imported/exported energy deltas.

Pure module (no Home Assistant imports) so the math is unit-testable,
like energy.py. This is the local equivalent of the MyEyedro cloud
bill/cost view: the user enters the price per kWh from their electric
bill (the cloud does not pull rates automatically either — the user
types them into the portal), and cost is accumulated on-device from
the same imported/exported kWh deltas the energy sensors integrate.

Rate plans mirror the MyEyedro cloud bill profile, calculated
locally — or leave prices unset and use Home Assistant's Energy
dashboard cost instead; the user's choice:
- ``flat``: one import price.
- ``time_of_use``: peak price during peak hours (local time,
  start inclusive, end exclusive, may wrap past midnight),
  off-peak otherwise; optional weekend all-off-peak.
- ``tiered``: first ``tier_threshold_kwh`` imported kWh each month
  at the import price, above that at ``tier2_price``. A delta
  crossing the tier boundary is split at the boundary.
- Optional fixed ``daily_charge`` added once per local day to cost
  today and this month (the bill's basic/service charge).
- Optional ``billing_day`` (1-28, default 1): cost this month and
  the tier counter reset on that day of the month — the utility
  bill date — instead of the 1st.
- Optional ``tax_percent`` (default 0): taxes/fees added on top of
  the net energy cost (after export credit) plus the daily charge,
  in cost today / this month / per hour. Entered prices are assumed
  to exclude tax; if a bill's rates already include it, leave 0.
- Optional seasonal prices: summer runs from ``summer_start_month``
  until ``winter_start_month``, winter the rest of the year. A
  seasonal price above 0 overrides the matching base price (flat
  import, or TOU peak/off-peak); 0 keeps the base price. Tiered
  plans always use the base prices. Rates are user-entered from
  their bill/utility site — no presets are baked in, they go stale.
Each poll's energy delta is priced by the plan active at that time.

Rules:
- Cost today / this month accumulate the priced imported delta
  minus ``exported_delta * export_price``. Export price defaults to
  the current import price (net metering) when not set; set it to 0
  for no export credit.
- Periods are local calendar day / billing cycle. The first update in a new
  period resets that period to zero before adding. A poll interval
  straddling midnight is counted in the new period (at most one poll
  interval of energy; the alternative — splitting — would need the
  crossing instant, which a 10 s poll does not justify).
- ``restore()`` seeds a period total saved before a restart, but only
  if it belongs to the current period; yesterday's "cost today" is
  discarded, never carried into today.
- Changing the price in options does not rewrite past accumulation:
  cost already counted stays at the old price, new energy uses the
  new price. That matches a utility rate change mid-period.
- Offline gaps add nothing, because the energy integrator adds
  nothing for them, so the deltas fed here are zero.
"""

from __future__ import annotations

from datetime import datetime, timedelta


def _day_key(now: datetime) -> str:
    return now.strftime("%Y-%m-%d")


def _month_key(now: datetime) -> str:
    return now.strftime("%Y-%m")


class CostTracker:
    """Accumulate cost today / this month from energy deltas."""

    def __init__(
        self,
        import_price: float,
        export_price: float | None = None,
        *,
        plan_type: str = "flat",
        peak_price: float = 0.0,
        offpeak_price: float = 0.0,
        peak_start_hour: int = 17,
        peak_end_hour: int = 21,
        weekend_offpeak: bool = False,
        tier_threshold_kwh: float = 0.0,
        tier2_price: float = 0.0,
        daily_charge: float = 0.0,
        billing_day: int = 1,
        tax_percent: float = 0.0,
        summer_start_month: int = 6,
        winter_start_month: int = 11,
        summer_import_price: float = 0.0,
        winter_import_price: float = 0.0,
        summer_peak_price: float = 0.0,
        summer_offpeak_price: float = 0.0,
        winter_peak_price: float = 0.0,
        winter_offpeak_price: float = 0.0,
    ) -> None:
        self.import_price = max(0.0, float(import_price))
        self._export_price_set = export_price is not None
        self.export_price = (
            self.import_price
            if export_price is None
            else max(0.0, float(export_price))
        )
        self.plan_type = (
            plan_type if plan_type in ("flat", "time_of_use", "tiered")
            else "flat"
        )
        self.peak_price = max(0.0, float(peak_price))
        self.offpeak_price = max(0.0, float(offpeak_price))
        self.peak_start_hour = int(peak_start_hour) % 24
        self.peak_end_hour = int(peak_end_hour) % 24
        self.weekend_offpeak = bool(weekend_offpeak)
        self.tier_threshold_kwh = max(0.0, float(tier_threshold_kwh))
        self.tier2_price = max(0.0, float(tier2_price))
        self.daily_charge = max(0.0, float(daily_charge))
        # 1-28 so every month has the day (no Feb 30th billing date).
        self.billing_day = min(28, max(1, int(billing_day)))
        self.tax_percent = max(0.0, float(tax_percent))
        self.summer_start_month = min(12, max(1, int(summer_start_month)))
        self.winter_start_month = min(12, max(1, int(winter_start_month)))
        self.summer_import_price = max(0.0, float(summer_import_price))
        self.winter_import_price = max(0.0, float(winter_import_price))
        self.summer_peak_price = max(0.0, float(summer_peak_price))
        self.summer_offpeak_price = max(0.0, float(summer_offpeak_price))
        self.winter_peak_price = max(0.0, float(winter_peak_price))
        self.winter_offpeak_price = max(0.0, float(winter_offpeak_price))
        self.cost_today = 0.0
        self.cost_month = 0.0
        self.tier_kwh_used = 0.0
        self._day: str | None = None
        self._month: str | None = None
        self._daily_charge_day: str | None = None
        self._restored_today = False
        self._restored_month = False

    @property
    def enabled(self) -> bool:
        """Cost sensors only exist when a plan price is set."""
        if self.plan_type == "time_of_use":
            return any(
                price > 0
                for price in (
                    self.peak_price, self.offpeak_price,
                    self.summer_peak_price, self.summer_offpeak_price,
                    self.winter_peak_price, self.winter_offpeak_price,
                )
            )
        if self.plan_type == "flat":
            return any(
                price > 0
                for price in (
                    self.import_price,
                    self.summer_import_price,
                    self.winter_import_price,
                )
            )
        return self.import_price > 0

    @property
    def day_key(self) -> str | None:
        return self._day

    @property
    def month_key(self) -> str | None:
        return self._month

    @property
    def daily_charge_applied(self) -> bool:
        return self._daily_charge_day is not None and (
            self._daily_charge_day == self._day
        )

    @property
    def seasonal_enabled(self) -> bool:
        return self.summer_start_month != self.winter_start_month and any(
            price > 0
            for price in (
                self.summer_import_price, self.winter_import_price,
                self.summer_peak_price, self.summer_offpeak_price,
                self.winter_peak_price, self.winter_offpeak_price,
            )
        )

    def season(self, now: datetime) -> str:
        """``"summer"`` from summer start month until winter start."""
        start, end, month = (
            self.summer_start_month, self.winter_start_month, now.month
        )
        if start == end:
            return "summer"
        if start < end:
            return "summer" if start <= month < end else "winter"
        return "summer" if month >= start or month < end else "winter"

    def _seasonal(self, summer: float, winter: float, base: float,
                  now: datetime) -> float:
        if not self.seasonal_enabled:
            return base
        override = summer if self.season(now) == "summer" else winter
        return override if override > 0 else base

    def billing_period_start(self, now: datetime) -> datetime:
        """Local midnight the current billing cycle started."""
        if now.day >= self.billing_day:
            start = now.replace(day=self.billing_day)
        elif now.month == 1:
            start = now.replace(
                year=now.year - 1, month=12, day=self.billing_day
            )
        else:
            start = now.replace(
                month=now.month - 1, day=self.billing_day
            )
        return start.replace(hour=0, minute=0, second=0, microsecond=0)

    def billing_period_key(self, now: datetime) -> str:
        # Default billing day 1 keeps the pre-existing "YYYY-MM" key
        # so restored totals from older versions still match.
        if self.billing_day == 1:
            return _month_key(now)
        return self.billing_period_start(now).strftime("%Y-%m-%d")

    def is_peak(self, now: datetime) -> bool:
        if self.weekend_offpeak and now.weekday() >= 5:
            return False
        start, end, hour = (
            self.peak_start_hour, self.peak_end_hour, now.hour
        )
        if start == end:
            return False
        if start < end:
            return start <= hour < end
        return hour >= start or hour < end

    def current_import_price(self, now: datetime) -> float:
        """Import price in effect now, before tax."""
        if self.plan_type == "time_of_use":
            if self.is_peak(now):
                return self._seasonal(
                    self.summer_peak_price, self.winter_peak_price,
                    self.peak_price, now,
                )
            return self._seasonal(
                self.summer_offpeak_price, self.winter_offpeak_price,
                self.offpeak_price, now,
            )
        if self.plan_type == "tiered":
            if (
                self.tier_threshold_kwh > 0
                and self.tier_kwh_used >= self.tier_threshold_kwh
            ):
                return self.tier2_price
            return self.import_price
        return self._seasonal(
            self.summer_import_price, self.winter_import_price,
            self.import_price, now,
        )

    def current_rate(self, now: datetime) -> float:
        """Effective import price now, including tax/fees percent."""
        return self.current_import_price(now) * (1 + self.tax_percent / 100)

    def next_rate_change(self, now: datetime) -> datetime | None:
        """Next instant the import price changes, if time-based.

        Covers TOU peak boundaries and seasonal switch months.
        Tier crossings depend on usage, not time, so tiered and
        plain flat plans return None.
        """
        if self.plan_type == "tiered":
            return None
        if self.plan_type == "flat" and not self.seasonal_enabled:
            return None
        current = self.current_import_price(now)
        candidates: list[datetime] = []
        if self.plan_type == "time_of_use":
            # Peak status flips within a week at most (weekend rule).
            candidate = now.replace(minute=0, second=0, microsecond=0)
            for _ in range(24 * 9):
                candidate += timedelta(hours=1)
                if self.current_import_price(candidate) != current:
                    candidates.append(candidate)
                    break
        if self.seasonal_enabled:
            for month in (self.summer_start_month,
                          self.winter_start_month):
                for year in (now.year, now.year + 1):
                    start = now.replace(
                        year=year, month=month, day=1,
                        hour=0, minute=0, second=0, microsecond=0,
                    )
                    if start > now and (
                        self.current_import_price(start) != current
                    ):
                        candidates.append(start)
        return min(candidates) if candidates else None

    def _price_imported(self, delta_kwh: float, now: datetime) -> float:
        if self.plan_type == "tiered" and self.tier_threshold_kwh > 0:
            remaining = max(
                0.0, self.tier_threshold_kwh - self.tier_kwh_used
            )
            first = min(delta_kwh, remaining)
            return (
                first * self.import_price
                + (delta_kwh - first) * self.tier2_price
            )
        return delta_kwh * self.current_import_price(now)

    def restore(
        self,
        *,
        cost_today: float | None = None,
        day_key: str | None = None,
        cost_month: float | None = None,
        month_key: str | None = None,
        tier_kwh_used: float | None = None,
        daily_charge_applied: bool = False,
        now: datetime,
    ) -> None:
        """Seed period totals saved before a restart, if still current."""
        if cost_today is not None and not self._restored_today:
            self._restored_today = True
            if day_key == _day_key(now):
                self.cost_today = float(cost_today)
                self._day = day_key
                if daily_charge_applied:
                    self._daily_charge_day = day_key
        if cost_month is not None and not self._restored_month:
            self._restored_month = True
            if month_key == self.billing_period_key(now):
                self.cost_month = float(cost_month)
                self._month = month_key
                if tier_kwh_used is not None:
                    self.tier_kwh_used = max(0.0, float(tier_kwh_used))

    def update(
        self,
        imported_delta_kwh: float,
        exported_delta_kwh: float,
        now: datetime,
    ) -> float:
        """Add one poll interval's energy deltas; return cost added."""
        day = _day_key(now)
        month = self.billing_period_key(now)
        if self._day != day:
            self._day = day
            self.cost_today = 0.0
        if self._month != month:
            self._month = month
            self.cost_month = 0.0
            self.tier_kwh_used = 0.0
        imported = max(0.0, imported_delta_kwh)
        exported = max(0.0, exported_delta_kwh)
        export_price = (
            self.export_price
            if self._export_price_set
            else self.current_import_price(now)
        )
        added = self._price_imported(imported, now) - exported * export_price
        self.tier_kwh_used += imported
        if self.daily_charge > 0 and self._daily_charge_day != day:
            self._daily_charge_day = day
            added += self.daily_charge
        # Taxes/fees on the net subtotal (energy after export credit
        # plus daily charge); entered prices exclude tax.
        added *= 1 + self.tax_percent / 100
        self.cost_today += added
        self.cost_month += added
        return added

    def cost_per_hour(
        self, total_power_w: float, now: datetime | None = None
    ) -> float:
        """Current cost rate: importing costs, exporting earns."""
        if now is None:
            now = datetime.now().astimezone()
        kw = total_power_w / 1000.0
        tax = 1 + self.tax_percent / 100
        if kw >= 0:
            return kw * self.current_import_price(now) * tax
        export_price = (
            self.export_price
            if self._export_price_set
            else self.current_import_price(now)
        )
        return kw * export_price * tax
