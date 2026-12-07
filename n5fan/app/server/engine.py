from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, asdict
from typing import Any, Deque, Dict, List, Optional, Tuple

from .config_store import ConfigStore, eval_curve
from .hal import FAN_BY_ID, FAN_IDS, FAN_SPECS, HalManager
from .sensors import SensorHub, SensorReading


@dataclass
class AlertItem:
    code: str
    severity: str  # warning | critical
    zone: str
    message: str
    ts: float

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ZoneRuntime:
    id: str
    effective_mode: str = "ec_auto"
    control_temp_c: Optional[float] = None
    hysteresis_temp_c: Optional[float] = None
    source_used: str = ""
    all_standby: bool = False
    target_pwm_pct: Optional[float] = None
    applied_pwm_pct: Optional[float] = None
    failsafe_active: bool = False
    failsafe_reason: str = ""
    stall_since: Optional[float] = None

    def to_dict(self) -> dict:
        return asdict(self)


class FanControlEngine:
    """
    2-second closed-loop fan controller with piecewise-linear curves, hysteresis,
    slew-rate smoothing, 24h history ring buffer, self-test sweep, heartbeat,
    and all 7 safety failsafes.
    """

    def __init__(
        self,
        hal: HalManager,
        sensors: SensorHub,
        store: ConfigStore,
        state_dir: str,
        history_interval_s: float = 10.0,
    ):
        self.hal = hal
        self.sensors = sensors
        self.store = store
        self.state_dir = state_dir
        self.heartbeat_path = os.path.join(state_dir, "heartbeat")
        self.history_path = os.path.join(state_dir, "history.json")
        self._history_interval_s = history_interval_s

        self._lock = threading.RLock()
        self._tick_lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._started_ts = time.time()
        self._last_tick_ts: float = 0.0
        self._last_history_ts: float = 0.0
        self._last_history_save_ts: float = 0.0

        self._zones: Dict[str, ZoneRuntime] = {fid: ZoneRuntime(id=fid) for fid in FAN_IDS}
        self._last_fans: Dict[str, dict] = {}
        self._last_sensors: Dict[str, dict] = {}
        self._alerts: List[AlertItem] = []

        self._cpu_emergency_latched = False
        self._hdd_emergency_latched = False

        # 24h * 3600s / 10s = 8640 points
        self._history: Deque[dict] = deque(maxlen=8640)
        self._load_history()

        # Self-test state
        self._test_lock = threading.Lock()
        self._test_thread: Optional[threading.Thread] = None
        self._test_stop_ev = threading.Event()
        self._test_state: Dict[str, Any] = {
            "running": False,
            "fan": None,
            "progress": 0,
            "total": 0,
            "current_pwm_pct": None,
            "status": "idle",
            "message": "",
            "points": [],
            "min_start_pwm_pct": None,
            "max_rpm": None,
            "started_ts": None,
            "ended_ts": None,
        }

    # ---- Lifecycle ----
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_ev.clear()
        if hasattr(self.sensors, "start"):
            self.sensors.start()
        self._write_heartbeat()
        self._thread = threading.Thread(target=self._run_loop, name="n5fan-engine", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._test_stop_ev.set()
        self._stop_ev.set()
        if self._test_thread and self._test_thread.is_alive():
            self._test_thread.join(timeout=5.0)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        if hasattr(self.sensors, "stop"):
            self.sensors.stop()
        self._save_history()
        try:
            self.hal.set_auto_all()
        except Exception:
            pass

    def _run_loop(self) -> None:
        while not self._stop_ev.is_set():
            t0 = time.monotonic()
            try:
                self.step_once()
            except Exception as exc:
                with self._lock:
                    self._alerts = [
                        AlertItem(
                            code="engine_error",
                            severity="critical",
                            zone="system",
                            message=f"调速引擎循环异常，已尝试交还 EC 自动: {exc}",
                            ts=time.time(),
                        )
                    ]
                try:
                    self.hal.set_auto_all()
                except Exception:
                    pass
            cfg = self.store.get()
            interval = float(cfg.get("poll_interval_s", 2.0))
            elapsed = time.monotonic() - t0
            wait_s = max(0.2, interval - elapsed)
            self._stop_ev.wait(wait_s)

    def _write_heartbeat(self) -> None:
        """Atomically update heartbeat file so n5fan-watchdog never reads a truncated 0-byte file."""
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            tmp = self.heartbeat_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(f"{int(time.time())}\n")
            os.replace(tmp, self.heartbeat_path)
        except OSError:
            pass

    # ---- Core control tick ----
    def _resolve_zone_temp(
        self,
        zone_id: str,
        sources: List[str],
        sensor_map: Dict[str, SensorReading],
    ) -> Tuple[Optional[float], str, bool]:
        """Return (max_temp_c, winning_source_label, all_hdd_standby)."""
        best_temp: Optional[float] = None
        best_src = ""
        hdd_standby_seen = False
        non_hdd_attempted = False

        for sid in sources:
            sr = sensor_map.get(sid)
            if sr is None:
                non_hdd_attempted = True
                continue
            if sr.temp_c is not None:
                if best_temp is None or sr.temp_c > best_temp:
                    best_temp = sr.temp_c
                    best_src = sr.label
            elif sr.standby and (sid.startswith("hdd:") or sid == "group:hdd_max"):
                hdd_standby_seen = True
            else:
                non_hdd_attempted = True

        all_standby = (best_temp is None) and hdd_standby_seen and not non_hdd_attempted
        return best_temp, best_src, all_standby

    def _resolve_curve(self, cfg: dict, zone_id: str, eff_mode: str) -> List[List[float]]:
        presets = self.store.presets_data["presets"]
        if eff_mode in presets:
            return presets[eff_mode]["zones"][zone_id]
        return cfg["zones"][zone_id]["curve"]

    def _max_cpu_temp(self, sensor_map: Dict[str, SensorReading]) -> Optional[float]:
        vals = [s.temp_c for s in sensor_map.values() if s.group == "cpu" and s.temp_c is not None]
        ec_cpu = sensor_map.get("ec:cpu")
        if ec_cpu and ec_cpu.temp_c is not None:
            vals.append(ec_cpu.temp_c)
        return max(vals) if vals else None

    def _max_hdd_temp(self, sensor_map: Dict[str, SensorReading]) -> Optional[float]:
        vals = [
            s.temp_c for s in sensor_map.values()
            if s.group == "hdd" and s.id != "group:hdd_max" and not s.standby and s.temp_c is not None
        ]
        return max(vals) if vals else None

    def step_once(self) -> None:
        with self._tick_lock:
            self._step_once_serialized()

    def _step_once_serialized(self) -> None:
        now = time.time()
        self._write_heartbeat()

        cfg = self.store.get()
        fs = cfg["failsafe"]
        floors = self.store.presets_data["safety_floors"]

        ec_temps = self.hal.read_ec_temps()
        fan_readings = self.hal.read_fans()
        sensor_map = self.sensors.read_all(ec_temps=ec_temps)
        writable = self.hal.backend.writable

        alerts: List[AlertItem] = []

        # --- Failsafe 3 & 4: Global CPU & HDD thermal emergencies (with hysteresis release) ---
        cpu_max = self._max_cpu_temp(sensor_map)
        hdd_max = self._max_hdd_temp(sensor_map)
        cpu_lim = float(fs["cpu_emergency_c"])
        hdd_lim = float(fs["hdd_emergency_c"])

        if cpu_max is not None:
            if cpu_max >= cpu_lim:
                self._cpu_emergency_latched = True
            elif self._cpu_emergency_latched and cpu_max <= (cpu_lim - 7.0):
                self._cpu_emergency_latched = False
        if hdd_max is not None:
            if hdd_max >= hdd_lim:
                self._hdd_emergency_latched = True
            elif self._hdd_emergency_latched and hdd_max <= (hdd_lim - 5.0):
                self._hdd_emergency_latched = False

        if self._cpu_emergency_latched:
            alerts.append(
                AlertItem(
                    code="cpu_overheat",
                    severity="critical",
                    zone="all",
                    message=f"CPU 温度达到紧急阈值 ({cpu_max}°C ≥ {cpu_lim}°C)，强制全部风扇 100% 全速！",
                    ts=now,
                )
            )
        if self._hdd_emergency_latched:
            alerts.append(
                AlertItem(
                    code="hdd_overheat",
                    severity="critical",
                    zone="hdd",
                    message=f"硬盘温度达到紧急阈值 ({hdd_max}°C ≥ {hdd_lim}°C)，强制 HDD 仓风扇 100% 全速！",
                    ts=now,
                )
            )

        with self._test_lock:
            testing_fan = self._test_state["fan"] if self._test_state["running"] else None

        global_mode = cfg["mode"]

        with self._lock:
            for fid in FAN_IDS:
                zcfg = cfg["zones"][fid]
                zrt = self._zones[fid]
                freading = fan_readings[fid]
                spec = FAN_BY_ID[fid]

                # Determine effective mode for this zone
                ov = zcfg.get("mode_override", "follow")
                eff_mode = global_mode if ov == "follow" else ov
                if not zcfg.get("enabled", True):
                    eff_mode = "ec_auto"
                zrt.effective_mode = eff_mode

                # Resolve bound temperature
                temp_c, src_label, all_standby = self._resolve_zone_temp(
                    fid, zcfg.get("sources", []), sensor_map
                )
                zrt.control_temp_c = temp_c
                zrt.source_used = "全部硬盘休眠中" if all_standby else src_label
                zrt.all_standby = all_standby
                zrt.failsafe_active = False
                zrt.failsafe_reason = ""

                # If this channel is actively undergoing self-test sweep, skip normal write
                if testing_fan == fid:
                    continue

                # If backend is read-only, never attempt hardware writes
                if not writable:
                    zrt.target_pwm_pct = None
                    zrt.applied_pwm_pct = freading.pwm_pct
                    zrt.stall_since = None
                    continue

                # Check thermal emergencies first (even overrides ec_auto if writable!)
                emergency_full = False
                if self._cpu_emergency_latched:
                    emergency_full = True
                    zrt.failsafe_active = True
                    zrt.failsafe_reason = f"CPU 过温保护 ({cpu_max}°C)"
                elif fid == "hdd" and self._hdd_emergency_latched:
                    emergency_full = True
                    zrt.failsafe_active = True
                    zrt.failsafe_reason = f"HDD 过温保护 ({hdd_max}°C)"

                if emergency_full:
                    zrt.target_pwm_pct = 100.0
                    zrt.applied_pwm_pct = 100.0
                    try:
                        self.hal.set_full(fid)
                    except Exception as exc:
                        alerts.append(
                            AlertItem("hal_write_err", "critical", fid, f"{spec.name} 全速写入失败: {exc}", now)
                        )
                    continue

                # Native EC automatic mode
                if eff_mode == "ec_auto":
                    zrt.target_pwm_pct = None
                    zrt.hysteresis_temp_c = temp_c
                    zrt.stall_since = None
                    if freading.pwm_enable != 2:
                        try:
                            self.hal.set_auto(fid)
                        except Exception as exc:
                            alerts.append(
                                AlertItem("hal_auto_err", "warning", fid, f"{spec.name} 恢复 EC 自动失败: {exc}", now)
                            )
                    zrt.applied_pwm_pct = None
                    continue

                # Active software control (quiet / balanced / performance / custom / fixed)
                floor_curve = floors[fid]
                if eff_mode == "fixed":
                    target_pct = float(zcfg["fixed_pwm_pct"])
                    if temp_c is not None:
                        target_pct = max(target_pct, eval_curve(floor_curve, temp_c))
                else:
                    curve = self._resolve_curve(cfg, fid, eff_mode)
                    # Failsafe 1: Missing temperature source -> 100% (except intentional all-HDD standby!)
                    if temp_c is None:
                        if all_standby:
                            # All HDDs are sleeping: hold curve's lowest point calmly without waking them
                            eff_t = float(curve[0][0])
                            zrt.hysteresis_temp_c = eff_t
                            target_pct = eval_curve(curve, eff_t)
                        else:
                            zrt.failsafe_active = True
                            zrt.failsafe_reason = "温度源读取失败 → 100% 满速保护"
                            alerts.append(
                                AlertItem(
                                    code=f"sensor_lost_{fid}",
                                    severity="critical",
                                    zone=fid,
                                    message=f"{spec.name} 绑定的温度源读取失败，已触发 100% 满速保护！",
                                    ts=now,
                                )
                            )
                            zrt.target_pwm_pct = 100.0
                            zrt.applied_pwm_pct = 100.0
                            try:
                                self.hal.set_full(fid)
                            except Exception as exc:
                                alerts.append(
                                    AlertItem("hal_write_err", "critical", fid, f"{spec.name} 写入失败: {exc}", now)
                                )
                            continue
                    else:
                        # Hysteresis: rise immediately, fall only when temp drops by >= hysteresis_c
                        hyst = float(zcfg.get("hysteresis_c", 3.0))
                        prev_t = zrt.hysteresis_temp_c
                        if prev_t is None or temp_c >= prev_t or (prev_t - temp_c) >= hyst:
                            eff_t = temp_c
                            zrt.hysteresis_temp_c = eff_t
                        else:
                            eff_t = prev_t
                        target_pct = max(eval_curve(curve, eff_t), eval_curve(floor_curve, temp_c))

                # Minimum spin-up floor (keep 0% allowed on PCIe when intentionally 0)
                min_start = float(zcfg.get("min_start_pwm_pct", 0.0))
                if target_pct > 0.0 and target_pct < min_start:
                    target_pct = min_start
                target_pct = round(max(0.0, min(100.0, target_pct)), 1)
                zrt.target_pwm_pct = target_pct

                # Failsafe 2: Fan stall detection (only for channels with tachometer)
                stall_triggered = False
                if (
                    fs.get("stall_detect_enabled", True)
                    and spec.has_tach
                    and zrt.applied_pwm_pct is not None
                    and zrt.applied_pwm_pct > float(fs.get("stall_min_pwm_pct", 30.0))
                    and freading.rpm == 0
                ):
                    if zrt.stall_since is None:
                        zrt.stall_since = now
                    elif (now - zrt.stall_since) >= float(fs.get("stall_detect_s", 10.0)):
                        stall_triggered = True
                else:
                    zrt.stall_since = None

                if stall_triggered:
                    zrt.failsafe_active = True
                    zrt.failsafe_reason = "风扇停转告警（RPM=0）→ 100% 尝试重启"
                    alerts.append(
                        AlertItem(
                            code=f"fan_stall_{fid}",
                            severity="critical",
                            zone=fid,
                            message=f"{spec.name} 指令转速 > {fs['stall_min_pwm_pct']}% 但测速持续为 0 RPM，已强制 100% 满速！",
                            ts=now,
                        )
                    )
                    next_pct = 100.0
                else:
                    # Smooth slew-rate limiting
                    prev_pct = zrt.applied_pwm_pct
                    if prev_pct is None:
                        next_pct = target_pct
                    else:
                        diff = target_pct - prev_pct
                        max_up = float(zcfg.get("ramp_up_step_pct", 15.0))
                        max_dn = float(zcfg.get("ramp_down_step_pct", 5.0))
                        if diff > max_up:
                            next_pct = prev_pct + max_up
                        elif diff < -max_dn:
                            next_pct = prev_pct - max_dn
                        else:
                            next_pct = target_pct
                    next_pct = round(max(0.0, min(100.0, next_pct)), 1)

                pwm_byte = int(round(next_pct * 255.0 / 100.0))
                try:
                    self.hal.set_pwm(fid, pwm_byte)
                    zrt.applied_pwm_pct = next_pct
                except Exception as exc:
                    alerts.append(
                        AlertItem("hal_write_err", "critical", fid, f"{spec.name} PWM 写入失败: {exc}", now)
                    )

            # Refresh snapshot after control cycle
            self._last_fans = {fid: fr.to_dict() for fid, fr in fan_readings.items()}
            # Reflect freshly applied PWM in snapshot for immediate UI responsiveness
            for fid in FAN_IDS:
                zrt = self._zones[fid]
                if zrt.applied_pwm_pct is not None and writable:
                    self._last_fans[fid]["pwm_pct"] = zrt.applied_pwm_pct
                    self._last_fans[fid]["pwm"] = int(round(zrt.applied_pwm_pct * 255.0 / 100.0))
                    if zrt.effective_mode != "ec_auto" or zrt.failsafe_active:
                        self._last_fans[fid]["pwm_enable"] = 0 if zrt.failsafe_active else 1
            self._last_sensors = {sid: sr.to_dict() for sid, sr in sensor_map.items()}
            self._alerts = alerts
            self._last_tick_ts = now

            # Append history sample every 10s
            if (now - self._last_history_ts) >= self._history_interval_s:
                self._append_history_locked(now, fan_readings, sensor_map)
                self._last_history_ts = now
                if (now - self._last_history_save_ts) >= 300.0:
                    self._save_history_locked()
                    self._last_history_save_ts = now

    # ---- History ----
    def _append_history_locked(
        self,
        now: float,
        fan_readings: Dict[str, Any],
        sensor_map: Dict[str, SensorReading],
    ) -> None:
        sample = {
            "ts": int(now),
            "rpm": {fid: fan_readings[fid].rpm for fid in FAN_IDS},
            "pwm": {
                fid: (
                    self._zones[fid].applied_pwm_pct
                    if self._zones[fid].applied_pwm_pct is not None
                    else fan_readings[fid].pwm_pct
                )
                for fid in FAN_IDS
            },
            "temps": {
                "cpu": sensor_map["group:cpu_max"].temp_c if "group:cpu_max" in sensor_map else None,
                "nvme": sensor_map["group:nvme_max"].temp_c if "group:nvme_max" in sensor_map else None,
                "hdd": sensor_map["group:hdd_max"].temp_c if "group:hdd_max" in sensor_map else None,
                "pcie": sensor_map["group:pcie_max"].temp_c if "group:pcie_max" in sensor_map else None,
                "ambient": sensor_map["ec:ambient"].temp_c if "ec:ambient" in sensor_map else None,
            },
        }
        self._history.append(sample)

    def _load_history(self) -> None:
        if not os.path.isfile(self.history_path):
            return
        try:
            with open(self.history_path, "r", encoding="utf-8") as fh:
                arr = json.load(fh)
            if isinstance(arr, list):
                cutoff = int(time.time()) - 86400
                for item in arr[-8640:]:
                    if isinstance(item, dict) and int(item.get("ts", 0)) >= cutoff:
                        self._history.append(item)
        except Exception:
            pass

    def _save_history_locked(self) -> None:
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".history.", suffix=".tmp", dir=self.state_dir)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(list(self._history), fh)
            os.replace(tmp, self.history_path)
        except Exception:
            pass

    def _save_history(self) -> None:
        with self._lock:
            self._save_history_locked()

    def get_history(self, hours: float = 24.0, max_points: int = 360) -> List[dict]:
        hours = max(0.1, min(24.0, float(hours)))
        cutoff = int(time.time() - hours * 3600.0)
        with self._lock:
            pts = [p for p in self._history if p.get("ts", 0) >= cutoff]
        if len(pts) <= max_points:
            return pts
        step = len(pts) / float(max_points)
        return [pts[int(i * step)] for i in range(max_points)]

    # ---- Self-test (safe downward PWM->RPM sweep) ----
    @staticmethod
    def _self_test_wait_s(fan_id: str, step_idx: int, override_s: Optional[float]) -> float:
        """Per-channel settle time verified on N5 Pro IT5571 (BIOS 1.05 / EC 0.14):
        - HDD (DCR3+DCR4 / TACH3): staggered DCR update + ~4-5s TACH refresh bucket;
          100% spin-up reaches full speed (~3580 RPM) at ~9s, downward steps settle at ~5s.
        - CPU / SSD / PCIe: settle within 2-3s (give 5s on initial 100% spin-up, 4s thereafter).
        """
        if override_s is not None:
            return float(override_s)
        if fan_id == "hdd":
            return 11.0 if step_idx == 0 else 7.0
        return 5.0 if step_idx == 0 else 4.0

    def start_self_test(self, fan_id: str, step_duration_s: Optional[float] = None) -> Tuple[bool, str]:
        if fan_id not in FAN_BY_ID:
            return False, f"未知风扇通道: {fan_id}"
        if not self.hal.backend.writable:
            return False, "当前处于只读模式，无法执行风扇调速自检（请先启用调速写入）"

        # Pre-check temperature safety
        ec_temps = self.hal.read_ec_temps()
        sensor_map = self.sensors.read_all(ec_temps=ec_temps)
        cpu_t = self._max_cpu_temp(sensor_map)
        if fan_id == "cpu" and cpu_t is not None and cpu_t >= 65.0:
            return False, f"当前 CPU 温度 {cpu_t}°C ≥ 65°C，为安全起见暂停 CPU 风扇自检"

        with self._test_lock:
            if self._test_state["running"]:
                return False, f"已有自检任务正在运行（{self._test_state['fan']}）"
            self._test_stop_ev.clear()
            steps = [100, 80, 65, 50, 40, 30, 25, 20]
            self._test_state = {
                "running": True,
                "fan": fan_id,
                "progress": 0,
                "total": len(steps),
                "current_pwm_pct": 100,
                "status": "running",
                "message": "从 100% 安全逐级降速扫频中…",
                "points": [],
                "min_start_pwm_pct": None,
                "max_rpm": None,
                "started_ts": int(time.time()),
                "ended_ts": None,
            }
            self._test_thread = threading.Thread(
                target=self._run_self_test,
                args=(fan_id, steps, step_duration_s),
                name=f"n5fan-test-{fan_id}",
                daemon=True,
            )
            self._test_thread.start()
        return True, "自检已启动"

    def stop_self_test(self) -> None:
        self._test_stop_ev.set()

    def _run_self_test(self, fan_id: str, steps: List[int], step_duration_s: Optional[float]) -> None:
        spec = FAN_BY_ID[fan_id]
        points: List[dict] = []
        status = "done"
        msg = "自检完成，已自动保存启转点与最大转速"

        try:
            for idx, pct in enumerate(steps):
                if self._test_stop_ev.is_set() or self._stop_ev.is_set():
                    status = "aborted"
                    msg = "自检已被手动中止，风扇已交还正常控制"
                    break

                # Thermal guard on every step
                smap = self.sensors.read_all(ec_temps=self.hal.read_ec_temps())
                cpu_t = self._max_cpu_temp(smap)
                hdd_t = self._max_hdd_temp(smap)
                if (cpu_t is not None and cpu_t >= 75.0) or (hdd_t is not None and hdd_t >= 50.0):
                    status = "aborted"
                    msg = f"温度升高触发安全中止（CPU={cpu_t}°C, HDD={hdd_t}°C），已恢复全速/自动"
                    self.hal.set_full(fan_id)
                    break

                wait_target = self._self_test_wait_s(fan_id, idx, step_duration_s)
                pwm_byte = int(round(pct * 255.0 / 100.0))
                with self._test_lock:
                    self._test_state["current_pwm_pct"] = pct
                    self._test_state["progress"] = idx
                    self._test_state["message"] = (
                        f"测试 {spec.name}: PWM {pct}% ({idx + 1}/{len(steps)}，稳定等待 {wait_target:g}s)…"
                    )
                self.hal.set_pwm(fan_id, pwm_byte)

                # Wait wait_target in 0.25s slices for responsive abort
                waited = 0.0
                while waited < wait_target:
                    if self._test_stop_ev.is_set() or self._stop_ev.is_set():
                        break
                    sl = min(0.25, wait_target - waited)
                    time.sleep(sl)
                    waited += sl

                if self._test_stop_ev.is_set() or self._stop_ev.is_set():
                    status = "aborted"
                    msg = "自检已中止"
                    break

                freading = self.hal.read_fans()[fan_id]
                rpm = freading.rpm if freading.rpm is not None else 0
                points.append({"pwm_pct": pct, "rpm": rpm})
                with self._test_lock:
                    self._test_state["points"] = list(points)
                    self._test_state["progress"] = idx + 1

                # Stop descending early once a tach-equipped fan stalls
                if spec.has_tach and rpm == 0:
                    break

            # Summarize calibration
            valid_rpms = [p["rpm"] for p in points if p["rpm"] and p["rpm"] > 0]
            max_rpm = max(valid_rpms) if valid_rpms else (0 if not spec.has_tach else None)
            spinning_pwms = [p["pwm_pct"] for p in points if p["rpm"] and p["rpm"] > 0]
            min_start = min(spinning_pwms) if spinning_pwms else None
            if min_start is not None:
                # Add +5% spin-up safety margin, capped at 50%
                min_start_safe = min(50.0, float(min_start) + 5.0)
            else:
                min_start_safe = None

            if status == "done" and spec.has_tach and not valid_rpms:
                status = "failed"
                msg = f"{spec.name} 100% 满速扫频仍读到 0 RPM，扫频失败（已恢复 EC 自动，请检查驱动或风扇接线）"
            elif status == "done":
                zpatch: Dict[str, Any] = {
                    "calibration": {
                        "ts": int(time.time()),
                        "points": list(reversed(points)),
                        "max_rpm": max_rpm,
                        "min_start_pwm_pct": min_start_safe,
                    }
                }
                if min_start_safe is not None and spec.has_tach:
                    zpatch["min_start_pwm_pct"] = min_start_safe
                self.store.update_zone(fan_id, zpatch)

            with self._test_lock:
                self._test_state["min_start_pwm_pct"] = min_start_safe
                self._test_state["max_rpm"] = max_rpm
        except Exception as exc:
            status = "failed"
            msg = f"自检失败: {exc}"
        finally:
            # Return channel cleanly to EC auto if global mode is ec_auto, else let next loop resume
            try:
                cfg = self.store.get()
                if cfg.get("mode") == "ec_auto" or cfg["zones"][fan_id].get("mode_override") == "ec_auto":
                    self.hal.set_auto(fan_id)
            except Exception:
                pass
            with self._test_lock:
                self._test_state["running"] = False
                self._test_state["status"] = status
                self._test_state["message"] = msg
                self._test_state["ended_ts"] = int(time.time())

    # ---- Emergency restore & mode helpers ----
    def restore_ec_auto(self) -> List[str]:
        self.stop_self_test()
        cfg = self.store.get()
        cfg["mode"] = "ec_auto"
        for fid in FAN_IDS:
            cfg["zones"][fid]["mode_override"] = "follow"
        self.store.save(cfg)
        with self._lock:
            self._cpu_emergency_latched = False
            self._hdd_emergency_latched = False
            for z in self._zones.values():
                z.failsafe_active = False
                z.failsafe_reason = ""
                z.stall_since = None
                z.applied_pwm_pct = None
                z.target_pwm_pct = None
        return self.hal.set_auto_all()

    def get_status(self) -> dict:
        cfg = self.store.get()
        with self._lock:
            fans = copy.deepcopy(self._last_fans)
            sensors = copy.deepcopy(self._last_sensors)
            zones = {fid: z.to_dict() for fid, z in self._zones.items()}
            alerts = [a.to_dict() for a in self._alerts]
            last_tick = self._last_tick_ts
        with self._test_lock:
            test_snap = copy.deepcopy(self._test_state)

        return {
            "ok": True,
            "ts": int(time.time()),
            "config_rev": self.store.revision,
            "uptime_s": int(time.time() - self._started_ts),
            "last_tick_ts": int(last_tick),
            "mode": cfg["mode"],
            "experimental_write": cfg["experimental_write"],
            "allow_devport_fallback": cfg["allow_devport_fallback"],
            "board": self.hal.board.to_dict(),
            "backend": self.hal.backend.details(),
            "fans": fans,
            "zones": zones,
            "sensors": sensors,
            "alerts": alerts,
            "self_test": test_snap,
            "safety_floors": self.store.presets_data["safety_floors"],
            "presets": {
                k: {"label": v["label"], "desc": v["desc"], "zones": v["zones"]}
                for k, v in self.store.presets_data["presets"].items()
            },
        }
