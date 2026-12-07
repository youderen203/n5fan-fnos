from __future__ import annotations

import io
import json
import os
import pwd
import socket
import struct
import subprocess
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler
from typing import Any, Callable, Dict, Optional
from urllib.parse import parse_qs, urlsplit

from .config_store import VALID_MODES
from .engine import FanControlEngine

API_PREFIX = "/app/n5fan"
ALLOWED_KMOD_ACTIONS = ("build", "load", "unload", "rebuild", "install-headers")
TRUSTED_GATEWAY_USERS = frozenset({"root", "www-data", "nginx", "caddy", "http", "apache", "haproxy"})
TRUSTED_GATEWAY_PREFIXES = ("trim", "fnos")
HTML_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'self'"
)


class KmodJobManager:
    """Runs n5fan-kmod actions asynchronously with live log streaming for the Web UI."""

    def __init__(self, scripts_dir: str, state_dir: str, engine: FanControlEngine):
        self.scripts_dir = scripts_dir
        self.state_dir = state_dir
        self.engine = engine
        self._lock = threading.Lock()
        self._running = False
        self._action = ""
        self._status = "idle"  # idle | running | done | failed
        self._rc: Optional[int] = None
        self._started_ts: Optional[int] = None
        self._ended_ts: Optional[int] = None
        self._log_path = os.path.join(state_dir, "kmod-job.log")

    def kmod_status(self) -> dict:
        script = os.path.join(self.scripts_dir, "n5fan-kmod")
        if not os.path.isfile(script):
            return {"error": "n5fan-kmod 脚本缺失"}
        try:
            proc = subprocess.run(
                ["bash", script, "status", "--json"],
                capture_output=True,
                text=True,
                timeout=15,
                env={**os.environ, "TRIM_PKGVAR": self.state_dir},
            )
            if proc.stdout.strip():
                return json.loads(proc.stdout)
            return {"error": proc.stderr.strip() or f"exit {proc.returncode}"}
        except Exception as exc:
            return {"error": str(exc)}

    def job_state(self) -> dict:
        with self._lock:
            log_text = ""
            if os.path.isfile(self._log_path):
                try:
                    with open(self._log_path, "r", encoding="utf-8", errors="replace") as fh:
                        lines = fh.readlines()
                    log_text = "".join(lines[-250:])
                except OSError:
                    pass
            return {
                "running": self._running,
                "action": self._action,
                "status": self._status,
                "rc": self._rc,
                "started_ts": self._started_ts,
                "ended_ts": self._ended_ts,
                "log": log_text,
            }

    def start_action(self, action: str, experimental_write: bool = False) -> tuple[bool, str]:
        if action not in ALLOWED_KMOD_ACTIONS:
            return False, f"不支持的驱动操作: {action}"
        script = os.path.join(self.scripts_dir, "n5fan-kmod")
        if not os.path.isfile(script):
            return False, f"脚本缺失: {script}"

        with self._lock:
            if self._running:
                return False, f"已有驱动任务正在运行: {self._action}"
            self._running = True
            self._action = action
            self._status = "running"
            self._rc = None
            self._started_ts = int(time.time())
            self._ended_ts = None

        t = threading.Thread(
            target=self._run_job,
            args=(script, action, experimental_write),
            name=f"n5fan-kmod-{action}",
            daemon=True,
        )
        t.start()
        return True, f"已启动驱动任务: {action}"

    def _run_job(self, script: str, action: str, experimental_write: bool) -> None:
        os.makedirs(self.state_dir, exist_ok=True)
        cmd = ["bash", script, action]
        if action in ("load", "rebuild") and experimental_write:
            cmd.append("--experimental-write")

        env = {
            **os.environ,
            "TRIM_PKGVAR": self.state_dir,
            "N5FAN_EXPERIMENTAL_WRITE": "true" if experimental_write else "false",
        }
        rc = 1
        try:
            # Release /dev/port & restore EC auto BEFORE insmod/rmmod so userspace I/O never races with kernel probe
            if action in ("load", "unload", "rebuild"):
                self.engine.stop_self_test()
                self.engine.hal.suspend_for_kmod()
            with open(self._log_path, "w", encoding="utf-8") as logf:
                logf.write(f"==> n5fan-kmod {action} ({time.strftime('%F %T')})\n")
                logf.flush()
                proc = subprocess.Popen(
                    cmd,
                    stdout=logf,
                    stderr=subprocess.STDOUT,
                    env=env,
                )
                rc = proc.wait(timeout=600)
                logf.write(f"\n==> 任务结束，退出码: {rc}\n")
        except Exception as exc:
            try:
                with open(self._log_path, "a", encoding="utf-8") as logf:
                    logf.write(f"\n[ERROR] {exc}\n")
            except OSError:
                pass
            rc = 1
        finally:
            # Refresh HAL backend so daemon picks up newly loaded/unloaded hwmon immediately
            try:
                self.engine.hal.refresh_backend()
                self.engine.step_once()
            except Exception:
                pass
            with self._lock:
                self._running = False
                self._rc = rc
                self._status = "done" if rc == 0 else "failed"
                self._ended_ts = int(time.time())


