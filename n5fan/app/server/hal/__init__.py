from __future__ import annotations

import threading
from typing import Dict, List, Optional

from .backend_devport import DevportBackend
from .backend_hwmon import HwmonBackend
from .backend_readonly import ReadonlyBackend
from .base import EC_TEMP_SPECS, FAN_BY_ID, FAN_IDS, FAN_SPECS, FanBackend, FanReading
from .dmi import BoardInfo, detect_dmi

__all__ = [
    "BoardInfo",
    "DevportBackend",
    "EC_TEMP_SPECS",
    "FAN_BY_ID",
    "FAN_IDS",
    "FAN_SPECS",
    "FanBackend",
    "FanReading",
    "HalManager",
    "HwmonBackend",
    "ReadonlyBackend",
    "detect_dmi",
]


class HalManager:
    """Auto-selects and manages the active fan control hardware backend."""

    def __init__(
        self,
        experimental_write: bool = False,
        allow_devport_fallback: bool = True,
        hwmon_root: str = "/sys/class/hwmon",
        dmi_root: str = "/sys/class/dmi/id",
    ):
        self._lock = threading.RLock()
        self._experimental_write = bool(experimental_write)
        self._allow_devport_fallback = bool(allow_devport_fallback)
        self._hwmon_root = hwmon_root
        self._dmi_root = dmi_root
        self._board: BoardInfo = detect_dmi(dmi_root)
        self._backend: FanBackend = ReadonlyBackend("初始化中")
        self.refresh_backend()

    @property
    def board(self) -> BoardInfo:
        return self._board

    @property
    def backend(self) -> FanBackend:
        with self._lock:
            return self._backend

    def configure(self, experimental_write: bool, allow_devport_fallback: bool) -> None:
        with self._lock:
            self._experimental_write = bool(experimental_write)
            self._allow_devport_fallback = bool(allow_devport_fallback)
            if isinstance(self._backend, DevportBackend):
                self._backend.set_experimental_write(self._experimental_write)
            self.refresh_backend()

    def refresh_backend(self) -> FanBackend:
        with self._lock:
            self._board = detect_dmi(self._dmi_root)

            # 1) Prefer Linux hwmon kernel module (minisforum_n5_it5571)
            hw = HwmonBackend(hwmon_root=self._hwmon_root)
            if hw.available:
                if not isinstance(self._backend, HwmonBackend) or self._backend.hwmon_path != hw.hwmon_path:
                    self._backend.close()
                    self._backend = hw
                return self._backend

            # 2) Fallback: zero-compile /dev/port IT5571 backend (only on supported F8NAA/F8NAB)
            reason = "minisforum_n5_it5571 内核模块未加载"
            if self._allow_devport_fallback and self._board.supported:
                if isinstance(self._backend, DevportBackend) and self._backend.available:
                    self._backend.set_experimental_write(self._experimental_write)
                    return self._backend
                dp = DevportBackend(
                    board=self._board,
                    experimental_write=self._experimental_write,
                )
                if dp.available:
                    self._backend.close()
                    self._backend = dp
                    return self._backend
                reason = dp.details().get("probe_error") or reason
            elif not self._board.supported:
                reason = f"当前主板 ({self._board.product_name}/{self._board.board_name}) 不在 N5/F8NAA 白名单内，禁止写寄存器"

            # 3) Graceful degraded read-only mode
            if not isinstance(self._backend, ReadonlyBackend):
                self._backend.close()
            self._backend = ReadonlyBackend(reason)
            return self._backend

    def suspend_for_kmod(self) -> None:
        """Release active hardware handles (especially /dev/port) before insmod/rmmod."""
        with self._lock:
            try:
                self._backend.set_auto_all()
            except Exception:
                pass
            try:
                self._backend.close()
            except Exception:
                pass
            self._backend = ReadonlyBackend("正在编译/切换内核驱动…")

    def read_fans(self) -> Dict[str, FanReading]:
        with self._lock:
            if isinstance(self._backend, HwmonBackend) and not self._backend.available:
                self.refresh_backend()
            return self._backend.read_fans()

    def read_ec_temps(self) -> Dict[str, Optional[float]]:
        with self._lock:
            if isinstance(self._backend, HwmonBackend) and not self._backend.available:
                self.refresh_backend()
            return self._backend.read_ec_temps()

    def set_pwm(self, fan_id: str, pwm_0_255: int) -> None:
        with self._lock:
            self._backend.set_pwm(fan_id, pwm_0_255)

    def set_auto(self, fan_id: str) -> None:
        with self._lock:
            self._backend.set_auto(fan_id)

    def set_full(self, fan_id: str) -> None:
        with self._lock:
            self._backend.set_full(fan_id)

    def set_auto_all(self) -> List[str]:
        with self._lock:
            return self._backend.set_auto_all()

    def close(self) -> None:
        with self._lock:
            try:
                self._backend.set_auto_all()
            except Exception:
                pass
            self._backend.close()
