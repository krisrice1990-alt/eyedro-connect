"""Energy integration from signed power samples.

Pure module (no Home Assistant imports) so the math is unit-testable.

Three totals are integrated from the same signed total-power samples:

- ``imported_kwh``: positive power only. Only ever increases
  (``total_increasing``); this is the Energy-dashboard grid-consumption
  sensor.
- ``exported_kwh``: negative power only, as a positive total. Only ever
  increases (``total_increasing``); the Energy-dashboard return-to-grid
  sensor.
- ``net_kwh``: signed power integrated as-is, so it rises while importing
  and falls while exporting. This matches the community YAML workaround's
  Riemann-sum "total energy" sensor. Because it can decrease it is a
  plain ``total``, never ``total_increasing`` — Home Assistant would
  otherwise read every export-driven drop as a meter reset.

Rules:
- Trapezoidal integration between consecutive samples. When power crosses
  zero inside an interval, the positive and negative areas are split at
  the crossing, so import and export are each exact for a linear ramp and
  ``net_kwh`` always equals imported minus exported (given the same
  starting point).
- A gap longer than ``max_gap_seconds`` (device offline, HA down, network
  outage) is NOT counted: the baseline simply resets at the next sample.
  Offline time is never billed as consumption.
- ``restore()`` seeds totals from before a restart and resets the
  baseline, so the restart gap is not counted either.
"""

from __future__ import annotations

import logging

_LOGGER = logging.getLogger(__name__)

_WATT_SECONDS_PER_KWH = 3_600_000.0


def _positive_negative_areas(
    start_w: float, end_w: float, dt: float
) -> tuple[float, float]:
    """Watt-second areas above and below zero for a linear power ramp."""
    if start_w >= 0 and end_w >= 0:
        return (start_w + end_w) / 2.0 * dt, 0.0
    if start_w <= 0 and end_w <= 0:
        return 0.0, -(start_w + end_w) / 2.0 * dt
    # The ramp crosses zero part-way through the interval; each side is
    # a triangle.
    fraction = abs(start_w) / (abs(start_w) + abs(end_w))
    start_area = abs(start_w) / 2.0 * dt * fraction
    end_area = abs(end_w) / 2.0 * dt * (1.0 - fraction)
    if start_w > 0:
        return start_area, end_area
    return end_area, start_area


class EnergyIntegrator:
    """Accumulate imported/exported/net kWh from signed watt samples."""

    def __init__(self, max_gap_seconds: float = 120) -> None:
        self.max_gap_seconds = max_gap_seconds
        self.imported_kwh = 0.0
        self.exported_kwh = 0.0
        self.net_kwh = 0.0
        self._last_power_w: float | None = None
        self._last_time: float | None = None
        self._restored_imported = False
        self._restored_exported = False
        self._restored_net = False

    def restore(
        self,
        imported_kwh: float | None = None,
        exported_kwh: float | None = None,
        net_kwh: float | None = None,
    ) -> None:
        """Seed totals saved before a restart. Each total seeds once.

        Imported/exported are total_increasing, so a non-positive seed is
        meaningless and ignored. Net is signed: a negative seed (a home
        that has exported more than it imported) is real and kept.
        """
        if imported_kwh is not None and not self._restored_imported:
            if imported_kwh > 0:
                self.imported_kwh = float(imported_kwh)
            self._restored_imported = True
        if exported_kwh is not None and not self._restored_exported:
            if exported_kwh > 0:
                self.exported_kwh = float(exported_kwh)
            self._restored_exported = True
        if net_kwh is not None and not self._restored_net:
            self.net_kwh = float(net_kwh)
            self._restored_net = True
        # Never integrate across the restart.
        self._last_power_w = None
        self._last_time = None
        _LOGGER.debug(
            "Energy totals restored: imported %.3f kWh, exported %.3f kWh, "
            "net %.3f kWh",
            self.imported_kwh,
            self.exported_kwh,
            self.net_kwh,
        )

    def update(self, power_w: float, now: float) -> None:
        """Feed one signed-power sample taken at time ``now`` (seconds)."""
        if self._last_power_w is None or self._last_time is None:
            self._last_power_w = power_w
            self._last_time = now
            return

        dt = now - self._last_time
        last_power = self._last_power_w
        self._last_power_w = power_w
        self._last_time = now

        if dt <= 0 or dt > self.max_gap_seconds:
            # Clock step or offline gap: count nothing for this interval.
            # Debug only, and only on gaps (not every poll), so a user
            # checking "why did my totals pause?" can see the reason.
            _LOGGER.debug(
                "Energy gap skipped: %.0f s between samples (limit %.0f s); "
                "offline time is not counted",
                dt,
                self.max_gap_seconds,
            )
            return

        positive_ws, negative_ws = _positive_negative_areas(
            last_power, power_w, dt
        )
        self.imported_kwh += positive_ws / _WATT_SECONDS_PER_KWH
        self.exported_kwh += negative_ws / _WATT_SECONDS_PER_KWH
        # Signed trapezoid, identical to the YAML Riemann sensor's source
        # (total power) integrated over time.
        self.net_kwh += (last_power + power_w) / 2.0 * dt / _WATT_SECONDS_PER_KWH
