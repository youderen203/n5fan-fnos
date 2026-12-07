from __future__ import annotations

import copy
import json
import os
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from .hal.base import FAN_IDS

VALID_MODES = ("ec_auto", "quiet", "balanced", "performance", "custom", "fixed")


def _safe_float(val: Any, default: float) -> float:
    if val is None:
        return float(default)
    try:
        return float(val)
    except (ValueError, TypeError):
        return float(default)


def _valid_calibration(obj: Any) -> Optional[dict]:
    if not isinstance(obj, dict):
        return None
    pts = obj.get("points")
    if isinstance(pts, list) and len(pts) > 0:
        return copy.deepcopy(obj)
    if obj.get("ts") is not None and (obj.get("max_rpm") is not None or obj.get("min_start_pwm_pct") is not None):
        return copy.deepcopy(obj)
    return None


def eval_curve(points: List[List[float]], temp_c: float) -> float:
    """Piecewise-linear interpolation over sorted [[temp, pwm_pct], ...] points."""
    if not points:
        return 100.0
    pts = sorted(((float(p[0]), float(p[1])) for p in points), key=lambda x: x[0])
    if temp_c <= pts[0][0]:
        return max(0.0, min(100.0, pts[0][1]))
    if temp_c >= pts[-1][0]:
        return max(0.0, min(100.0, pts[-1][1]))
    for i in range(len(pts) - 1):
        t0, p0 = pts[i]
        t1, p1 = pts[i + 1]
        if t0 <= temp_c <= t1:
            if t1 == t0:
                return max(0.0, min(100.0, max(p0, p1)))
            ratio = (temp_c - t0) / (t1 - t0)
            return max(0.0, min(100.0, p0 + ratio * (p1 - p0)))
    return max(0.0, min(100.0, pts[-1][1]))


def load_presets_data(data_dir: str) -> dict:
    pfile = os.path.join(data_dir, "presets.json")
    with open(pfile, "r", encoding="utf-8") as fh:
        return json.load(fh)


def clamp_curve_to_floor(
    curve: List[List[float]],
    floor_curve: List[List[float]],
) -> List[List[float]]:
    """Sort, deduplicate, ensure monotonic PWM, and enforce safety floor curve."""
    cleaned: List[Tuple[float, float]] = []
    for pt in curve:
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
            continue
        t = round(max(0.0, min(110.0, float(pt[0]))), 1)
        p = round(max(0.0, min(100.0, float(pt[1]))), 1)
        cleaned.append((t, p))
    if len(cleaned) < 2:
        cleaned = [(float(x[0]), float(x[1])) for x in floor_curve]

    # Sort by temp, keep max pwm on duplicate temps
    by_temp: Dict[float, float] = {}
    for t, p in cleaned:
        by_temp[t] = max(by_temp.get(t, 0.0), p)
    ordered = sorted(by_temp.items(), key=lambda x: x[0])

    # Enforce safety floor + monotonic non-decreasing PWM
    out: List[List[float]] = []
    prev_pwm = 0.0
    for t, p in ordered:
        floor_p = eval_curve(floor_curve, t)
        p_safe = round(max(p, floor_p, prev_pwm), 1)
        p_safe = min(100.0, p_safe)
        prev_pwm = p_safe
        out.append([t, p_safe])
    return out


def build_default_config(presets_data: dict) -> dict:
    bal = presets_data["presets"]["balanced"]["zones"]
    def_src = presets_data["default_sources"]
    zones: Dict[str, Any] = {}
    default_min_start = {"cpu": 25, "ssd": 20, "hdd": 20, "pcie": 0}
    for fid in FAN_IDS:
        zones[fid] = {
            "enabled": True,
            "mode_override": "follow",  # follow | ec_auto | custom | fixed
            "sources": list(def_src.get(fid, [])),
            "curve": copy.deepcopy(bal[fid]),
            "fixed_pwm_pct": 50.0,
            "hysteresis_c": 3.0,
            "ramp_up_step_pct": 15.0,
            "ramp_down_step_pct": 5.0,
            "min_start_pwm_pct": float(default_min_start.get(fid, 20)),
            "calibration": None,
        }
    return {
        "version": 1,
        "mode": "ec_auto",
        "experimental_write": False,
        "allow_devport_fallback": True,
        "auto_build_kmod": True,
        "poll_interval_s": 2.0,
        "failsafe": {
            "cpu_emergency_c": 95.0,
            "hdd_emergency_c": 55.0,
            "stall_detect_enabled": True,
            "stall_detect_s": 10.0,
            "stall_min_pwm_pct": 30.0,
        },
        "zones": zones,
    }


