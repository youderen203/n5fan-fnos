#!/usr/bin/env python3
"""
n5fand — Minisforum N5 / N5 Pro fan control daemon for fnOS.

Listens on a Unix domain socket (forwarded by fnOS unified gateway at /app/n5fan),
runs the 2s thermal/fan control loop, enforces safety failsafes, updates the
watchdog heartbeat, and guarantees EC-auto restoration on any exit.
"""
from __future__ import annotations

import argparse
import atexit
import os
import signal
import socketserver
import sys

# Allow direct execution as `python3 /var/apps/n5fan/target/server/n5fand.py`
_HERE = os.path.dirname(os.path.abspath(__file__))
_APP_ROOT = os.path.dirname(_HERE)
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from server.api import KmodJobManager, make_handler
from server.config_store import ConfigStore
from server.engine import FanControlEngine
from server.hal import HalManager
from server.sensors import SensorHub


class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    ap = argparse.ArgumentParser(description="Minisforum N5 Pro fan control daemon for fnOS")
    ap.add_argument("--socket", required=True, help="Unix socket path (e.g. /var/apps/n5fan/target/app.sock)")
    ap.add_argument("--www", required=True, help="Web UI directory")
    ap.add_argument("--scripts", required=True, help="Scripts directory")
    ap.add_argument("--data", required=True, help="Static data directory (presets.json, ec_map.json)")
    ap.add_argument("--state", required=True, help="Persistent state/config directory (TRIM_PKGVAR)")
    ap.add_argument("--etc", default="", help="Secondary static config mirror directory (TRIM_PKGETC)")
    args = ap.parse_args()

    os.umask(0o077)
    os.makedirs(args.state, mode=0o700, exist_ok=True)
    try:
        os.chmod(args.state, 0o700)
    except OSError:
        pass
    etc_dir = args.etc or os.environ.get("TRIM_PKGETC") or ""
    if etc_dir:
        try:
            os.makedirs(etc_dir, mode=0o700, exist_ok=True)
        except OSError:
            etc_dir = ""
    store = ConfigStore(state_dir=args.state, data_dir=args.data, etc_dir=etc_dir or None)
    cfg = store.get()

    hal = HalManager(
        experimental_write=cfg["experimental_write"],
        allow_devport_fallback=cfg["allow_devport_fallback"],
    )
    sensors = SensorHub()
    engine = FanControlEngine(hal=hal, sensors=sensors, store=store, state_dir=args.state)
    kmod_mgr = KmodJobManager(scripts_dir=args.scripts, state_dir=args.state, engine=engine)

    cleaned = {"done": False}

    def cleanup() -> None:
        if cleaned["done"]:
            return
        cleaned["done"] = True
        sys.stderr.write("[n5fand] shutting down, restoring EC automatic fan control...\n")
        sys.stderr.flush()
        try:
            engine.stop()
        except Exception:
            pass
        try:
            hal.close()
        except Exception:
            pass

    atexit.register(cleanup)

    # Initial tick so /api/status is immediately populated
    try:
        engine.step_once()
    except Exception as exc:
        sys.stderr.write(f"[n5fand] initial tick warning: {exc}\n")

    engine.start()

    if os.path.exists(args.socket):
        try:
            os.remove(args.socket)
        except OSError:
            pass

    handler_cls = make_handler(
        engine=engine,
        kmod_mgr=kmod_mgr,
        www_dir=args.www,
        state_dir=args.state,
    )
    httpd = ThreadingUnixHTTPServer(args.socket, handler_cls)
    os.chmod(args.socket, 0o666)

    def _on_signal(signum: int, _frame: object) -> None:
        sys.stderr.write(f"[n5fand] received signal {signum}\n")
        sys.stderr.flush()
        # shutdown() must be called from another thread to avoid deadlocking serve_forever()
        import threading
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    def _on_sighup(_signum: int, _frame: object) -> None:
        import threading

        def _reload() -> None:
            try:
                sys.stderr.write("[n5fand] SIGHUP received, reloading config and HAL backend...\n")
                sys.stderr.flush()
                new_cfg = store.reload()
                hal.configure(
                    experimental_write=new_cfg["experimental_write"],
                    allow_devport_fallback=new_cfg["allow_devport_fallback"],
                )
                hal.refresh_backend()
                engine.step_once()
            except Exception as exc:
                sys.stderr.write(f"[n5fand] SIGHUP reload error: {exc}\n")
                sys.stderr.flush()

        threading.Thread(target=_reload, daemon=True).start()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _on_sighup)

    sys.stderr.write(
        f"[n5fand] listening on {args.socket} | board={hal.board.profile_label} | backend={hal.backend.name} | writable={hal.backend.writable}\n"
    )
    sys.stderr.flush()

    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
        cleanup()
        try:
            if os.path.exists(args.socket):
                os.remove(args.socket)
        except OSError:
            pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
