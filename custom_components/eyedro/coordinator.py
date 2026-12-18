"""Data update coordinator for Eyedro.

One GET per poll, shared by every entity. Parallel/multiple requests have
been reported to crash a device's local API, so nothing else in this
integration talks to the device.

Debugging: enable debug logging for the integration (Settings ->
Devices & services -> Eyedro -> three-dot menu -> Enable debug
logging) and every poll logs one summary line here, plus the request
line from api.py. Failures log at debug with the backoff; Home
Assistant itself already logs the first failure, so repeating it at
warning every poll would just be duplicate noise. Recovery after an
outage logs once at info. The device host/IP never appears above
debug level, and error text stored for diagnostics is scrubbed of it.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    AggregateReading,
    ChannelReading,
    EyedroClient,
    EyedroError,
    aggregate_readings,
    ensure_channel_count,
    scrub_host,
)
from .alerts import ThresholdMonitor
from .const import (
    DOMAIN,
    EVENT_DEVICE_OFFLINE,
    EVENT_DEVICE_ONLINE,
    EVENT_HIGH_POWER,
    EVENT_HIGH_POWER_CLEARED,
    MIN_ENERGY_GAP,
)
from .cost import CostTracker
from .device_lock import async_device_lock
from .energy import EnergyIntegrator

_LOGGER = logging.getLogger(__name__)

# Back off after consecutive failures so an offline device is not hammered;
# the interval returns to the configured value on the first success.
_MAX_BACKOFF_SECONDS = 300


class EyedroCoordinator(DataUpdateCoordinator[list[ChannelReading]]):
    """Poll one Eyedro device and integrate total energy."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: EyedroClient,
        scan_interval: int,
        expected_channel_count: int | None = None,
        lock_hosts: tuple[str, ...] = (),
        import_price: float = 0.0,
        export_price: float | None = None,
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
        high_power_threshold_w: float = 0.0,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            # Entry title (e.g. "Grid"), never host:port: the
            # coordinator name lands in HA's own log lines at error
            # level, and the address should not be in shared logs
            # unless the user turned debug on.
            name=f"{DOMAIN} {entry.title}",
            update_interval=timedelta(seconds=scan_interval),
        )
        self.entry = entry
        self.client = client
        self.expected_channel_count = expected_channel_count
        self._lock_hosts = lock_hosts or (client.host,)
        self._base_interval = scan_interval
        self._consecutive_failures = 0
        # Connection state for diagnostics and the "Last successful
        # update" diagnostic sensor. Plain attributes, updated in
        # _async_update_data; no extra polling anywhere.
        self.last_attempt_time: datetime | None = None
        self.last_success_time: datetime | None = None
        self.last_error: str | None = None
        self.last_error_type: str | None = None
        # A gap of more than ~3 missed polls (or 2 minutes, whichever is
        # larger) is an outage, not consumption.
        self.energy = EnergyIntegrator(
            max_gap_seconds=max(MIN_ENERGY_GAP, scan_interval * 3)
        )
        # Local equivalents of the MyEyedro cloud cost/alert features.
        # Both are inert unless the user set a price/threshold in
        # options; neither adds device traffic.
        self.cost = CostTracker(
            import_price,
            export_price,
            plan_type=plan_type,
            peak_price=peak_price,
            offpeak_price=offpeak_price,
            peak_start_hour=peak_start_hour,
            peak_end_hour=peak_end_hour,
            weekend_offpeak=weekend_offpeak,
            tier_threshold_kwh=tier_threshold_kwh,
            tier2_price=tier2_price,
            daily_charge=daily_charge,
            billing_day=billing_day,
            tax_percent=tax_percent,
            summer_start_month=summer_start_month,
            winter_start_month=winter_start_month,
            summer_import_price=summer_import_price,
            winter_import_price=winter_import_price,
            summer_peak_price=summer_peak_price,
            summer_offpeak_price=summer_offpeak_price,
            winter_peak_price=winter_peak_price,
            winter_offpeak_price=winter_offpeak_price,
        )
        self.threshold = ThresholdMonitor(high_power_threshold_w)
        self._was_online = False

    @property
    def consecutive_failures(self) -> int:
        """How many polls in a row have failed (0 when healthy)."""
        return self._consecutive_failures

    @property
    def aggregates(self) -> AggregateReading | None:
        """Whole-device aggregates from the latest successful poll."""
        if not self.data:
            return None
        return aggregate_readings(self.data)

    @property
    def total_power_w(self) -> float | None:
        """Signed sum of all channels from the latest successful poll."""
        aggregates = self.aggregates
        return aggregates.total_power_w if aggregates is not None else None

    def debug_snapshot(self) -> dict[str, Any]:
        """Plain-data snapshot for the diagnostics download.

        No host/IP anywhere: the port is included (80 vs 8080 is the
        first troubleshooting question), the address is not, and the
        stored error text was scrubbed when it was recorded.
        """
        aggregates = self.aggregates
        return {
            "connection": {
                "port": self.client.port,
                "poll_interval_seconds": self._base_interval,
                "current_interval_seconds": (
                    self.update_interval.total_seconds()
                    if self.update_interval is not None
                    else None
                ),
                "last_update_success": self.last_update_success,
                "last_attempt_time": (
                    self.last_attempt_time.isoformat()
                    if self.last_attempt_time is not None
                    else None
                ),
                "last_success_time": (
                    self.last_success_time.isoformat()
                    if self.last_success_time is not None
                    else None
                ),
                "consecutive_failures": self._consecutive_failures,
                "last_error_type": self.last_error_type,
                "last_error": self.last_error,
                "channel_count": len(self.data) if self.data else 0,
                "expected_channel_count": self.expected_channel_count,
            },
            "latest_readings": [
                {
                    "channel": index + 1,
                    "power_w": reading.power_w,
                    "voltage_v": reading.voltage_v,
                    "current_a": reading.current_a,
                    "power_factor": reading.power_factor,
                }
                for index, reading in enumerate(self.data or [])
            ],
            "aggregates": (
                {
                    "total_power_w": aggregates.total_power_w,
                    "total_current_a": aggregates.total_current_a,
                    "average_voltage_v": aggregates.average_voltage_v,
                    "average_power_factor_percent": (
                        aggregates.average_power_factor_percent
                    ),
                }
                if aggregates is not None
                else None
            ),
            "energy_totals_kwh": {
                "imported": self.energy.imported_kwh,
                "exported": self.energy.exported_kwh,
                "net_total": self.energy.net_kwh,
            },
            "cost": {
                "enabled": self.cost.enabled,
                "import_price_per_kwh": self.cost.import_price,
                "export_price_per_kwh": self.cost.export_price,
                "plan_type": self.cost.plan_type,
                "peak_price_per_kwh": self.cost.peak_price,
                "offpeak_price_per_kwh": self.cost.offpeak_price,
                "peak_hours": [
                    self.cost.peak_start_hour, self.cost.peak_end_hour
                ],
                "weekend_all_offpeak": self.cost.weekend_offpeak,
                "tier_threshold_kwh": self.cost.tier_threshold_kwh,
                "tier2_price_per_kwh": self.cost.tier2_price,
                "tier_kwh_used": self.cost.tier_kwh_used,
                "daily_charge": self.cost.daily_charge,
                "billing_cycle_start_day": self.cost.billing_day,
                "billing_period": self.cost.month_key,
                "tax_percent": self.cost.tax_percent,
                "seasonal_enabled": self.cost.seasonal_enabled,
                "season": self.cost.season(dt_util.now()),
                "summer_start_month": self.cost.summer_start_month,
                "winter_start_month": self.cost.winter_start_month,
                "summer_import_price_per_kwh": (
                    self.cost.summer_import_price
                ),
                "winter_import_price_per_kwh": (
                    self.cost.winter_import_price
                ),
                "summer_peak_price_per_kwh": self.cost.summer_peak_price,
                "summer_offpeak_price_per_kwh": (
                    self.cost.summer_offpeak_price
                ),
                "winter_peak_price_per_kwh": self.cost.winter_peak_price,
                "winter_offpeak_price_per_kwh": (
                    self.cost.winter_offpeak_price
                ),
                "current_rate_per_kwh": self.cost.current_rate(
                    dt_util.now()
                ),
                "today": self.cost.cost_today,
                "this_month": self.cost.cost_month,
            },
            "high_power_alert": {
                "threshold_w": self.threshold.threshold_w,
                "active": self.threshold.is_on,
            },
        }

    def _fire_event(self, event_type: str, **data: Any) -> None:
        bus = getattr(self.hass, "bus", None)
        if bus is None:
            return
        bus.async_fire(
            event_type,
            {"entry_id": self.entry.entry_id, "name": self.entry.title, **data},
        )

    def _update_threshold(self, total_power_w: float) -> None:
        if not self.threshold.enabled:
            return
        now = time.monotonic()
        change = self.threshold.update(total_power_w, now)
        if change == "on" and self.threshold.event_due(now):
            self._fire_event(
                EVENT_HIGH_POWER,
                total_power_w=total_power_w,
                threshold_w=self.threshold.threshold_w,
            )
        elif change == "off":
            self._fire_event(
                EVENT_HIGH_POWER_CLEARED,
                total_power_w=total_power_w,
                threshold_w=self.threshold.threshold_w,
            )

    async def _async_update_data(self) -> list[ChannelReading]:
        self.last_attempt_time = datetime.now(timezone.utc)
        try:
            async with async_device_lock(self.hass, self._lock_hosts):
                readings = await self.client.async_fetch()
            channel_count = ensure_channel_count(
                readings, self.expected_channel_count
            )
            if self.expected_channel_count is None:
                # Migrated entries may not have a stored count yet; learn it
                # from the first successful poll and enforce it thereafter.
                self.expected_channel_count = channel_count
        except EyedroError as err:
            self._consecutive_failures += 1
            backoff = min(
                self._base_interval * (2 ** min(self._consecutive_failures, 4)),
                max(self._base_interval, _MAX_BACKOFF_SECONDS),
            )
            self.update_interval = timedelta(seconds=backoff)
            # Scrubbed once, here, so diagnostics and any log line
            # built from it can be shared as-is.
            self.last_error_type = type(err).__name__
            self.last_error = scrub_host(str(err), self.client.host)
            _LOGGER.debug(
                "Eyedro poll failed (%s: %s); %d failure(s) in a row, "
                "next try in %.0f s",
                self.last_error_type,
                self.last_error,
                self._consecutive_failures,
                backoff,
            )
            if self._was_online:
                self._was_online = False
                self._fire_event(EVENT_DEVICE_OFFLINE)
            # Entities go unavailable; never report a fake zero.
            raise UpdateFailed(
                f"Eyedro device unreachable: {self.last_error}"
            ) from err

        if self._consecutive_failures:
            _LOGGER.info(
                "Eyedro %s is answering again after %d failed poll(s)",
                self.entry.title,
                self._consecutive_failures,
            )
            if not self._was_online:
                self._fire_event(EVENT_DEVICE_ONLINE)
        self._was_online = True
        self._consecutive_failures = 0
        self.last_error = None
        self.last_error_type = None
        self.last_success_time = datetime.now(timezone.utc)
        self.update_interval = timedelta(seconds=self._base_interval)
        total_power = sum(reading.power_w for reading in readings)
        imported_before = self.energy.imported_kwh
        exported_before = self.energy.exported_kwh
        self.energy.update(total_power, time.monotonic())
        if self.cost.enabled:
            self.cost.update(
                self.energy.imported_kwh - imported_before,
                self.energy.exported_kwh - exported_before,
                dt_util.now(),
            )
        self._update_threshold(total_power)
        # One summary line per poll at debug: enough to follow the
        # device live, without a line per entity.
        _LOGGER.debug(
            "Eyedro poll ok: %d channel(s), total %.0f W, energy "
            "imported %.3f kWh / exported %.3f kWh / net %.3f kWh, "
            "next poll in %d s",
            len(readings),
            total_power,
            self.energy.imported_kwh,
            self.energy.exported_kwh,
            self.energy.net_kwh,
            self._base_interval,
        )
        return readings