def validate_and_normalize_config(
    raw: dict,
    presets_data: dict,
    existing: Optional[dict] = None,
    preserve_calibration: bool = False,
) -> dict:
    base = copy.deepcopy(existing) if isinstance(existing, dict) else build_default_config(presets_data)
    # Ensure schema defaults exist even when merging onto an older existing dict
    defaults = build_default_config(presets_data)
    for k, v in defaults.items():
        if k not in base:
            base[k] = copy.deepcopy(v)
    if not isinstance(base.get("failsafe"), dict):
        base["failsafe"] = copy.deepcopy(defaults["failsafe"])
    if not isinstance(base.get("zones"), dict):
        base["zones"] = copy.deepcopy(defaults["zones"])
    for fid in FAN_IDS:
        if not isinstance(base["zones"].get(fid), dict):
            base["zones"][fid] = copy.deepcopy(defaults["zones"][fid])

    floors = presets_data["safety_floors"]

    if not isinstance(raw, dict):
        return base

    if "mode" in raw and raw["mode"] is not None:
        mode = str(raw["mode"])
        if mode not in VALID_MODES:
            raise ValueError(f"不支持的模式: {mode}")
        base["mode"] = mode

    if "experimental_write" in raw and raw["experimental_write"] is not None:
        base["experimental_write"] = bool(raw["experimental_write"])
    if "allow_devport_fallback" in raw and raw["allow_devport_fallback"] is not None:
        base["allow_devport_fallback"] = bool(raw["allow_devport_fallback"])
    if "auto_build_kmod" in raw and raw["auto_build_kmod"] is not None:
        base["auto_build_kmod"] = bool(raw["auto_build_kmod"])

    poll_s = _safe_float(raw.get("poll_interval_s"), base["poll_interval_s"])
    base["poll_interval_s"] = round(max(1.0, min(10.0, poll_s)), 1)

    fs_in = raw.get("failsafe") if isinstance(raw.get("failsafe"), dict) else {}
    fs = base["failsafe"]
    fs["cpu_emergency_c"] = round(max(75.0, min(95.0, _safe_float(fs_in.get("cpu_emergency_c"), fs["cpu_emergency_c"]))), 1)
    fs["hdd_emergency_c"] = round(max(45.0, min(55.0, _safe_float(fs_in.get("hdd_emergency_c"), fs["hdd_emergency_c"]))), 1)
    if "stall_detect_enabled" in fs_in and fs_in["stall_detect_enabled"] is not None:
        fs["stall_detect_enabled"] = bool(fs_in["stall_detect_enabled"])
    fs["stall_detect_s"] = round(max(5.0, min(60.0, _safe_float(fs_in.get("stall_detect_s"), fs["stall_detect_s"]))), 1)
    fs["stall_min_pwm_pct"] = round(max(15.0, min(80.0, _safe_float(fs_in.get("stall_min_pwm_pct"), fs["stall_min_pwm_pct"]))), 1)

    zones_in = raw.get("zones") if isinstance(raw.get("zones"), dict) else {}
    for fid in FAN_IDS:
        z_in = zones_in.get(fid) if isinstance(zones_in.get(fid), dict) else {}
        z = base["zones"][fid]
        prev_cal = _valid_calibration(z.get("calibration"))

        if "enabled" in z_in and z_in["enabled"] is not None:
            z["enabled"] = bool(z_in["enabled"])

        if "mode_override" in z_in and z_in["mode_override"] is not None:
            ov = str(z_in["mode_override"])
            if ov in ("follow", "ec_auto", "custom", "fixed"):
                z["mode_override"] = ov

        if isinstance(z_in.get("sources"), list):
            srcs = [str(s).strip() for s in z_in["sources"] if str(s).strip()]
            if srcs:
                z["sources"] = srcs

        floor_curve = floors[fid]
        if isinstance(z_in.get("curve"), list) and len(z_in["curve"]) >= 2:
            z["curve"] = clamp_curve_to_floor(z_in["curve"], floor_curve)
        else:
            z["curve"] = clamp_curve_to_floor(z["curve"], floor_curve)

        min_floor_val = float(floor_curve[0][1])
        fixed = _safe_float(z_in.get("fixed_pwm_pct"), z["fixed_pwm_pct"])
        z["fixed_pwm_pct"] = round(max(min_floor_val, min(100.0, fixed)), 1)

        z["hysteresis_c"] = round(max(0.0, min(10.0, _safe_float(z_in.get("hysteresis_c"), z["hysteresis_c"]))), 1)
        z["ramp_up_step_pct"] = round(max(2.0, min(100.0, _safe_float(z_in.get("ramp_up_step_pct"), z["ramp_up_step_pct"]))), 1)
        z["ramp_down_step_pct"] = round(max(1.0, min(50.0, _safe_float(z_in.get("ramp_down_step_pct"), z["ramp_down_step_pct"]))), 1)
        z["min_start_pwm_pct"] = round(max(0.0, min(60.0, _safe_float(z_in.get("min_start_pwm_pct"), z["min_start_pwm_pct"]))), 1)

        in_cal = _valid_calibration(z_in.get("calibration"))
        if in_cal is not None:
            z["calibration"] = in_cal
        elif preserve_calibration and prev_cal is not None:
            # Never allow stale frontend payloads (with calibration=null/omitted) to wipe server-owned calibration!
            z["calibration"] = prev_cal
        elif "calibration" in z_in and z_in["calibration"] is None and not preserve_calibration:
            z["calibration"] = None

    return base


