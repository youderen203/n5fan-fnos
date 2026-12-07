#!/usr/bin/env python3
"""Comprehensive automated unit & integration tests for n5fan."""
from __future__ import annotations

import gzip
import http.client
import io
import json
import os
import socket
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "n5fan", "app"))
sys.path.insert(0, APP_ROOT)

from server.api import KmodJobManager, _is_trusted_gateway_uid, make_handler
from server.config_store import ConfigStore, clamp_curve_to_floor, eval_curve, load_presets_data
from server.engine import FanControlEngine
from server.hal.backend_devport import DevportBackend, EXPECTED_CHIP_ID, PMC2_FAN_CMD, STATUS_OBF
from server.hal.backend_hwmon import DRIVER_HWMON_NAME, HwmonBackend
from server.hal.base import FAN_IDS, FAN_SPECS, FanBackend, FanReading
from server.hal.dmi import BoardInfo, classify_board
from server.hal import HalManager
from server.n5fand import ThreadingUnixHTTPServer
from server.sensors import SensorHub, SensorReading, parse_smartctl_temp


class FakeFanBackend(FanBackend):
    name = "fake"
    display_name = "Mock Backend"

    def __init__(self, writable: bool = True):
        self._writable = writable
        self.rpm = {"cpu": 1800, "ssd": 1500, "hdd": 1100, "pcie": 0}
        self.pwm = {"cpu": 128, "ssd": 100, "hdd": 90, "pcie": 80}
        self.enable = {"cpu": 2, "ssd": 2, "hdd": 2, "pcie": 2}
        self.ec_temps = {"ec:cpu": 44.0, "ec:system": 39.0, "ec:board": 38.0, "ec:ambient": 29.0}
        self.auto_all_calls = 0
        self.stalled: set[str] = set()

    @property
    def available(self) -> bool:
        return True

    @property
    def writable(self) -> bool:
        return self._writable

    def read_fans(self):
        return {
            s.id: FanReading(
                id=s.id, channel=s.channel, name=s.name, short_name=s.short_name,
                hw_desc=s.hw_desc, has_tach=s.has_tach,
                rpm=self.rpm[s.id],
                pwm=self.pwm[s.id] if self._writable else None,
                pwm_pct=round(self.pwm[s.id] * 100.0 / 255.0, 1) if self._writable else None,
                pwm_enable=self.enable[s.id],
                writable=self._writable,
            )
            for s in FAN_SPECS
        }

    def read_ec_temps(self):
        return dict(self.ec_temps)

    def set_pwm(self, fan_id: str, pwm_0_255: int) -> None:
        if not self._writable:
            raise PermissionError("read-only")
        self.enable[fan_id] = 1
        self.pwm[fan_id] = max(0, min(255, int(pwm_0_255)))
        if fan_id in self.stalled:
            self.rpm[fan_id] = 0
        elif fan_id != "pcie":
            self.rpm[fan_id] = 0 if self.pwm[fan_id] < 50 else int(600 + self.pwm[fan_id] * 8)

    def set_auto(self, fan_id: str) -> None:
        self.enable[fan_id] = 2

    def set_full(self, fan_id: str) -> None:
        self.enable[fan_id] = 0
        self.pwm[fan_id] = 255

    def set_auto_all(self):
        self.auto_all_calls += 1
        for fid in FAN_IDS:
            self.enable[fid] = 2
        return []


class FakeSensorHub(SensorHub):
    def __init__(self, readings: dict[str, SensorReading]):
        self.custom_readings = readings

    def read_all(self, ec_temps=None):
        return dict(self.custom_readings)


class FakeHalManager(HalManager):
    def __init__(self, backend: FakeFanBackend, board: BoardInfo | None = None):
        self._board = board or BoardInfo(
            product_name="N5 PRO", board_name="F8NAA", bios_version="1.05",
            ec_firmware_release="0.14", profile_id="n5_pro_f8naa",
            profile_label="Minisforum N5 Pro / F8NAA (实验性)",
            supported=True, validated=False, experimental=True, lockdown="none", secure_boot=False,
        )
        self._backend = backend
        self._lock = threading.RLock()

    def refresh_backend(self):
        return self._backend

    def configure(self, experimental_write: bool, allow_devport_fallback: bool) -> None:
        self._backend._writable = bool(experimental_write)


