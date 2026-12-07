from __future__ import annotations

import fcntl
import os
import threading
import time
from typing import Dict, List, Optional

from .base import EC_TEMP_SPECS, FAN_BY_ID, FAN_SPECS, FanBackend, FanReading
from .dmi import BoardInfo, ioport_owner

SIO_INDEX = 0x2E
SIO_DATA = 0x2F
SIO_LDN_REG = 0x07
SIO_CHIP_ID_HI = 0x20
SIO_CHIP_ID_LO = 0x21
SIO_ACTIVATE_REG = 0x30
SIO_IOBAD0_HI = 0x60
SIO_IOBAD0_LO = 0x61
SIO_IOBAD1_HI = 0x62
SIO_IOBAD1_LO = 0x63
LDN_PMC1 = 0x11
LDN_PMC2 = 0x12

EXPECTED_CHIP_ID = 0x5571
EC_READ_CMD = 0x80
PMC2_FAN_CMD = 0xD5
STATUS_OBF = 0x01
STATUS_IBF = 0x02
WAIT_LOOPS = 5000


class DevportBackend(FanBackend):
    """
    Zero-compile fallback backend using Linux /dev/port with IT5571 chip ID
    verification and cross-process flock serialization.

    Implements the exact PMC1 (0x62/0x66) + PMC2 (0x68/0x6C, cmd 0xD5) protocol
    verified in ltdstudio/minisforum-n5-it5571.
    """

    name = "devport"
    display_name = "直通后端 (IT5571 /dev/port 零编译)"

    def __init__(
        self,
        board: BoardInfo,
        experimental_write: bool = False,
        devport_path: str = "/dev/port",
        lock_path: str = "/run/n5fan-io.lock",
        ioports_path: str = "/proc/ioports",
    ):
        self._board = board
        self._experimental_write = bool(experimental_write)
        self._devport_path = devport_path
        self._lock_path = lock_path
        self._ioports_path = ioports_path
        self._tlock = threading.Lock()
        self._fd: Optional[int] = None
        self._lock_fd: Optional[int] = None

        self._available = False
        self._probe_error = ""
        self._chip_id: Optional[int] = None
        self._pmc1_data = 0x62
        self._pmc1_cmd = 0x66
        self._pmc2_data = 0x68
        self._pmc2_cmd = 0x6C
        self._pmc1_usable = False

        self._pwm_shadow: Dict[str, int] = {s.id: 255 for s in FAN_SPECS}
        self._enable_shadow: Dict[str, int] = {s.id: 2 for s in FAN_SPECS}
        self._touched: Dict[str, bool] = {s.id: False for s in FAN_SPECS}

        self._probe()

    @property
    def available(self) -> bool:
        return self._available

    @property
    def writable(self) -> bool:
        if not self._available or not self._board.supported:
            return False
        if self._board.validated:
            return True
        return self._board.experimental and self._experimental_write

    def set_experimental_write(self, enabled: bool) -> None:
        self._experimental_write = bool(enabled)

    def details(self) -> dict:
        d = super().details()
        d.update(
            {
                "chip_id": f"0x{self._chip_id:04x}" if self._chip_id is not None else "",
                "pmc1": f"0x{self._pmc1_data:02x}/0x{self._pmc1_cmd:02x}",
                "pmc1_usable": self._pmc1_usable,
                "pmc2": f"0x{self._pmc2_data:02x}/0x{self._pmc2_cmd:02x}",
                "probe_error": self._probe_error,
            }
        )
        return d

    # ---- Low-level port I/O ----
    def _inb(self, port: int) -> int:
        assert self._fd is not None
        b = os.pread(self._fd, 1, port)
        if len(b) != 1:
            raise OSError(f"short read on port 0x{port:02x}")
        return b[0]

    def _outb(self, port: int, value: int) -> None:
        assert self._fd is not None
        n = os.pwrite(self._fd, bytes([value & 0xFF]), port)
        if n != 1:
            raise OSError(f"short write on port 0x{port:02x}")

    def _acquire_io(self) -> None:
        if self._lock_fd is not None:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX)

    def _release_io(self) -> None:
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass

    def _sio_read(self, reg: int) -> int:
        self._outb(SIO_INDEX, reg)
        return self._inb(SIO_DATA)

    def _sio_write(self, reg: int, val: int) -> None:
        self._outb(SIO_INDEX, reg)
        self._outb(SIO_DATA, val)

    def _probe(self) -> None:
        if not self._board.supported:
            self._probe_error = f"不支持的主板 DMI: {self._board.board_name}"
            return
        if not os.path.exists(self._devport_path):
            self._probe_error = f"{self._devport_path} 不存在"
            return

        # Open cross-process lock file (fallback to /tmp if /run unavailable)
        lock_candidates = [self._lock_path, "/tmp/n5fan-io.lock"]
        for lp in lock_candidates:
            try:
                os.makedirs(os.path.dirname(lp), exist_ok=True)
                self._lock_fd = os.open(lp, os.O_CREAT | os.O_RDWR, 0o600)
                break
            except OSError:
                continue

        try:
            self._fd = os.open(self._devport_path, os.O_RDWR)
        except OSError as exc:
            self._probe_error = f"无法打开 {self._devport_path}: {exc}（Secure Boot / lockdown 可能拦截）"
            return

        with self._tlock:
            self._acquire_io()
            try:
                # Enter ITE Super I/O config mode, read chip ID & LDN 0x11/0x12 ports, exit cleanly.
                self._outb(SIO_INDEX, 0x87)
                self._outb(SIO_INDEX, 0x87)
                try:
                    hi = self._sio_read(SIO_CHIP_ID_HI)
                    lo = self._sio_read(SIO_CHIP_ID_LO)
                    self._chip_id = (hi << 8) | lo

                    self._sio_write(SIO_LDN_REG, LDN_PMC1)
                    p1_act = self._sio_read(SIO_ACTIVATE_REG)
                    p1_data = (self._sio_read(SIO_IOBAD0_HI) << 8) | self._sio_read(SIO_IOBAD0_LO)
                    p1_cmd = (self._sio_read(SIO_IOBAD1_HI) << 8) | self._sio_read(SIO_IOBAD1_LO)

                    self._sio_write(SIO_LDN_REG, LDN_PMC2)
                    p2_act = self._sio_read(SIO_ACTIVATE_REG)
                    p2_data = (self._sio_read(SIO_IOBAD0_HI) << 8) | self._sio_read(SIO_IOBAD0_LO)
                    p2_cmd = (self._sio_read(SIO_IOBAD1_HI) << 8) | self._sio_read(SIO_IOBAD1_LO)
                finally:
                    self._outb(SIO_INDEX, 0xAA)

                if self._chip_id != EXPECTED_CHIP_ID:
                    self._probe_error = f"芯片 ID 不匹配: 0x{self._chip_id:04x}（期望 0x5571）"
                    self._close_locked()
                    return

                self._pmc1_data = p1_data or 0x62
                self._pmc1_cmd = p1_cmd or 0x66
                self._pmc2_data = p2_data or 0x68
                self._pmc2_cmd = p2_cmd or 0x6C

                if not (p2_act & 0x01):
                    self._probe_error = f"PMC2 逻辑设备未激活 (0x{p2_act:02x})"
                    self._close_locked()
                    return

                # Verify PMC2 isn't owned by another kernel driver (e.g. minisforum_n5_it5571).
                pmc2_owner = ioport_owner(self._pmc2_data, self._ioports_path) or ioport_owner(
                    self._pmc2_cmd, self._ioports_path
                )
                if pmc2_owner:
                    self._probe_error = f"PMC2 端口已被内核驱动占用: {pmc2_owner}"
                    self._close_locked()
                    return

                # PMC1 EC temperature reads are optional if ACPI EC already owns 0x62/0x66.
                pmc1_owner = ioport_owner(self._pmc1_data, self._ioports_path) or ioport_owner(
                    self._pmc1_cmd, self._ioports_path
                )
                self._pmc1_usable = bool((p1_act & 0x01) and not pmc1_owner)
                self._available = True
            except OSError as exc:
                self._probe_error = f"I/O 探测失败: {exc}"
                self._close_locked()
            finally:
                self._release_io()

    def _wait_status(self, status_port: int, mask: int, want_set: bool) -> None:
        for _ in range(WAIT_LOOPS):
            if bool(self._inb(status_port) & mask) == want_set:
                return
            time.sleep(0.00003)
        raise TimeoutError(f"EC/PMC 端口 0x{status_port:02x} 等待超时")

    def _drain_output(self, data_port: int, status_port: int) -> None:
        for _ in range(16):
            if not (self._inb(status_port) & STATUS_OBF):
                break
            self._inb(data_port)

    def _pmc2_begin(self, subcmd: int) -> None:
        self._drain_output(self._pmc2_data, self._pmc2_cmd)
        self._wait_status(self._pmc2_cmd, STATUS_IBF, False)
        self._outb(self._pmc2_cmd, PMC2_FAN_CMD)
        self._wait_status(self._pmc2_cmd, STATUS_IBF, False)
        self._outb(self._pmc2_data, subcmd)
        self._wait_status(self._pmc2_cmd, STATUS_IBF, False)

    def _pmc2_read(self, subcmd: int) -> int:
        self._pmc2_begin(subcmd)
        self._wait_status(self._pmc2_cmd, STATUS_OBF, True)
        return self._inb(self._pmc2_data)

    def _pmc2_write(self, subcmd: int, value: int) -> None:
        self._pmc2_begin(subcmd)
        self._outb(self._pmc2_data, value & 0xFF)
        self._wait_status(self._pmc2_cmd, STATUS_IBF, False)

    def _pmc2_action(self, subcmd: int) -> None:
        self._pmc2_begin(subcmd)

    def _ec_read(self, reg: int) -> int:
        self._drain_output(self._pmc1_data, self._pmc1_cmd)
        self._wait_status(self._pmc1_cmd, STATUS_IBF, False)
        self._outb(self._pmc1_cmd, EC_READ_CMD)
        self._wait_status(self._pmc1_cmd, STATUS_IBF, False)
        self._outb(self._pmc1_data, reg)
        self._wait_status(self._pmc1_cmd, STATUS_OBF, True)
        return self._inb(self._pmc1_data)

    def _read_rpm_locked(self, fan_id: str) -> Optional[int]:
        spec = FAN_BY_ID[fan_id]
        if not spec.has_tach or spec.rpm_low_cmd is None or spec.rpm_high_cmd is None:
            return 0
        for _ in range(4):
            hi1 = self._pmc2_read(spec.rpm_high_cmd)
            lo = self._pmc2_read(spec.rpm_low_cmd)
            hi2 = self._pmc2_read(spec.rpm_high_cmd)
            if hi1 == hi2:
                return (hi1 << 8) | lo
        return None

    def _set_pwm_locked(self, fan_id: str, pwm_0_255: int) -> None:
        spec = FAN_BY_ID[fan_id]
        val = max(0, min(255, int(round(pwm_0_255))))
        self._touched[fan_id] = True
        for tcmd, tval in zip(spec.curve_temp_cmds, spec.curve_temp_override):
            self._pmc2_write(tcmd, tval)
        for cmd in spec.pwm_write_cmds:
            self._pmc2_write(cmd, val)
        self._pmc2_action(spec.manual_action_cmd)
        self._pwm_shadow[fan_id] = val

    def _set_auto_locked(self, fan_id: str) -> None:
        spec = FAN_BY_ID[fan_id]
        self._pmc2_action(spec.auto_action_cmd)
        self._enable_shadow[fan_id] = 2
        self._touched[fan_id] = False

    def read_fans(self) -> Dict[str, FanReading]:
        out: Dict[str, FanReading] = {}
        can_write = self.writable
        with self._tlock:
            self._acquire_io()
            try:
                for spec in FAN_SPECS:
                    rpm: Optional[int] = None
                    if self._available:
                        try:
                            rpm = self._read_rpm_locked(spec.id)
                        except (OSError, TimeoutError):
                            rpm = None
                    en = self._enable_shadow[spec.id]
                    pwm = self._pwm_shadow[spec.id] if (can_write and en != 2) else None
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
                        pwm_enable=en,
                        writable=can_write,
                    )
            finally:
                self._release_io()
        return out

    def read_ec_temps(self) -> Dict[str, Optional[float]]:
        temps: Dict[str, Optional[float]] = {tid: None for tid, _, _, _ in EC_TEMP_SPECS}
        if not self._available or not self._pmc1_usable:
            return temps
        with self._tlock:
            self._acquire_io()
            try:
                for tid, _ch, reg, _label in EC_TEMP_SPECS:
                    try:
                        raw = self._ec_read(reg)
                        if raw in (0x00, 0xFF):
                            temps[tid] = None
                        else:
                            # Signed 8-bit Celsius
                            val = float(raw - 256 if raw >= 128 else raw)
                            temps[tid] = val if -20.0 < val < 130.0 else None
                    except (OSError, TimeoutError):
                        temps[tid] = None
            finally:
                self._release_io()
        return temps

    def set_pwm(self, fan_id: str, pwm_0_255: int) -> None:
        if not self.writable:
            raise PermissionError("直通后端处于只读模式（请先开启实验性调速写入）")
        with self._tlock:
            self._acquire_io()
            try:
                if self._enable_shadow[fan_id] != 1:
                    self._set_pwm_locked(fan_id, 255)
                    self._enable_shadow[fan_id] = 1
                self._set_pwm_locked(fan_id, pwm_0_255)
            finally:
                self._release_io()

    def set_auto(self, fan_id: str) -> None:
        if not self._available:
            return
        with self._tlock:
            self._acquire_io()
            try:
                self._set_auto_locked(fan_id)
            finally:
                self._release_io()

    def set_full(self, fan_id: str) -> None:
        if not self.writable:
            raise PermissionError("直通后端处于只读模式")
        with self._tlock:
            self._acquire_io()
            try:
                self._set_pwm_locked(fan_id, 255)
                self._enable_shadow[fan_id] = 0
            finally:
                self._release_io()

    def set_auto_all(self) -> List[str]:
        errors: List[str] = []
        if not self._available:
            return errors
        with self._tlock:
            self._acquire_io()
            try:
                for spec in FAN_SPECS:
                    if not self._touched[spec.id] and self._enable_shadow[spec.id] == 2:
                        continue
                    try:
                        self._set_auto_locked(spec.id)
                    except (OSError, TimeoutError) as exc:
                        errors.append(f"{spec.id}: {exc}")
            finally:
                self._release_io()
        return errors

    def force_auto_all(self) -> List[str]:
        """Unconditionally send EC auto commands to all 4 channels (used by restore CLI)."""
        errors: List[str] = []
        if not self._available:
            return errors
        with self._tlock:
            self._acquire_io()
            try:
                for spec in FAN_SPECS:
                    try:
                        self._set_auto_locked(spec.id)
                    except (OSError, TimeoutError) as exc:
                        errors.append(f"{spec.id}: {exc}")
            finally:
                self._release_io()
        return errors

    def _close_locked(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        self._available = False

    def close(self) -> None:
        with self._tlock:
            self._close_locked()
            if self._lock_fd is not None:
                try:
                    os.close(self._lock_fd)
                except OSError:
                    pass
                self._lock_fd = None