def _atomic_write_json(path: str, payload: dict) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".config.", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


class ConfigStore:
    def __init__(self, state_dir: str, data_dir: str, etc_dir: Optional[str] = None):
        import threading
        self._lock = threading.RLock()
        self.state_dir = state_dir
        self.data_dir = data_dir
        self.etc_dir = etc_dir or None
        self.config_path = os.path.join(state_dir, "config.json")
        self.backup_path = os.path.join(state_dir, "config.json.bak")
        self.etc_config_path = os.path.join(self.etc_dir, "config.json") if self.etc_dir else None
        self.etc_upgrade_bak = os.path.join(self.etc_dir, "config.json.upgrade-bak") if self.etc_dir else None
        self.presets_data = load_presets_data(data_dir)
        self._rev = 1
        self._config = self.load()

    @property
    def revision(self) -> int:
        with self._lock:
            return self._rev

    def _candidate_paths(self) -> List[str]:
        paths = [self.config_path]
        if self.etc_config_path:
            paths.append(self.etc_config_path)
        paths.append(self.backup_path)
        if self.etc_upgrade_bak:
            paths.append(self.etc_upgrade_bak)
        return paths

    def load(self) -> dict:
        loaded_from: Optional[str] = None
        parsed: Optional[dict] = None
        for path in self._candidate_paths():
            if not path or not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict):
                    parsed = validate_and_normalize_config(raw, self.presets_data)
                    loaded_from = path
                    break
            except Exception:
                continue

        if parsed is not None:
            # If recovered from backup/etc mirror, heal primary config_path automatically
            if loaded_from != self.config_path:
                try:
                    _atomic_write_json(self.config_path, parsed)
                except OSError:
                    pass
            return parsed
        return build_default_config(self.presets_data)

    def reload(self) -> dict:
        with self._lock:
            self._config = self.load()
            self._rev += 1
            return copy.deepcopy(self._config)

    def get(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._config)

    def _persist_locked(self, validated: dict) -> dict:
        # Keep a rolling backup of the previous valid config before replacing
        if os.path.isfile(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8") as fh:
                    prev = json.load(fh)
                if isinstance(prev, dict):
                    _atomic_write_json(self.backup_path, prev)
            except Exception:
                pass
        _atomic_write_json(self.config_path, validated)
        # Dual-location mirror in TRIM_PKGETC for bulletproof survival across fnOS upgrades
        if self.etc_config_path:
            try:
                _atomic_write_json(self.etc_config_path, validated)
            except OSError:
                pass
        self._config = validated
        self._rev += 1
        return copy.deepcopy(validated)

    def save(self, new_cfg: dict, preserve_calibration: bool = True) -> dict:
        with self._lock:
            validated = validate_and_normalize_config(
                new_cfg,
                self.presets_data,
                existing=self._config,
                preserve_calibration=preserve_calibration,
            )
            return self._persist_locked(validated)

    def patch(self, partial: dict, preserve_calibration: bool = True) -> dict:
        """Atomically merge a partial config update onto the latest in-memory config."""
        with self._lock:
            validated = validate_and_normalize_config(
                partial,
                self.presets_data,
                existing=self._config,
                preserve_calibration=preserve_calibration,
            )
            return self._persist_locked(validated)

    def update_zone(self, fan_id: str, zone_patch: dict, preserve_calibration: bool = True) -> dict:
        """Atomically update a single fan zone without touching other zones or calibrations."""
        if fan_id not in FAN_IDS:
            raise ValueError(f"未知风扇通道: {fan_id}")
        return self.patch({"zones": {fan_id: zone_patch}}, preserve_calibration=preserve_calibration)
