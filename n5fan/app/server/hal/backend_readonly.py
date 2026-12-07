from __future__ import annotations

from typing import Dict, List, Optional

from .base import EC_TEMP_SPECS, FAN_SPECS, FanBackend, FanReading


class ReadonlyBackend(FanBackend):
    """Graceful degraded backend when neither hwmon driver nor /dev/port is available."""

    name = "readonly"
    display_name = "只读监控模式（驱动未加载）"

    def __init__(self, reason: str = "minisforum_n5_it5571 内核驱动未加载"):
        self._reason = reason

    @property
    def available(self) -> bool:
        return True

    @property
    def writable(self) -> bool:
        return False

    def details(self) -> dict:
        d = super().details()
        d["reason"] = self._reason
        return d

    def read_fans(self) -> Dict[str, FanReading]:
        return {
            spec.id: FanReading(
                id=spec.id,
                channel=spec.channel,
                name=spec.name,
                short_name=spec.short_name,
                hw_desc=spec.hw_desc,
                has_tach=spec.has_tach,
                rpm=None,
                pwm=None,
                pwm_pct=None,
                pwm_enable=2,
                writable=False,
            )
            for spec in FAN_SPECS
        }

    def read_ec_temps(self) -> Dict[str, Optional[float]]:
        return {tid: None for tid, _, _, _ in EC_TEMP_SPECS}

    def set_auto_all(self) -> List[str]:
        return []