class TestN5Fan(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(APP_ROOT, "data")
        self.www_dir = os.path.join(APP_ROOT, "www")
        self.scripts_dir = os.path.join(APP_ROOT, "scripts")
        self.presets = load_presets_data(self.data_dir)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_dmi_classification(self):
        self.assertEqual(classify_board("N5", "F8NAA")[2:5], (True, True, False))
        self.assertEqual(classify_board("N5 PRO", "F8NAA")[2:5], (True, False, True))
        self.assertEqual(classify_board("N5A", "F8NAB")[2:5], (True, False, True))
        self.assertEqual(classify_board("N5 AIR", "F8NAB")[2:5], (True, False, True))
        self.assertEqual(classify_board("Generic PC", "Z790-PRO")[2:5], (False, False, False))

    def test_hwmon_backend_mock_sysfs(self):
        hroot = os.path.join(self.tmpdir.name, "hwmon")
        h0 = os.path.join(hroot, "hwmon0")
        os.makedirs(h0)
        with open(os.path.join(h0, "name"), "w") as fh:
            fh.write(DRIVER_HWMON_NAME + "\n")
        for i, rpm in enumerate([1950, 2100, 1200, 0], start=1):
            with open(os.path.join(h0, f"fan{i}_input"), "w") as fh:
                fh.write(f"{rpm}\n")
            with open(os.path.join(h0, f"temp{i}_input"), "w") as fh:
                fh.write(f"{(40 + i) * 1000}\n")

        # 1) Read-only mode (no pwm* files)
        be_ro = HwmonBackend(hwmon_root=hroot)
        self.assertTrue(be_ro.available)
        self.assertFalse(be_ro.writable)
        fans = be_ro.read_fans()
        self.assertEqual(fans["cpu"].rpm, 1950)
        self.assertEqual(fans["hdd"].rpm, 1200)
        self.assertEqual(fans["pcie"].rpm, 0)
        self.assertFalse(fans["pcie"].has_tach)
        self.assertEqual(be_ro.read_ec_temps()["ec:cpu"], 41.0)
        with self.assertRaises(PermissionError):
            be_ro.set_pwm("cpu", 128)

        # 2) Writable mode (pwm1..4 + pwm1_enable..4_enable)
        for i in range(1, 5):
            with open(os.path.join(h0, f"pwm{i}"), "w") as fh:
                fh.write("255\n")
            with open(os.path.join(h0, f"pwm{i}_enable"), "w") as fh:
                fh.write("2\n")

        be_rw = HwmonBackend(hwmon_root=hroot)
        self.assertTrue(be_rw.writable)
        be_rw.set_pwm("hdd", 140)
        with open(os.path.join(h0, "pwm3_enable")) as fh:
            self.assertEqual(fh.read().strip(), "1")
        with open(os.path.join(h0, "pwm3")) as fh:
            self.assertEqual(fh.read().strip(), "140")
        errs = be_rw.set_auto_all()
        self.assertEqual(errs, [])
        for i in range(1, 5):
            with open(os.path.join(h0, f"pwm{i}_enable")) as fh:
                self.assertEqual(fh.read().strip(), "2")

    def test_devport_protocol_encoding(self):
        """Verify IT5571 chip ID probe, PMC2 0xD5 RPM/PWM/auto sequences, and N5 Pro write guard."""
        board_pro = BoardInfo(
            product_name="N5 PRO", board_name="F8NAA",
            profile_id="n5_pro_f8naa", supported=True, validated=False, experimental=True,
        )
        writes = []
        sio_reg = {"reg": 0, "ldn": 0}
        pmc2_state = {"stage": 0, "subcmd": 0, "resp": None}
        ec_state = {"stage": 0, "resp": None}

        # Simulated EC RPM values: CPU=1900 (0x076C), SSD=2200 (0x0898), HDD=1250 (0x04E2)
        rpm_map = {
            0x19: 0x07, 0x18: 0x6C,
            0x17: 0x08, 0x16: 0x98,
            0x15: 0x04, 0x14: 0xE2,
        }
        temp_map = {0x09: 46, 0x04: 41, 0x05: 39, 0x06: 30}

        def fake_inb(self_be, port):
            if port == 0x2F:
                r = sio_reg["reg"]
                if r == 0x20:
                    return 0x55
                if r == 0x21:
                    return 0x71
                if r == 0x30:
                    return 0x01
                if sio_reg["ldn"] == 0x11:
                    return {0x60: 0x00, 0x61: 0x62, 0x62: 0x00, 0x63: 0x66}.get(r, 0)
                if sio_reg["ldn"] == 0x12:
                    return {0x60: 0x00, 0x61: 0x68, 0x62: 0x00, 0x63: 0x6C}.get(r, 0)
                return 0
            if port == 0x6C:
                return STATUS_OBF if pmc2_state["resp"] is not None else 0x00
            if port == 0x68:
                val = pmc2_state["resp"] if pmc2_state["resp"] is not None else 0
                pmc2_state["resp"] = None
                return val
            if port == 0x66:
                return STATUS_OBF if ec_state["resp"] is not None else 0x00
            if port == 0x62:
                val = ec_state["resp"] if ec_state["resp"] is not None else 0
                ec_state["resp"] = None
                return val
            return 0

        def fake_outb(self_be, port, val):
            writes.append((port, val))
            if port == 0x2E:
                sio_reg["reg"] = val
            elif port == 0x2F:
                if sio_reg["reg"] == 0x07:
                    sio_reg["ldn"] = val
            elif port == 0x6C and val == PMC2_FAN_CMD:
                pmc2_state["stage"] = 1
            elif port == 0x68:
                if pmc2_state["stage"] == 1:
                    pmc2_state["subcmd"] = val
                    pmc2_state["stage"] = 2
                    if val in rpm_map:
                        pmc2_state["resp"] = rpm_map[val]
                else:
                    pmc2_state["stage"] = 0
            elif port == 0x66 and val == 0x80:
                ec_state["stage"] = 1
            elif port == 0x62 and ec_state["stage"] == 1:
                ec_state["resp"] = temp_map.get(val, 0xFF)
                ec_state["stage"] = 0

        fake_port_file = os.path.join(self.tmpdir.name, "fake_port")
        open(fake_port_file, "wb").close()
        empty_ioports = os.path.join(self.tmpdir.name, "ioports")
        open(empty_ioports, "w").close()

        with mock.patch.object(DevportBackend, "_inb", fake_inb), mock.patch.object(DevportBackend, "_outb", fake_outb):
            dp = DevportBackend(
                board=board_pro,
                experimental_write=False,
                devport_path=fake_port_file,
                lock_path=os.path.join(self.tmpdir.name, "io.lock"),
                ioports_path=empty_ioports,
            )
            self.assertTrue(dp.available)
            self.assertEqual(dp.details()["chip_id"], f"0x{EXPECTED_CHIP_ID:04x}")
            # N5 Pro MUST start read-only when experimental_write=False
            self.assertFalse(dp.writable)
            with self.assertRaises(PermissionError):
                dp.set_pwm("hdd", 120)

            fans = dp.read_fans()
            self.assertEqual(fans["cpu"].rpm, 1900)
            self.assertEqual(fans["ssd"].rpm, 2200)
            self.assertEqual(fans["hdd"].rpm, 1250)
            self.assertEqual(fans["pcie"].rpm, 0)

            temps = dp.read_ec_temps()
            self.assertEqual(temps["ec:cpu"], 46.0)
            self.assertEqual(temps["ec:ambient"], 30.0)

            # Enable experimental_write -> verify HDD PWM write sends 0xD5, 0x2C, val + 0xD5, 0x2A
            dp.set_experimental_write(True)
            self.assertTrue(dp.writable)
            writes.clear()
            dp.set_pwm("hdd", 128)
            self.assertIn((0x68, 0x2C), writes)
            self.assertIn((0x68, 128), writes)
            self.assertIn((0x68, 0x2A), writes)

            # Verify CPU PWM write ALSO lowers T1..T4 via 0x22/24/26/28 before P1..P4 (0x23/25/27/29) + 0x20
            writes.clear()
            dp.set_pwm("cpu", 180)
            for tcmd, tval in ((0x22, 5), (0x24, 10), (0x26, 15), (0x28, 20)):
                self.assertIn((0x68, tcmd), writes)
                self.assertIn((0x68, tval), writes)
            for pcmd in (0x23, 0x25, 0x27, 0x29):
                self.assertIn((0x68, pcmd), writes)
            self.assertIn((0x68, 180), writes)
            self.assertIn((0x68, 0x20), writes)

            # Force auto all -> verify 0x21, 0x2E, 0x2B, 0x31 all sent
            writes.clear()
            errs = dp.force_auto_all()
            self.assertEqual(errs, [])
            for auto_cmd in (0x21, 0x2E, 0x2B, 0x31):
                self.assertIn((0x68, auto_cmd), writes)
            dp.close()

    def test_smartctl_parsing(self):
        sata_out = (
            "Device Model:     WDC WD160EDGZ-11B2DA0\n"
            "194 Temperature_Celsius     0x0002   187   187   000    Old_age   Always       -       37 (Min/Max 22/46)\n"
        )
        self.assertEqual(parse_smartctl_temp(sata_out), 37.0)
        sas_out = "Current Drive Temperature:     41 C\n"
        self.assertEqual(parse_smartctl_temp(sas_out), 41.0)

        # Also verify SensorHub 0-HDD fallback and strict confirmed_awake guard on drivetemp
        sh_empty = SensorHub(
            hwmon_root=os.path.join(self.tmpdir.name, "no_hwmon"),
            block_root=os.path.join(self.tmpdir.name, "no_block"),
        )
        s_all = sh_empty.read_all(ec_temps={"ec:cpu": 45.0, "ec:system": 39.0, "ec:board": 37.0, "ec:ambient": 28.0})
        self.assertEqual(s_all["group:hdd_max"].temp_c, 39.0)
        self.assertIn("回退", s_all["group:hdd_max"].detail)

        # Verify ConfigStore.reload() picks up out-of-band config changes (e.g. cmd/config_callback + SIGHUP)
        store = ConfigStore(self.tmpdir.name, self.data_dir)
        cfg = store.get()
        self.assertFalse(cfg["experimental_write"])
        with open(store.config_path, "w", encoding="utf-8") as fh:
            cfg["experimental_write"] = True
            json.dump(cfg, fh)
        reloaded = store.reload()
        self.assertTrue(reloaded["experimental_write"])

    def test_curve_safety_floor_clamping(self):
        store = ConfigStore(self.tmpdir.name, self.data_dir)
        cfg = store.get()
        # Attempt to set dangerous 0% CPU curve & 105°C emergency threshold
        cfg["zones"]["cpu"]["curve"] = [[30, 0], [80, 10], [95, 20]]
        cfg["failsafe"]["cpu_emergency_c"] = 110.0
        cfg["failsafe"]["hdd_emergency_c"] = 70.0
        saved = store.save(cfg)

        self.assertEqual(saved["failsafe"]["cpu_emergency_c"], 95.0)
        self.assertEqual(saved["failsafe"]["hdd_emergency_c"], 55.0)
        # Every CPU curve point must be >= safety floor!
        cpu_floor = self.presets["safety_floors"]["cpu"]
        for t, p in saved["zones"]["cpu"]["curve"]:
            self.assertGreaterEqual(p, eval_curve(cpu_floor, t) - 0.1)

    def test_engine_control_hysteresis_slew_and_all_failsafes(self):
        be = FakeFanBackend(writable=True)
        hal = FakeHalManager(be)
        store = ConfigStore(self.tmpdir.name, self.data_dir)
        cfg = store.get()
        cfg["mode"] = "balanced"
        cfg["zones"]["cpu"]["hysteresis_c"] = 4.0
        cfg["zones"]["cpu"]["ramp_down_step_pct"] = 5.0
        cfg["zones"]["cpu"]["ramp_up_step_pct"] = 20.0
        store.save(cfg)

        sensors_dict = {
            "group:cpu_max": SensorReading("group:cpu_max", "CPU", "cpu", 65.0),
            "group:nvme_max": SensorReading("group:nvme_max", "NVMe", "nvme", 48.0),
            "ec:board": SensorReading("ec:board", "Board", "ec", 38.0),
            "hdd:sda": SensorReading("hdd:sda", "HDD sda", "hdd", 38.0),
            "group:hdd_max": SensorReading("group:hdd_max", "HDD Max", "hdd", 38.0),
            "group:pcie_max": SensorReading("group:pcie_max", "PCIe", "pcie", 45.0),
            "ec:ambient": SensorReading("ec:ambient", "Ambient", "ec", 28.0),
        }
        sh = FakeSensorHub(sensors_dict)
        eng = FanControlEngine(hal=hal, sensors=sh, store=store, state_dir=self.tmpdir.name, history_interval_s=0.0)

        # 1) Normal balanced curve at 65C -> CPU target 60%
        eng.step_once()
        st = eng.get_status()
        self.assertAlmostEqual(st["zones"]["cpu"]["applied_pwm_pct"], 60.0, delta=0.2)
        self.assertTrue(os.path.isfile(os.path.join(self.tmpdir.name, "heartbeat")))

        # 2) Hysteresis: CPU drops by 2C (< 4C hyst) -> target stays 60%
        sensors_dict["group:cpu_max"].temp_c = 63.0
        eng.step_once()
        self.assertAlmostEqual(eng.get_status()["zones"]["cpu"]["applied_pwm_pct"], 60.0, delta=0.2)

        # 3) CPU drops by 13C to 52C (>= 4C hyst) -> target 42%, slew limits drop to 55% (60 - 5)
        sensors_dict["group:cpu_max"].temp_c = 52.0
        eng.step_once()
        self.assertAlmostEqual(eng.get_status()["zones"]["cpu"]["applied_pwm_pct"], 55.0, delta=0.2)

        # 4) Failsafe: All HDDs in standby MUST NOT trigger sensor_lost 100%!
        sensors_dict["hdd:sda"] = SensorReading("hdd:sda", "HDD sda", "hdd", None, standby=True)
        sensors_dict["group:hdd_max"] = SensorReading("group:hdd_max", "HDD Max", "hdd", None, standby=True)
        eng.step_once()
        st = eng.get_status()
        self.assertTrue(st["zones"]["hdd"]["all_standby"])
        self.assertFalse(st["zones"]["hdd"]["failsafe_active"])
        self.assertLess(st["zones"]["hdd"]["target_pwm_pct"], 50.0)

        # 5) Failsafe: Missing SSD temp source -> SSD forced to 100% + critical alert
        sensors_dict["group:nvme_max"].temp_c = None
        sensors_dict["ec:board"].temp_c = None
        eng.step_once()
        st = eng.get_status()
        self.assertTrue(st["zones"]["ssd"]["failsafe_active"])
        self.assertEqual(st["zones"]["ssd"]["applied_pwm_pct"], 100.0)
        self.assertTrue(any(a["code"] == "sensor_lost_ssd" for a in st["alerts"]))
        sensors_dict["group:nvme_max"].temp_c = 45.0

        # 6) Failsafe: HDD >= 55C -> HDD forced 100%, CPU not forced 100%
        sensors_dict["hdd:sda"] = SensorReading("hdd:sda", "HDD sda", "hdd", 55.0, standby=False)
        sensors_dict["group:hdd_max"] = SensorReading("group:hdd_max", "HDD Max", "hdd", 55.0, standby=False)
        eng.step_once()
        st = eng.get_status()
        self.assertEqual(be.enable["hdd"], 0)
        self.assertTrue(any(a["code"] == "hdd_overheat" for a in st["alerts"]))
        # Cool HDD down below latch release (50C)
        sensors_dict["hdd:sda"].temp_c = 42.0
        sensors_dict["group:hdd_max"].temp_c = 42.0
        eng.step_once()

        # 7) Failsafe: CPU >= 95C -> ALL 4 zones forced to full speed!
        sensors_dict["group:cpu_max"].temp_c = 96.0
        eng.step_once()
        st = eng.get_status()
        self.assertTrue(any(a["code"] == "cpu_overheat" for a in st["alerts"]))
        for fid in FAN_IDS:
            self.assertEqual(be.enable[fid], 0)
            self.assertEqual(be.pwm[fid], 255)
        sensors_dict["group:cpu_max"].temp_c = 50.0
        eng.step_once()

        # 8) Failsafe: Fan stall (CPU RPM=0 for >= 10s while PWM > 30%) -> 100% alert; PCIe 0 RPM MUST NOT alert!
        be.stalled.add("cpu")
        be.rpm["cpu"] = 0
        be.rpm["pcie"] = 0
        eng.step_once()
        # Simulate 12s elapsed since stall_since
        eng._zones["cpu"].stall_since = time.time() - 12.0
        eng.step_once()
        st = eng.get_status()
        self.assertTrue(any(a["code"] == "fan_stall_cpu" for a in st["alerts"]))
        self.assertFalse(any(a["code"] == "fan_stall_pcie" for a in st["alerts"]))
        self.assertEqual(st["zones"]["cpu"]["applied_pwm_pct"], 100.0)
        be.stalled.discard("cpu")
        be.rpm["cpu"] = 1800

        # 9) Self-test downward sweep & calibration save + per-channel wait timing + 0-RPM failure guard
        self.assertEqual(FanControlEngine._self_test_wait_s("hdd", 0, None), 11.0)
        self.assertEqual(FanControlEngine._self_test_wait_s("hdd", 1, None), 7.0)
        self.assertEqual(FanControlEngine._self_test_wait_s("cpu", 0, None), 5.0)
        self.assertEqual(FanControlEngine._self_test_wait_s("cpu", 1, None), 4.0)

        ok, _msg = eng.start_self_test("ssd", step_duration_s=0.05)
        self.assertTrue(ok)
        deadline = time.time() + 5.0
        while time.time() < deadline and eng.get_status()["self_test"]["running"]:
            time.sleep(0.05)
        st = eng.get_status()
        self.assertEqual(st["self_test"]["status"], "done")
        cal = store.get()["zones"]["ssd"]["calibration"]
        self.assertIsNotNone(cal)
        self.assertGreater(cal["max_rpm"], 1000)
        self.assertIsNotNone(cal["min_start_pwm_pct"])

        # 9b) Stalled 0-RPM tach fan sweep MUST mark status="failed" and NOT overwrite calibration
        be.stalled.add("cpu")
        be.rpm["cpu"] = 0
        ok, _msg = eng.start_self_test("cpu", step_duration_s=0.05)
        self.assertTrue(ok)
        deadline = time.time() + 5.0
        while time.time() < deadline and eng.get_status()["self_test"]["running"]:
            time.sleep(0.05)
        st = eng.get_status()
        self.assertEqual(st["self_test"]["status"], "failed")
        self.assertIn("0 RPM", st["self_test"]["message"])
        self.assertIsNone(store.get()["zones"]["cpu"]["calibration"])
        be.stalled.discard("cpu")
        be.rpm["cpu"] = 1800

        # 10) Restore EC auto
        errs = eng.restore_ec_auto()
        self.assertEqual(errs, [])
        self.assertEqual(store.get()["mode"], "ec_auto")
        for fid in FAN_IDS:
            self.assertEqual(be.enable[fid], 2)

    def test_unix_socket_http_api_and_admin_guard(self):
        be = FakeFanBackend(writable=True)
        hal = FakeHalManager(be)
        store = ConfigStore(self.tmpdir.name, self.data_dir)
        sensors_dict = {
            "group:cpu_max": SensorReading("group:cpu_max", "CPU", "cpu", 48.0),
            "group:nvme_max": SensorReading("group:nvme_max", "NVMe", "nvme", 40.0),
            "group:hdd_max": SensorReading("group:hdd_max", "HDD", "hdd", 36.0),
            "group:pcie_max": SensorReading("group:pcie_max", "PCIe", "pcie", 39.0),
            "ec:ambient": SensorReading("ec:ambient", "Ambient", "ec", 27.0),
        }
        eng = FanControlEngine(hal=hal, sensors=FakeSensorHub(sensors_dict), store=store, state_dir=self.tmpdir.name)
        eng.step_once()
        kmod_mgr = KmodJobManager(self.scripts_dir, self.tmpdir.name, eng)

        handler_cls = make_handler(
            eng,
            kmod_mgr,
            self.www_dir,
            self.tmpdir.name,
            allow_peer_root=False,
            allow_header_without_peercred=True,
        )
        # Verify UnixStreamServer address_string() override never raises IndexError
        self.assertEqual(handler_cls.address_string(object()), "-")

        def call(method, path, body=None, admin=None, cls=handler_cls):
            s_srv, s_cli = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)

            class DummyServer:
                pass

            def run_srv():
                try:
                    cls(s_srv, (), DummyServer())
                finally:
                    s_srv.close()

            th = threading.Thread(target=run_srv, daemon=True)
            th.start()
            try:
                raw_b = json.dumps(body).encode("utf-8") if body is not None else b""
                lines = [
                    f"{method} {path} HTTP/1.1",
                    "Host: localhost",
                    "Connection: close",
                    f"Content-Length: {len(raw_b)}",
                ]
                if body is not None:
                    lines.append("Content-Type: application/json")
                if admin is not None:
                    lines.append(f"X-Trim-Isadmin: {'true' if admin else 'false'}")
                req_bytes = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + raw_b
                s_cli.sendall(req_bytes)

                chunks = []
                while True:
                    chunk = s_cli.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                raw_resp = b"".join(chunks)
                head, _, resp_body = raw_resp.partition(b"\r\n\r\n")
                status_line = head.split(b"\r\n", 1)[0].decode("latin1")
                code = int(status_line.split()[1])
                return code, resp_body, head.decode("latin1")
            finally:
                s_cli.close()
                th.join(timeout=3.0)

        # 1) HTML served under /app/n5fan prefix with strict CSP & nosniff headers
        code, body, head = call("GET", "/app/n5fan/")
        self.assertEqual(code, 200)
        self.assertIn(b"N5 Pro", body)
        self.assertIn("X-Content-Type-Options: nosniff", head)
        self.assertIn("Content-Security-Policy:", head)
        self.assertIn("frame-ancestors 'self'", head)

        # 2) GET /api/status works for read-only viewer
        code, body, _ = call("GET", "/app/n5fan/api/status", admin=False)
        self.assertEqual(code, 200)
        st = json.loads(body)
        self.assertTrue(st["ok"])
        self.assertFalse(st["is_admin"])

        # 3) Non-admin MUST receive 403 on write & sensitive endpoints!
        code, _, _ = call("POST", "/app/n5fan/api/mode", {"mode": "balanced"}, admin=False)
        self.assertEqual(code, 403)
        code, _, _ = call("PUT", "/app/n5fan/api/config", {"mode": "quiet"}, admin=False)
        self.assertEqual(code, 403)
        code, _, _ = call("POST", "/app/n5fan/api/restore", {}, admin=False)
        self.assertEqual(code, 403)
        code, _, _ = call("GET", "/app/n5fan/api/kmod/log", admin=False)
        self.assertEqual(code, 403)

        # 4) Admin can switch modes, download diag tarball, and restore
        code, body, _ = call("POST", "/app/n5fan/api/mode", {"mode": "balanced"}, admin=True)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["mode"], "balanced")
        # config.json must be strictly 0600
        self.assertEqual(os.stat(store.config_path).st_mode & 0o777, 0o600)

        code, tar_bytes, _ = call("GET", "/app/n5fan/api/diag", admin=True)
        self.assertEqual(code, 200)
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
            names = tf.getnames()
        self.assertIn("n5fan-diag/status.json", names)
        self.assertIn("n5fan-diag/config.json", names)

        code, body, _ = call("POST", "/app/n5fan/api/restore", {}, admin=True)
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["ok"])

        # 5) SO_PEERCRED anti-spoofing: regular SSH user (UID 1000) & nobody (65534)
        #    MUST be rejected (403) even when spoofing X-Trim-Isadmin: true!
        self.assertTrue(_is_trusted_gateway_uid(0))
        self.assertFalse(_is_trusted_gateway_uid(1000))
        self.assertFalse(_is_trusted_gateway_uid(65534))

        for spoof_uid in (1000, 65534):
            h_spoof = make_handler(
                eng, kmod_mgr, self.www_dir, self.tmpdir.name,
                peer_uid_fn=lambda _c, u=spoof_uid: u,
            )
            c1, _, _ = call("POST", "/app/n5fan/api/mode", {"mode": "balanced"}, admin=True, cls=h_spoof)
            c2, _, _ = call("PUT", "/app/n5fan/api/config", {"mode": "quiet"}, admin=True, cls=h_spoof)
            c3, _, _ = call("GET", "/app/n5fan/api/diag", admin=True, cls=h_spoof)
            self.assertEqual((c1, c2, c3), (403, 403, 403))

        # Trusted system gateway UID (e.g. www-data UID 33): respects X-Trim-Isadmin
        h_gw = make_handler(
            eng, kmod_mgr, self.www_dir, self.tmpdir.name,
            peer_uid_fn=lambda _c: 33,
            gateway_uid_check=lambda u: u in (0, 33),
        )
        c_gw_no, _, _ = call("POST", "/app/n5fan/api/mode", {"mode": "balanced"}, admin=False, cls=h_gw)
        c_gw_ok, _, _ = call("POST", "/app/n5fan/api/mode", {"mode": "balanced"}, admin=True, cls=h_gw)
        c_gw_bare, _, _ = call("POST", "/app/n5fan/api/mode", {"mode": "balanced"}, admin=None, cls=h_gw)
        self.assertEqual((c_gw_no, c_gw_ok, c_gw_bare), (403, 200, 403))

        # Root gateway / direct sudo n5fanctl: UID 0 honors explicit false, allows bare CLI
        h_root = make_handler(
            eng, kmod_mgr, self.www_dir, self.tmpdir.name,
            peer_uid_fn=lambda _c: 0,
        )
        c_r_no, _, _ = call("POST", "/app/n5fan/api/mode", {"mode": "balanced"}, admin=False, cls=h_root)
        c_r_cli, _, _ = call("POST", "/app/n5fan/api/restore", {}, admin=None, cls=h_root)
        self.assertEqual((c_r_no, c_r_cli), (403, 200))

    def test_uninstall_cleanliness(self):
        """Verify uninstall_init + uninstall_callback leave zero orphan processes, sockets, locks, or files."""
        import subprocess
        cmd_dir = os.path.abspath(os.path.join(APP_ROOT, "..", "cmd"))

        for keep_cfg in ("false", "true"):
            with tempfile.TemporaryDirectory() as td:
                appdest = os.path.join(td, "target")
                pkgvar = os.path.join(td, "var")
                os.makedirs(os.path.join(appdest, "scripts"), exist_ok=True)
                os.makedirs(os.path.join(pkgvar, "kmod", "6.6.38-trim"), exist_ok=True)

                # Create realistic runtime artifacts
                sock_file = os.path.join(appdest, "app.sock")
                open(sock_file, "w").close()
                for fname in ("config.json", "history.json", "n5fand.log", "watchdog.log", "kmod-build.log", "heartbeat"):
                    open(os.path.join(pkgvar, fname), "w").close()
                open(os.path.join(pkgvar, "kmod", "6.6.38-trim", "minisforum_n5_it5571.ko"), "w").close()
                tmp_build = tempfile.mkdtemp(prefix="n5fan-kmod-build.", dir="/tmp")
                lock_f = "/tmp/n5fan-io.lock"
                open(lock_f, "w").close()

                # Spawn live dummy daemon & watchdog processes and auto-reap on exit (like PID 1 on Linux)
                p_daemon = subprocess.Popen(["sleep", "60"])
                p_wd = subprocess.Popen(["sleep", "60"])
                reapers = [
                    threading.Thread(target=p_daemon.wait, daemon=True),
                    threading.Thread(target=p_wd.wait, daemon=True),
                ]
                for rt in reapers:
                    rt.start()
                with open(os.path.join(pkgvar, "n5fand.pid"), "w") as fh:
                    fh.write(f"{p_daemon.pid}\n")
                with open(os.path.join(pkgvar, "watchdog.pid"), "w") as fh:
                    fh.write(f"{p_wd.pid}\n")

                # Mock restore & kmod scripts inside fake appdest to record invocation
                marker = os.path.join(td, "called.log")
                with open(os.path.join(appdest, "scripts", "n5fan-restore"), "w") as fh:
                    fh.write(f"#!/bin/bash\necho restore >> '{marker}'\n")
                with open(os.path.join(appdest, "scripts", "n5fan-kmod"), "w") as fh:
                    fh.write(f"#!/bin/bash\necho kmod:$1 >> '{marker}'\n")
                os.chmod(os.path.join(appdest, "scripts", "n5fan-restore"), 0o755)
                os.chmod(os.path.join(appdest, "scripts", "n5fan-kmod"), 0o755)

                env = {**os.environ, "TRIM_APPDEST": appdest, "TRIM_PKGVAR": pkgvar, "TRIM_PKGETC": os.path.join(td, "etc"), "keep_config": keep_cfg}
                os.makedirs(env["TRIM_PKGETC"], exist_ok=True)
                open(os.path.join(env["TRIM_PKGETC"], "config.json"), "w").close()
                try:
                    r1 = subprocess.run(["bash", os.path.join(cmd_dir, "uninstall_init")], env=env, capture_output=True, text=True)
                    self.assertEqual(r1.returncode, 0, r1.stderr)
                    r2 = subprocess.run(["bash", os.path.join(cmd_dir, "uninstall_callback")], env=env, capture_output=True, text=True)
                    self.assertEqual(r2.returncode, 0, r2.stderr)
                finally:
                    for p in (p_daemon, p_wd):
                        try:
                            p.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            p.kill()
                            p.wait()

                # Processes must be dead
                self.assertIsNotNone(p_daemon.poll())
                self.assertIsNotNone(p_wd.poll())
                # Both restore and kmod unload must have been called
                with open(marker) as fh:
                    called = fh.read().splitlines()
                self.assertIn("restore", called)
                self.assertIn("kmod:unload", called)
                # Socket, lock, and temp build dir must be gone
                self.assertFalse(os.path.exists(sock_file))
                self.assertFalse(os.path.exists(lock_f))
                self.assertFalse(os.path.exists(tmp_build))

                if keep_cfg == "false":
                    self.assertFalse(os.path.exists(pkgvar))
                    self.assertFalse(os.path.exists(os.path.join(env["TRIM_PKGETC"], "config.json")))
                else:
                    self.assertEqual(os.listdir(pkgvar), ["config.json"])
                    self.assertTrue(os.path.exists(os.path.join(env["TRIM_PKGETC"], "config.json")))

    def test_upgrade_and_stale_put_preserve_all_curves_and_calibrations(self):
        """Verify stale PUT /api/config, partial updates, and upgrade_init/upgrade_callback NEVER lose curves or calibrations."""
        import subprocess
        cmd_dir = os.path.abspath(os.path.join(APP_ROOT, "..", "cmd"))

        with tempfile.TemporaryDirectory() as td:
            pkgvar = os.path.join(td, "var")
            pkgetc = os.path.join(td, "etc")
            store = ConfigStore(state_dir=pkgvar, data_dir=self.data_dir, etc_dir=pkgetc)

            # 1) Save custom curves for ALL 4 zones + calibrations for CPU/SSD/HDD
            cal_cpu = {"ts": 1795352000, "points": [{"pwm_pct": 40, "rpm": 2200}, {"pwm_pct": 100, "rpm": 4850}], "max_rpm": 4850, "min_start_pwm_pct": 25.0}
            cal_ssd = {"ts": 1795352100, "points": [{"pwm_pct": 20, "rpm": 1722}, {"pwm_pct": 100, "rpm": 4845}], "max_rpm": 4845, "min_start_pwm_pct": 25.0}
            cal_hdd = {"ts": 1795352200, "points": [{"pwm_pct": 20, "rpm": 925}, {"pwm_pct": 100, "rpm": 3580}], "max_rpm": 3580, "min_start_pwm_pct": 25.0}
            custom_cpu = [[35, 33], [55, 48], [75, 78], [90, 100]]
            custom_ssd = [[35, 31], [50, 46], [68, 82], [78, 100]]
            custom_hdd = [[30, 28], [40, 44], [48, 76], [53, 100]]
            store.patch({
                "mode": "custom",
                "experimental_write": True,
                "zones": {
                    "cpu": {"curve": custom_cpu, "calibration": cal_cpu},
                    "ssd": {"curve": custom_ssd, "calibration": cal_ssd},
                    "hdd": {"curve": custom_hdd, "calibration": cal_hdd},
                },
            })
            # Dual-location mirror must exist
            self.assertTrue(os.path.isfile(os.path.join(pkgvar, "config.json")))
            self.assertTrue(os.path.isfile(os.path.join(pkgetc, "config.json")))

            # 2) Simulate stale browser tab sending calibration=None + only modifying CPU curve
            saved = store.patch({
                "zones": {
                    "cpu": {"curve": [[35, 34], [55, 50], [75, 80], [90, 100]], "calibration": None},
                    "ssd": {"calibration": None},
                    "hdd": {"calibration": None},
                }
            }, preserve_calibration=True)
            self.assertEqual(saved["zones"]["cpu"]["calibration"]["max_rpm"], 4850)
            self.assertEqual(saved["zones"]["ssd"]["calibration"]["max_rpm"], 4845)
            self.assertEqual(saved["zones"]["hdd"]["calibration"]["max_rpm"], 3580)
            self.assertEqual(saved["zones"]["ssd"]["curve"][0], [35.0, 31.0])
            self.assertEqual(saved["zones"]["hdd"]["curve"][0], [30.0, 28.0])

            # 3) Simulate full fnOS upgrade where TRIM_PKGVAR/config.json gets wiped between upgrade_init and upgrade_callback
            env = {**os.environ, "TRIM_APPDEST": APP_ROOT, "TRIM_PKGVAR": pkgvar, "TRIM_PKGETC": pkgetc}
            r1 = subprocess.run(["bash", os.path.join(cmd_dir, "upgrade_init")], env=env, capture_output=True, text=True)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertTrue(os.path.isfile(os.path.join(pkgetc, "config.json.upgrade-bak")))

            # Corrupt/remove var/config.json to simulate worst-case upgrade wipe
            os.remove(os.path.join(pkgvar, "config.json"))
            r2 = subprocess.run(["bash", os.path.join(cmd_dir, "upgrade_callback")], env=env, capture_output=True, text=True)
            self.assertEqual(r2.returncode, 0, r2.stderr)

            # All curves, calibrations, mode, and experimental_write MUST survive 100%!
            restored = ConfigStore(state_dir=pkgvar, data_dir=self.data_dir, etc_dir=pkgetc).get()
            self.assertEqual(restored["mode"], "custom")
            self.assertTrue(restored["experimental_write"])
            self.assertEqual(restored["zones"]["cpu"]["curve"][0], [35.0, 34.0])
            self.assertEqual(restored["zones"]["ssd"]["curve"][0], [35.0, 31.0])
            self.assertEqual(restored["zones"]["hdd"]["curve"][0], [30.0, 28.0])
            self.assertEqual(restored["zones"]["cpu"]["calibration"]["max_rpm"], 4850)
            self.assertEqual(restored["zones"]["ssd"]["calibration"]["max_rpm"], 4845)
            self.assertEqual(restored["zones"]["hdd"]["calibration"]["max_rpm"], 3580)

            # 4) Also verify install_callback with existing config does NOT overwrite mode/curves/calibrations
            env_inst = {**env, "default_mode": "ec_auto", "experimental_write": "false", "auto_build_kmod": "false"}
            r3 = subprocess.run(["bash", os.path.join(cmd_dir, "install_callback")], env=env_inst, capture_output=True, text=True)
            self.assertEqual(r3.returncode, 0, r3.stderr)
            after_inst = ConfigStore(state_dir=pkgvar, data_dir=self.data_dir, etc_dir=pkgetc).get()
            self.assertEqual(after_inst["mode"], "custom")
            self.assertTrue(after_inst["experimental_write"])
            self.assertEqual(after_inst["zones"]["hdd"]["calibration"]["max_rpm"], 3580)


if __name__ == "__main__":
    unittest.main(verbosity=2)
