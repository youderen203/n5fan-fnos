from __future__ import annotations

import os
import threading
from typing import Dict, List, Optional

from .base import EC_TEMP_SPECS, FAN_BY_ID, FAN_SPECS, FanBackend, FanReading

DRIVER_HWMON_NAME = "minisforum_n5_it5571"


def find_n5_hwmon(hwmon_root: str = "/sys/class/hwmon") -> Optional[str]:
    if not os.path.isdir(hwmon_root):
        return None
    try:
        entries = sorted(os.listdir(hwmon_root))
    except OSError:
        return None
    for entry in entries:
        hpath = os.path.join(hwmon_root, entry)
        npath = os.path.join(hpath, "name")
        try:
            with open(npath, "r", encoding="utf-8", errors="replace") as fh:
                if fh.read().strip() == DRIVER_HWMON_NAME:
                    return hpath
        except OSError:
            continue
    return None


class HwmonBackend(FanBackend):
    """Primary backend: talks to the minisforum_n5_it5571 Linux hwmon driver."""

    name = "hwmon"
    display_name = "内核驱动 (minisforum_n5_it5571 hwmon)"

    def __init__(self, hwmon_path: Optional[str] = None, hwmon_root: str = "/sys/class/hwmon"):
        self._hwmon_root = hwmon_root
        self._path = hwmon_path or find_n5_hwmon(hwmon_root)
        self._lock = threading.Lock()

    @property
    def hwmon_path(self) -> Optional[str]:
        return self._path

    @property
    def available(self) -> bool:
        return bool(self._path and os.path.isdir(self._path))

    @property
    def writable(self) -> bool:
        if not self.available:
            return False
        # The driver exposes pwm1..pwm4 only when validated or experimental_write=1.
        pwm1 = os.path.join(self._path, "pwm1")
        en1 = os.path.join(self._path, "pwm1_enable")
        return os.path.isfile(pwm1) and os.path.isfile(en1) and os.access(pwm1, os.W_OK)

    def details(self) -> dict:
        d = super().details()
        d["hwmon_path"] = self._path or ""
        return d

    def _read_int(self, filename: str) -> Optional[int]:
        if not self._path:
            return None
        try:
            with open(os.path.join(self._path, filename), "r", encoding="utf-8") as fh:
                return int(fh.read().strip())
        except (OSError, ValueError):
            return None

    def _write_int(self, filename: str, value: int) -> None:
        if not self._path:
            raise RuntimeError("hwmon 节点不可用")
        fpath = os.path.join(self._path, filename)
        with open(fpath, "w", encoding="utf-8") as fh:
            fh.write(f"{int(value)}\n")

    def read_fans(self) -> Dict[str, FanReading]:
        out: Dict[str, FanReading] = {}
        can_write = self.writable
        with self._lock:
            for spec in FAN_SPECS:
                rpm = self._read_int(f"fan{spec.channel}_input") if spec.has_tach else 0
                pwm = self._read_int(f"pwm{spec.channel}") if can_write else None
                pwm_en = self._read_int(f"pwm{spec.channel}_enable") if can_write else 2
                pct = round(pwm * 100.0 / 255.0, 1) if pwm is not None else None
                out[spec.id] = FanReading(
                    id=spec.id,
                    channel=spec.channel,
                    name=spec.name,
                    short_name=spec.short_name,
                    hw_desc=spec.hw_desc,
                    has_tach=spec.has_tach,
                    rpm=rpm,
                    pwm=pwm,
                    pwm_pct=pct,
                    pwm_enable=pwm_en,
                    writable=can_write,
                )
        return out

    def read_ec_temps(self) -> Dict[str, Optional[float]]:
        temps: Dict[str, Optional[float]] = {}
        with self._lock:
            for tid, ch, _reg, _label in EC_TEMP_SPECS:
                raw = self._read_int(f"temp{ch}_input")
                if raw is None:
                    temps[tid] = None
                else:
                    val = round(raw / 1000.0, 1)
                    temps[tid] = val if -20.0 < val < 130.0 else None
        return temps

    def set_pwm(self, fan_id: str, pwm_0_255: int) -> None:
        if not self.writable:
            raise PermissionError("内核驱动当前处于只读模式（请先开启实验性调速写入）")
        spec = FAN_BY_ID[fan_id]
        val = max(0, min(255, int(round(pwm_0_255))))
        en_file = f"pwm{spec.channel}_enable"
        pwm_file = f"pwm{spec.channel}"
        with self._lock:
            cur_en = self._read_int(en_file)
            if cur_en != 1:
                self._write_int(en_file, 1)
            self._write_int(pwm_file, val)

    def set_auto(self, fan_id: str) -> None:
        if not self.writable:
            return
        spec = FAN_BY_ID[fan_id]
        with self._lock:
            self._write_int(f"pwm{spec.channel}_enable", 2)

    def set_full(self, fan_id: str) -> None:
        if not self.writable:
            raise PermissionError("内核驱动当前处于只读模式")
        spec = FAN_BY_ID[fan_id]
        with self._lock:
            self._write_int(f"pwm{spec.channel}_enable", 0)

    def set_auto_all(self) -> List[str]:
        errors: List[str] = []
        if not self.writable:
            return errors
        with self._lock:
            for spec in FAN_SPECS:
                try:
                    self._write_int(f"pwm{spec.channel}_enable", 2)
                except OSError as exc:
                    errors.append(f"{spec.id}: {exc}")
        return errors