def _peer_uid(conn: socket.socket) -> Optional[int]:
    """Return kernel-verified peer UID on Linux Unix-domain sockets (SO_PEERCRED)."""
    if not hasattr(socket, "SO_PEERCRED"):
        return None
    try:
        creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", creds)
        return int(uid)
    except OSError:
        return None


def _is_trusted_gateway_uid(uid: Optional[int]) -> bool:
    """
    Only root (UID 0) or non-interactive system service accounts (0 < UID < 1000,
    e.g. www-data / nginx / trim gateway) may assert X-Trim-Isadmin over app.sock.
    Regular NAS SSH users (UID >= 1000) and nobody (65534) are strictly rejected
    so local unprivileged users cannot spoof the gateway admin header.
    """
    if uid is None:
        return False
    if uid == 0:
        return True
    if uid < 0 or uid >= 1000:
        return False
    try:
        pw = pwd.getpwuid(uid)
    except KeyError:
        return False
    uname = (pw.pw_name or "").lower()
    shell = (pw.pw_shell or "").strip().lower()
    if uname in TRUSTED_GATEWAY_USERS or uname.startswith(TRUSTED_GATEWAY_PREFIXES):
        return True
    if shell == "" or shell.endswith(("/nologin", "/false")):
        return True
    return False


