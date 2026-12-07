from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, asdict
from typing import Dict, List, Optional

from .hal.base import EC_TEMP_SPECS


@dataclass
class SensorReading:
    id: str
    label: str
    group: str  # cpu | gpu | nvme | hdd | ec | pcie
    temp_c: Optional[float]
    standby: bool = False
    detail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _read_str(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().replace("\x00", "").strip()
    except OSError:
        return ""


def _read_milli_c(path: str) -> Optional[float]:
    raw = _read_str(path)
    if not raw:
        return None
    try:
        v = int(raw) / 1000.0
    except ValueError:
        return None
    if -30.0 < v < 150.0:
        return round(v, 1)
    return None


def parse_smartctl_temp(output: str) -> Optional[float]:
    """Parse drive temperature from smartctl -A output (SATA/SAS/NVMe)."""
    # 1) Standard SMART table attribute 194 (Temperature_Celsius) or 190 (Airflow_Temperature_Cel)
    for attr_id in ("194", "190"):
        pattern = re.compile(rf"^\s*{attr_id}\s+\S+.*?\s(\d+)(?:\s*\(.*\))?\s*$", re.MULTILINE)
        m = pattern.search(output)
        if m:
            v = float(m.group(1))
            if 0.0 < v < 110.0:
                return v
    # 2) SAS / generic "Current Drive Temperature: 36 C" or "Temperature: 38 Celsius"
    for pat in (
        r"Current Drive Temperature:\s*(\d+)\s*C",
        r"Temperature:\s*(\d+)\s*Celsius",
    ):
        m = re.search(pat, output, re.IGNORECASE)
        if m:
            v = float(m.group(1))
            if 0.0 < v < 110.0:
                return v
    return None


def parse_smartctl_model(output: str) -> str:
    for pat in (
        r"Device Model:\s*(.+)",
        r"Model Number:\s*(.+)",
        r"Product:\s*(.+)",
    ):
        m = re.search(pat, output)
        if m:
            return m.group(1).strip()
    return ""


class SensorHub:
    """
    Aggregates CPU (k10temp/coretemp), iGPU (amdgpu), NVMe, EC, discrete GPU,
    and SATA/SAS HDD temperatures.

    CRITICAL NAS RULE: Never wake sleeping/standby HDDs!
    """

    def __init__(
        self,
        hwmon_root: str = "/sys/class/hwmon",
        block_root: str = "/sys/block",
        hdd_poll_interval: float = 15.0,
        gpu_poll_interval: float = 4.0,
    ):
        self._hwmon_root = hwmon_root
        self._block_root = block_root
        self._hdd_poll_interval = hdd_poll_interval
        self._gpu_poll_interval = gpu_poll_interval

        self._lock = threading.Lock()
        self._hdd_cache: List[SensorReading] = []
        self._hdd_last_ts: float = 0.0
        self._gpu_cache: List[SensorReading] = []
        self._gpu_last_ts: float = 0.0

        self._smartctl = shutil.which("smartctl")
        self._hdparm = shutil.which("hdparm")
        self._nvidia_smi = shutil.which("nvidia-smi")

        self._bg_stop = threading.Event()
        self._bg_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Start non-blocking background poller for smartctl (HDD) and nvidia-smi (GPU)."""
        if self._bg_thread and self._bg_thread.is_alive():
            return
        self._bg_stop.clear()
        self._bg_thread = threading.Thread(target=self._bg_loop, name="n5fan-sensors-bg", daemon=True)
        self._bg_thread.start()

    def stop(self) -> None:
        self._bg_stop.set()
        if self._bg_thread and self._bg_thread.is_alive():
            self._bg_thread.join(timeout=3.0)

    def _bg_loop(self) -> None:
        while not self._bg_stop.is_set():
            now = time.monotonic()
            try:
                if not self._hdd_last_ts or (now - self._hdd_last_ts) >= self._hdd_poll_interval:
                    self._refresh_hdd_temps_sync()
            except Exception:
                pass
            try:
                if self._nvidia_smi and (not self._gpu_last_ts or (now - self._gpu_last_ts) >= self._gpu_poll_interval):
                    self._refresh_nvidia_temps_sync()
            except Exception:
                pass
            self._bg_stop.wait(2.0)

    def _scan_hwmon_sensors(self) -> List[SensorReading]:
        out: List[SensorReading] = []
        if not os.path.isdir(self._hwmon_root):
            return out
        try:
            entries = sorted(os.listdir(self._hwmon_root))
        except OSError:
            return out

        nvme_idx = 0
        for entry in entries:
            hpath = os.path.join(self._hwmon_root, entry)
            name = _read_str(os.path.join(hpath, "name"))
            if not name or name in ("minisforum_n5_it5571", "drivetemp"):
                continue

            # Find temp*_input files
            try:
                files = sorted(os.listdir(hpath))
            except OSError:
                continue
            temp_inputs = [f for f in files if re.match(r"^temp\d+_input$", f)]
            if not temp_inputs:
                continue

            if name in ("k10temp", "zenpower", "coretemp"):
                for tf in temp_inputs:
                    idx = tf[4:-6]
                    lbl = _read_str(os.path.join(hpath, f"temp{idx}_label")) or f"temp{idx}"
                    val = _read_milli_c(os.path.join(hpath, tf))
                    sid = f"cpu:{name}:{lbl.lower().replace(' ', '_')}"
                    out.append(
                        SensorReading(
                            id=sid,
                            label=f"CPU {lbl} ({name})",
                            group="cpu",
                            temp_c=val,
                            detail=entry,
                        )
                    )
            elif name == "amdgpu":
                for tf in temp_inputs:
                    idx = tf[4:-6]
                    lbl = _read_str(os.path.join(hpath, f"temp{idx}_label")) or f"temp{idx}"
                    val = _read_milli_c(os.path.join(hpath, tf))
                    sid = f"gpu:amdgpu:{entry}:{lbl.lower().replace(' ', '_')}"
                    out.append(
                        SensorReading(
                            id=sid,
                            label=f"AMD 核显 {lbl}",
                            group="gpu",
                            temp_c=val,
                            detail=entry,
                        )
                    )
            elif name == "nvme":
                nvme_idx += 1
                model = _read_str(os.path.join(hpath, "device", "model")) or f"NVMe #{nvme_idx}"
                # Prefer Composite (temp1_input) to avoid noisy duplicate sub-sensors
                chosen = "temp1_input" if "temp1_input" in temp_inputs else temp_inputs[0]
                idx = chosen[4:-6]
                lbl = _read_str(os.path.join(hpath, f"temp{idx}_label")) or "Composite"
                val = _read_milli_c(os.path.join(hpath, chosen))
                dev_link = os.path.basename(os.path.realpath(os.path.join(hpath, "device"))) if os.path.exists(os.path.join(hpath, "device")) else f"nvme{nvme_idx-1}"
                out.append(
                    SensorReading(
                        id=f"nvme:{dev_link}",
                        label=f"NVMe {dev_link} ({model})",
                        group="nvme",
                        temp_c=val,
                        detail=lbl,
                    )
                )
            elif name in ("iwlwifi_1", "r8169", "atlantic", "aquantia", "igc", "mlx5_core", "nouveau", "corsaircpro"):
                tf = temp_inputs[0]
                idx = tf[4:-6]
                lbl = _read_str(os.path.join(hpath, f"temp{idx}_label")) or name
                val = _read_milli_c(os.path.join(hpath, tf))
                out.append(
                    SensorReading(
                        id=f"pcie:{name}:{entry}",
                        label=f"PCIe {name} ({lbl})",
                        group="pcie",
                        temp_c=val,
                        detail=entry,
                    )
                )
        return out

    def _discover_sata_disks(self) -> List[tuple[str, str]]:
        """Return list of (dev_name, sysfs_model) for non-removable sd* drives."""
        disks: List[tuple[str, str]] = []
        if not os.path.isdir(self._block_root):
            return disks
        try:
            names = sorted(os.listdir(self._block_root))
        except OSError:
            return disks
        for name in names:
            if not re.match(r"^sd[a-z]+$", name):
                continue
            bdir = os.path.join(self._block_root, name)
            # Skip removable USB thumb drives (e.g. boot flash)
            if _read_str(os.path.join(bdir, "removable")) == "1":
                continue
            model = _read_str(os.path.join(bdir, "device", "model"))
            disks.append((name, model))
        return disks

    def _find_drivetemp_map(self) -> Dict[str, str]:
        """Map block device name (e.g. 'sda') -> drivetemp temp1_input path."""
        mapping: Dict[str, str] = {}
        if not os.path.isdir(self._hwmon_root):
            return mapping
        try:
            entries = sorted(os.listdir(self._hwmon_root))
        except OSError:
            return mapping
        for entry in entries:
            hpath = os.path.join(self._hwmon_root, entry)
            if _read_str(os.path.join(hpath, "name")) != "drivetemp":
                continue
            tpath = os.path.join(hpath, "temp1_input")
            block_dir = os.path.join(hpath, "device", "block")
            if os.path.isdir(block_dir) and os.path.isfile(tpath):
                try:
                    for bname in os.listdir(block_dir):
                        mapping[bname] = tpath
                except OSError:
                    pass
        return mapping

    def _refresh_hdd_temps_sync(self) -> List[SensorReading]:
        disks = self._discover_sata_disks()
        drivetemp_map = self._find_drivetemp_map()
        results: List[SensorReading] = []

        for dev_name, sys_model in disks:
            dev_path = f"/dev/{dev_name}"
            temp_c: Optional[float] = None
            standby = False
            confirmed_awake = False
            model = sys_model

            if self._smartctl and os.path.exists(dev_path):
                try:
                    proc = subprocess.run(
                        [self._smartctl, "-n", "standby", "-A", "-i", dev_path],
                        capture_output=True,
                        text=True,
                        timeout=3,
                    )
                    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
                    # smartctl exit code bit 1 (0x02) with -n standby means device is sleeping/standby OR unreadable -> DO NOT WAKE
                    if (proc.returncode & 2) or re.search(r"STANDBY|SLEEP", out, re.IGNORECASE):
                        if re.search(r"STANDBY|SLEEP", out, re.IGNORECASE):
                            standby = True
                    else:
                        confirmed_awake = True
                        temp_c = parse_smartctl_temp(out)
                        parsed_model = parse_smartctl_model(out)
                        if parsed_model:
                            model = parsed_model
                except (OSError, subprocess.SubprocessError):
                    pass
            elif dev_name in drivetemp_map and self._hdparm and os.path.exists(dev_path):
                # Without smartctl, only read drivetemp when hdparm -C explicitly confirms active/idle!
                try:
                    proc = subprocess.run(
                        [self._hdparm, "-C", dev_path],
                        capture_output=True,
                        text=True,
                        timeout=3,
                    )
                    hout = proc.stdout or ""
                    if re.search(r"standby|sleeping", hout, re.IGNORECASE):
                        standby = True
                    elif re.search(r"active|idle", hout, re.IGNORECASE):
                        confirmed_awake = True
                except (OSError, subprocess.SubprocessError):
                    pass

            # Only touch drivetemp when power state was EXPLICITLY confirmed active (never risk waking standby drive)
            if confirmed_awake and not standby and temp_c is None and dev_name in drivetemp_map:
                temp_c = _read_milli_c(drivetemp_map[dev_name])

            label = f"HDD /dev/{dev_name}" + (f" ({model})" if model else "")
            results.append(
                SensorReading(
                    id=f"hdd:{dev_name}",
                    label=label,
                    group="hdd",
                    temp_c=temp_c,
                    standby=standby,
                    detail="休眠中（免唤醒）" if standby else (model or dev_name),
                )
            )

        with self._lock:
            self._hdd_cache = results
            self._hdd_last_ts = time.monotonic()
        return list(results)

    def _poll_hdd_temps(self) -> List[SensorReading]:
        # If background poller is active, ALWAYS return cache immediately (<1ms, never block control loop/heartbeat)
        if self._bg_thread and self._bg_thread.is_alive():
            with self._lock:
                return list(self._hdd_cache)
        now = time.monotonic()
        with self._lock:
            if self._hdd_last_ts and (now - self._hdd_last_ts) < self._hdd_poll_interval:
                return list(self._hdd_cache)
        return self._refresh_hdd_temps_sync()

    def _refresh_nvidia_temps_sync(self) -> List[SensorReading]:
        if not self._nvidia_smi:
            return []
        results: List[SensorReading] = []
        try:
            proc = subprocess.run(
                [self._nvidia_smi, "--query-gpu=index,name,temperature.gpu", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if proc.returncode == 0:
                for line in (proc.stdout or "").splitlines():
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) >= 3:
                        idx, gname, tstr = parts[0], parts[1], parts[2]
                        try:
                            tv = round(float(tstr), 1)
                        except ValueError:
                            tv = None
                        results.append(
                            SensorReading(
                                id=f"nvidia:gpu{idx}",
                                label=f"NVIDIA GPU{idx} ({gname})",
                                group="pcie",
                                temp_c=tv,
                                detail=gname,
                            )
                        )
        except (OSError, subprocess.SubprocessError):
            pass

        with self._lock:
            self._gpu_cache = results
            self._gpu_last_ts = time.monotonic()
        return list(results)

    def _poll_nvidia_temps(self) -> List[SensorReading]:
        if not self._nvidia_smi:
            return []
        if self._bg_thread and self._bg_thread.is_alive():
            with self._lock:
                return list(self._gpu_cache)
        now = time.monotonic()
        with self._lock:
            if self._gpu_last_ts and (now - self._gpu_last_ts) < self._gpu_poll_interval:
                return list(self._gpu_cache)
        return self._refresh_nvidia_temps_sync()

    def read_all(self, ec_temps: Optional[Dict[str, Optional[float]]] = None) -> Dict[str, SensorReading]:
        sensors: Dict[str, SensorReading] = {}

        # 1) Kernel hwmon (k10temp, amdgpu, nvme, pcie NIC/GPU)
        for s in self._scan_hwmon_sensors():
            sensors[s.id] = s

        # 2) EC temperatures from active HAL
        ec_map = ec_temps or {}
        for tid, _ch, _reg, label in EC_TEMP_SPECS:
            sensors[tid] = SensorReading(
                id=tid,
                label=label,
                group="ec",
                temp_c=ec_map.get(tid),
                detail="IT5571 EC",
            )

        # 3) SATA/SAS HDDs (no-wake cached)
        for s in self._poll_hdd_temps():
            sensors[s.id] = s

        # 4) Discrete NVIDIA GPUs (cached)
        for s in self._poll_nvidia_temps():
            sensors[s.id] = s

        # 5) Virtual aggregate groups for simple, robust zone bindings
        cpu_vals = [
            s.temp_c for s in sensors.values()
            if s.group == "cpu" and s.temp_c is not None
        ]
        if not cpu_vals and sensors.get("ec:cpu") and sensors["ec:cpu"].temp_c is not None:
            cpu_vals = [sensors["ec:cpu"].temp_c]  # type: ignore[list-item]
        sensors["group:cpu_max"] = SensorReading(
            id="group:cpu_max",
            label="全部 CPU 最高温（自动优选 k10temp）",
            group="cpu",
            temp_c=max(cpu_vals) if cpu_vals else None,
            detail="虚拟聚合源",
        )

        nvme_vals = [
            s.temp_c for s in sensors.values()
            if s.group == "nvme" and s.temp_c is not None
        ]
        sensors["group:nvme_max"] = SensorReading(
            id="group:nvme_max",
            label="全部 NVMe SSD 最高温",
            group="nvme",
            temp_c=max(nvme_vals) if nvme_vals else None,
            detail="虚拟聚合源",
        )

        hdd_list = [s for s in sensors.values() if s.group == "hdd"]
        hdd_awake_vals = [s.temp_c for s in hdd_list if not s.standby and s.temp_c is not None]
        hdd_all_standby = bool(hdd_list) and all(s.standby for s in hdd_list)
        hdd_temp: Optional[float] = max(hdd_awake_vals) if hdd_awake_vals else None
        hdd_detail = "全部硬盘休眠中" if hdd_all_standby else "虚拟聚合源"
        # If no SATA HDDs are installed at all (e.g. NVMe-only NAS), fall back to EC system/board temp
        # so the HDD bay fans stay smoothly regulated instead of triggering a false sensor-lost alarm.
        if not hdd_list:
            for fallback_id in ("ec:system", "ec:board", "ec:ambient"):
                fs = sensors.get(fallback_id)
                if fs and fs.temp_c is not None:
                    hdd_temp = fs.temp_c
                    hdd_detail = "未装机械硬盘，回退系统温度"
                    break
        sensors["group:hdd_max"] = SensorReading(
            id="group:hdd_max",
            label="全部活动 HDD 最高温（休眠盘免唤醒）",
            group="hdd",
            temp_c=hdd_temp,
            standby=hdd_all_standby,
            detail=hdd_detail,
        )

        pcie_vals = [
            s.temp_c for s in sensors.values()
            if s.group == "pcie" and s.temp_c is not None
        ]
        if not pcie_vals:
            # Fallback to AMD iGPU or EC System temp if no discrete PCIe thermal sensor exists
            for fallback_id in ("ec:system", "ec:board"):
                s = sensors.get(fallback_id)
                if s and s.temp_c is not None:
                    pcie_vals.append(s.temp_c)
                    break
        sensors["group:pcie_max"] = SensorReading(
            id="group:pcie_max",
            label="PCIe 设备 / 独显最高温（无独显时回退系统温度）",
            group="pcie",
            temp_c=max(pcie_vals) if pcie_vals else None,
            detail="虚拟聚合源",
        )

        return sensors
