from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Dict, List, Optional


@dataclass(frozen=True)
class FanSpec:
    id: str
    channel: int  # 1-based hwmon index (pwm1..4, fan1..4)
    name: str
    short_name: str
    hw_desc: str
    has_tach: bool
    rpm_low_cmd: Optional[int]
    rpm_high_cmd: Optional[int]
    pwm_write_cmds: tuple[int, ...]
    manual_action_cmd: int
    auto_action_cmd: int
    curve_temp_cmds: tuple[int, ...] = ()
    curve_temp_override: tuple[int, ...] = ()


FAN_SPECS: tuple[FanSpec, ...] = (
    FanSpec(
        id="cpu",
        channel=1,
        name="CPU 风扇",
        short_name="CPU",
        hw_desc="DCR1 / TACH1",
        has_tach=True,
        rpm_low_cmd=0x18,
        rpm_high_cmd=0x19,
        pwm_write_cmds=(0x23, 0x25, 0x27, 0x29),
        manual_action_cmd=0x20,
        auto_action_cmd=0x21,
        curve_temp_cmds=(0x22, 0x24, 0x26, 0x28),
        curve_temp_override=(5, 10, 15, 20),
    ),
    FanSpec(
        id="ssd",
        channel=2,
        name="SSD 风扇",
        short_name="SSD",
        hw_desc="DCR2 / TACH2",
        has_tach=True,
        rpm_low_cmd=0x16,
        rpm_high_cmd=0x17,
        pwm_write_cmds=(0x2F,),
        manual_action_cmd=0x2D,
        auto_action_cmd=0x2E,
    ),
    FanSpec(
        id="hdd",
        channel=3,
        name="HDD 硬盘仓风扇",
        short_name="HDD",
        hw_desc="DCR3+DCR4 双 92mm 共用 / TACH3",
        has_tach=True,
        rpm_low_cmd=0x14,
        rpm_high_cmd=0x15,
        pwm_write_cmds=(0x2C,),
        manual_action_cmd=0x2A,
        auto_action_cmd=0x2B,
    ),
    FanSpec(
        id="pcie",
        channel=4,
        name="PCIe 预留风扇",
        short_name="PCIe",
        hw_desc="DCR5（无转速反馈）",
        has_tach=False,
        rpm_low_cmd=None,
        rpm_high_cmd=None,
        pwm_write_cmds=(0x33, 0x35, 0x37, 0x39),
        manual_action_cmd=0x30,
        auto_action_cmd=0x31,
    ),
)

FAN_BY_ID: Dict[str, FanSpec] = {s.id: s for s in FAN_SPECS}
FAN_IDS: tuple[str, ...] = tuple(s.id for s in FAN_SPECS)

EC_TEMP_SPECS: tuple[tuple[str, int, int, str], ...] = (
    ("ec:cpu", 1, 0x09, "EC CPU 温度"),
    ("ec:system", 2, 0x04, "EC 系统温度"),
    ("ec:board", 3, 0x05, "EC 主板温度"),
    ("ec:ambient", 4, 0x06, "EC 环境温度"),
)


@dataclass
class FanReading:
    id: str
    channel: int
    name: str
    short_name: str
    hw_desc: str
    has_tach: bool
    rpm: Optional[int]
    pwm: Optional[int]         # 0..255
    pwm_pct: Optional[float]   # 0..100
    pwm_enable: Optional[int]  # 0=full, 1=manual, 2=ec_auto
    writable: bool

    def to_dict(self) -> dict:
        return asdict(self)


class FanBackend:
    name: str = "base"
    display_name: str = "Base"

    @property
    def available(self) -> bool:
        return False

    @property
    def writable(self) -> bool:
        return False

    def details(self) -> dict:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "available": self.available,
            "writable": self.writable,
        }

    def read_fans(self) -> Dict[str, FanReading]:
        raise NotImplementedError

    def read_ec_temps(self) -> Dict[str, Optional[float]]:
        return {}

    def set_pwm(self, fan_id: str, pwm_0_255: int) -> None:
        raise PermissionError("当前后端不支持 PWM 写入")

    def set_auto(self, fan_id: str) -> None:
        raise PermissionError("当前后端不支持模式切换")

    def set_full(self, fan_id: str) -> None:
        raise PermissionError("当前后端不支持全速保护写入")

    def set_auto_all(self) -> List[str]:
        """Restore all channels to EC auto. Return list of error messages (empty = OK)."""
        return []

    def close(self) -> None:
        pass