def build_diag_tarball(engine: FanControlEngine, kmod_mgr: KmodJobManager, state_dir: str) -> bytes:
    """Create an in-memory .tar.gz diagnostic bundle for one-click download."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        def _add_text(name: str, text: str) -> None:
            data = text.encode("utf-8", errors="replace")
            info = tarfile.TarInfo(name=f"n5fan-diag/{name}")
            info.size = len(data)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(data))

        _add_text("status.json", json.dumps(engine.get_status(), ensure_ascii=False, indent=2))
        _add_text("config.json", json.dumps(engine.store.get(), ensure_ascii=False, indent=2))
        _add_text("kmod_status.json", json.dumps(kmod_mgr.kmod_status(), ensure_ascii=False, indent=2))
        _add_text("kmod_job.json", json.dumps(kmod_mgr.job_state(), ensure_ascii=False, indent=2))

        for fname in ("n5fand.log", "watchdog.log", "kmod-build.log", "kmod-job.log"):
            fpath = os.path.join(state_dir, fname)
            if os.path.isfile(fpath):
                try:
                    with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                        tail_lines = fh.readlines()[-500:]
                    _add_text(f"logs/{fname}", "".join(tail_lines))
                except OSError:
                    pass

        # Collect non-invasive kernel log slice
        try:
            proc = subprocess.run(
                ["dmesg"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0:
                filtered = [
                    ln for ln in proc.stdout.splitlines()
                    if any(k in ln.lower() for k in ("minisforum", "5571", "hwmon", "acpi", "ec:", "k10temp", "lockdown"))
                ][-200:]
                _add_text("dmesg-filtered.txt", "\n".join(filtered) + "\n")
        except Exception:
            pass

    return buf.getvalue()


def make_handler(
    engine: FanControlEngine,
    kmod_mgr: KmodJobManager,
    www_dir: str,
    state_dir: str,
    allow_peer_root: bool = True,
    peer_uid_fn: Callable[[socket.socket], Optional[int]] = _peer_uid,
    gateway_uid_check: Callable[[Optional[int]], bool] = _is_trusted_gateway_uid,
    allow_header_without_peercred: bool = False,
):
    class N5FanHandler(BaseHTTPRequestHandler):
        server_version = "n5fan"
        protocol_version = "HTTP/1.1"

        def _body(self) -> bytes:
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = 0
            if n <= 0:
                return b""
            if n > 2 * 1024 * 1024:
                raise ValueError("请求体过大")
            return self.rfile.read(n)

        def _send(self, code: int, ctype: str, body: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, obj: dict, code: int = 200) -> None:
            self._send(code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False))

        def _is_admin(self) -> bool:
            # Kernel-enforced peer UID check (Linux SO_PEERCRED) prevents local non-root
            # SSH users from connecting directly to app.sock and spoofing X-Trim-Isadmin.
            uid = peer_uid_fn(self.connection)
            hdr = self.headers.get("X-Trim-Isadmin")

            if uid is not None:
                if hdr is not None:
                    return gateway_uid_check(uid) and hdr.lower() == "true"
                return bool(allow_peer_root and uid == 0)

            # Non-Linux fallback (unit tests on macOS only; disabled by default in production)
            if allow_header_without_peercred and hdr is not None:
                return hdr.lower() == "true"
            return False

        def _require_admin(self) -> bool:
            if not self._is_admin():
                self._json({"ok": False, "error": "需要飞牛 NAS 管理员权限 (X-Trim-Isadmin)"}, 403)
                return False
            return True

        def _parse_json_body(self) -> Optional[dict]:
            try:
                raw = self._body().decode("utf-8")
                obj = json.loads(raw or "{}")
                if not isinstance(obj, dict):
                    raise ValueError("JSON 顶层必须是对象")
                return obj
            except Exception as exc:
                self._json({"ok": False, "error": f"请求格式错误: {exc}"}, 400)
                return None

        def _route(self) -> tuple[str, dict]:
            sp = urlsplit(self.path)
            p = sp.path
            if p.startswith(API_PREFIX):
                p = p[len(API_PREFIX):]
            return (p or "/"), parse_qs(sp.query)

        # ---- GET / HEAD ----
        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_GET(self) -> None:  # noqa: N802
            path, qs = self._route()

            if path in ("/", "/index.html"):
                try:
                    with open(os.path.join(www_dir, "index.html"), "rb") as fh:
                        self._send(
                            200,
                            "text/html; charset=utf-8",
                            fh.read(),
                            extra_headers={"Content-Security-Policy": HTML_CSP},
                        )
                except FileNotFoundError:
                    self._send(500, "text/plain; charset=utf-8", "index.html missing")
                return

            if path == "/api/status":
                st = engine.get_status()
                st["is_admin"] = self._is_admin()
                st["kmod_job"] = kmod_mgr.job_state()
                self._json(st)
                return

            if path == "/api/config":
                self._json({"ok": True, "config": engine.store.get(), "config_rev": engine.store.revision})
                return

            if path == "/api/history":
                try:
                    hours = float(qs.get("hours", ["24"])[0])
                except ValueError:
                    hours = 24.0
                self._json({"ok": True, "hours": hours, "points": engine.get_history(hours=hours)})
                return

            if path == "/api/kmod/status":
                self._json({
                    "ok": True,
                    "kmod": kmod_mgr.kmod_status(),
                    "job": kmod_mgr.job_state(),
                })
                return

            if path == "/api/kmod/log":
                if not self._require_admin():
                    return
                self._json({"ok": True, "job": kmod_mgr.job_state()})
                return

            if path == "/api/diag":
                if not self._require_admin():
                    return
                tar_bytes = build_diag_tarball(engine, kmod_mgr, state_dir)
                ts = time.strftime("%Y%m%d-%H%M%S")
                self._send(
                    200,
                    "application/gzip",
                    tar_bytes,
                    extra_headers={
                        "Content-Disposition": f'attachment; filename="n5fan-diag-{ts}.tar.gz"',
                    },
                )
                return

            self._json({"ok": False, "error": f"not found: {path}"}, 404)

        # ---- PUT ----
        def do_PUT(self) -> None:  # noqa: N802
            path, _qs = self._route()
            if path != "/api/config" and not path.startswith("/api/zone/"):
                self._json({"ok": False, "error": "not found"}, 404)
                return
            if not self._require_admin():
                return
            payload = self._parse_json_body()
            if payload is None:
                return

            if path.startswith("/api/zone/"):
                fid = path[len("/api/zone/"):].strip("/")
                zone_patch = payload.get("zone", payload)
                if not isinstance(zone_patch, dict):
                    self._json({"ok": False, "error": "无效的分区配置对象"}, 400)
                    return
                try:
                    saved = engine.store.update_zone(fid, zone_patch, preserve_calibration=True)
                except Exception as exc:
                    self._json({"ok": False, "error": f"分区配置校验失败: {exc}"}, 400)
                    return
                engine.step_once()
                self._json({"ok": True, "fan": fid, "config": saved, "config_rev": engine.store.revision})
                return

            cfg_obj = payload.get("config", payload)
            try:
                old_cfg = engine.store.get()
                saved = engine.store.patch(cfg_obj, preserve_calibration=True)
            except Exception as exc:
                self._json({"ok": False, "error": f"配置校验失败: {exc}"}, 400)
                return

            # Sync HAL fallback/experimental settings
            engine.hal.configure(
                experimental_write=saved["experimental_write"],
                allow_devport_fallback=saved["allow_devport_fallback"],
            )
            # If user toggled experimental_write while hwmon driver is loaded, reload module asynchronously
            if saved["experimental_write"] != old_cfg["experimental_write"] and engine.hal.backend.name == "hwmon":
                kmod_mgr.start_action("load", experimental_write=saved["experimental_write"])

            engine.step_once()
            self._json({"ok": True, "config": saved, "config_rev": engine.store.revision})

        # ---- POST ----
        def do_POST(self) -> None:  # noqa: N802
            path, _qs = self._route()
            if not self._require_admin():
                return

            if path == "/api/mode":
                payload = self._parse_json_body()
                if payload is None:
                    return
                mode = str(payload.get("mode", ""))
                if mode not in VALID_MODES:
                    self._json({"ok": False, "error": f"不支持的模式: {mode}"}, 400)
                    return
                if mode != "ec_auto" and not engine.hal.backend.writable:
                    self._json(
                        {"ok": False, "error": "当前处于只读模式，请先加载驱动并开启调速写入权限"},
                        409,
                    )
                    return
                cfg = engine.store.get()
                cfg["mode"] = mode
                # Reset per-zone overrides when switching global mode (unless keep_overrides=true)
                if not payload.get("keep_overrides", False):
                    for z in cfg["zones"].values():
                        z["mode_override"] = "follow"
                saved = engine.store.save(cfg)
                if mode == "ec_auto":
                    engine.hal.set_auto_all()
                engine.step_once()
                self._json({"ok": True, "mode": saved["mode"], "config": saved})
                return

            if path == "/api/zone/fixed":
                payload = self._parse_json_body()
                if payload is None:
                    return
                fan = str(payload.get("fan", ""))
                if fan not in ("cpu", "ssd", "hdd", "pcie"):
                    self._json({"ok": False, "error": f"未知风扇通道: {fan}"}, 400)
                    return
                if not engine.hal.backend.writable:
                    self._json({"ok": False, "error": "当前处于只读模式"}, 409)
                    return
                try:
                    pct = float(payload["pwm_pct"])
                except (KeyError, ValueError, TypeError):
                    self._json({"ok": False, "error": "缺少有效的 pwm_pct 参数"}, 400)
                    return
                saved = engine.store.update_zone(fan, {"mode_override": "fixed", "fixed_pwm_pct": pct})
                engine.step_once()
                self._json({
                    "ok": True,
                    "fan": fan,
                    "pwm_pct": saved["zones"][fan]["fixed_pwm_pct"],
                    "config_rev": engine.store.revision,
                })
                return

            if path == "/api/experimental":
                payload = self._parse_json_body()
                if payload is None:
                    return
                enable = bool(payload.get("enable", False))
                cfg = engine.store.get()
                cfg["experimental_write"] = enable
                if not enable:
                    # Reverting to read-only must restore EC automatic control first!
                    cfg["mode"] = "ec_auto"
                    for z in cfg["zones"].values():
                        z["mode_override"] = "follow"
                    engine.hal.set_auto_all()
                saved = engine.store.save(cfg)
                engine.hal.configure(
                    experimental_write=saved["experimental_write"],
                    allow_devport_fallback=saved["allow_devport_fallback"],
                )
                reloading = False
                if engine.hal.backend.name == "hwmon":
                    ok, _msg = kmod_mgr.start_action("load", experimental_write=enable)
                    reloading = ok
                engine.step_once()
                self._json({
                    "ok": True,
                    "experimental_write": enable,
                    "reloading_kmod": reloading,
                    "writable": engine.hal.backend.writable,
                })
                return

            if path == "/api/restore":
                errs = engine.restore_ec_auto()
                engine.step_once()
                self._json({"ok": len(errs) == 0, "errors": errs, "message": "已交还主板 EC 自动控温"})
                return

            if path == "/api/test":
                payload = self._parse_json_body()
                if payload is None:
                    return
                fan = str(payload.get("fan", ""))
                ok, msg = engine.start_self_test(fan)
                self._json({"ok": ok, "message": msg}, 200 if ok else 409)
                return

            if path == "/api/test/stop":
                engine.stop_self_test()
                self._json({"ok": True, "message": "已请求中止自检"})
                return

            if path == "/api/kmod/action":
                payload = self._parse_json_body()
                if payload is None:
                    return
                action = str(payload.get("action", ""))
                cfg = engine.store.get()
                exp = bool(payload.get("experimental_write", cfg["experimental_write"]))
                if action == "unload":
                    engine.restore_ec_auto()
                ok, msg = kmod_mgr.start_action(action, experimental_write=exp)
                self._json({"ok": ok, "message": msg}, 200 if ok else 409)
                return

            self._json({"ok": False, "error": f"not found: {path}"}, 404)

        def address_string(self) -> str:
            # Mandatory on UnixStreamServer: parent BaseHTTPRequestHandler expects (host, port)
            return "-"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep server.log concise and noise-free
            pass

    return N5FanHandler
