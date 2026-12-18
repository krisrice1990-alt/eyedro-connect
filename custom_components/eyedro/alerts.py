"""High-power threshold monitoring with hysteresis and cooldown.

Pure module (no Home Assistant imports) so the logic is unit-testable,
like energy.py. This is the local equivalent of a MyEyedro cloud
alert profile: the user sets a watt threshold, a binary sensor shows
whether total power is above it, and an event fires on crossing so
automations can notify.

Rules:
- Turns on at ``total_power >= threshold``.
- Turns off only below ``threshold * (1 - hysteresis)`` (5% by
  default), so power hovering at the line does not flap the sensor.
- The "crossed" event fires at most once per cooldown (60 s default):
  a load cycling around the threshold still toggles the binary
  sensor, but does not spam automations with events.
- Threshold 0 (or negative) disables monitoring entirely.
"""

from __future__ import annotations


class ThresholdMonitor:
    """Track total power against a high-power threshold."""

    def __init__(
        self,
        threshold_w: float,
        *,
        hysteresis_fraction: float = 0.05,
        cooldown_seconds: float = 60.0,
    ) -> None:
        self.threshold_w = float(threshold_w)
        self.hysteresis_fraction = hysteresis_fraction
        self.cooldown_seconds = cooldown_seconds
        self.is_on = False
        self._last_event_time: float | None = None

    @property
    def enabled(self) -> bool:
        return self.threshold_w > 0

    @property
    def clear_below_w(self) -> float:
        return self.threshold_w * (1.0 - self.hysteresis_fraction)

    def update(self, total_power_w: float, now: float) -> str | None:
        """Feed one sample; return "on"/"off" on a state change.

        ``now`` is monotonic seconds. The return value is the state
        change to announce: "on" means the threshold was crossed
        (subject to cooldown — see ``event_due``), "off" means it
        cleared. ``None`` means no change.
        """
        if not self.enabled:
            return None
        if not self.is_on and total_power_w >= self.threshold_w:
            self.is_on = True
            return "on"
        if self.is_on and total_power_w < self.clear_below_w:
            self.is_on = False
            return "off"
        return None

    def event_due(self, now: float) -> bool:
        """Whether a crossing event may fire now (cooldown check).

        Call when ``update`` returns "on"; records the firing time
        when it returns True.
        """
        if (
            self._last_event_time is not None
            and now - self._last_event_time < self.cooldown_seconds
        ):
            return False
        self._last_event_time = now
        return True
