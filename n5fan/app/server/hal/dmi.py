from __future__ import annotations

import os
from dataclasses import dataclass, asdict
from typing import Optional


@dataclass
class BoardInfo:
    sys_vendor: str = ""
    product_name: str = ""
    board_vendor: str = ""
    board_name: str = ""
    bios_version: str = ""
    bios_date: str = ""
    ec_firmware_release: str = ""
    profile_id: str = "unknown"
    profile_label: str = "未识别主板"
    supported: bool = False
    validated: bool = False
    experimental: bool = False
    lockdown: str = ""
    secure_boot: Optional[bool] = None

    def to_dict(self) -> dict:
        return asdict(self)


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().replace("\x00", "").strip()
    except OSError:
        return ""


def _detect_lockdown() -> str:
    raw = _read_text("/sys/kernel/security/lockdown")
    if not raw:
        return "unknown"
    # Format: "[none] integrity confidentiality"
    for tok in raw.split():
        if tok.startswith("[") and tok.endswith("]"):
            return tok[1:-1]
    return raw


def _detect_secure_boot() -> Optional[bool]:
    efi_dir = "/sys/firmware/efi/efivars"
    if not os.path.isdir(efi_dir):
        return None
    try:
        for fn in os.listdir(efi_dir):
            if fn.startswith("SecureBoot-"):
                with open(os.path.join(efi_dir, fn), "rb") as fh:
                    data = fh.read()
                if len(data) >= 5:
                    return data[4] == 1
    except OSError:
        pass
    return None


def classify_board(product_name: str, board_name: str) -> tuple[str, str, bool, bool, bool]:
    """Return (profile_id, profile_label, supported, validated, experimental)."""
    prod = product_name.strip().upper()
    board = board_name.strip().upper()

    if board == "F8NAA":
        if prod == "N5":
            return ("n5_f8naa", "Minisforum N5 / F8NAA", True, True, False)
        if prod in ("N5 PRO", "N5PRO"):
            return ("n5_pro_f8naa", "Minisforum N5 Pro / F8NAA (实验性)", True, False, True)
        return ("f8naa_variant", f"Minisforum {product_name or 'F8NAA'} / F8NAA (实验性)", True, False, True)

    if board == "F8NAB":
        if prod in ("N5A", "N5 AIR", "N5AIR"):
            return ("n5_air_f8nab", "Minisforum N5 Air / F8NAB (实验性)", True, False, True)
        return ("f8nab_variant", f"Minisforum {product_name or 'F8NAB'} / F8NAB (实验性)", True, False, True)

    return ("unknown", f"{product_name or 'Unknown'} / {board_name or 'Unknown'}", False, False, False)


def detect_dmi(dmi_root: str = "/sys/class/dmi/id") -> BoardInfo:
    sys_vendor = _read_text(os.path.join(dmi_root, "sys_vendor"))
    product_name = _read_text(os.path.join(dmi_root, "product_name"))
    board_vendor = _read_text(os.path.join(dmi_root, "board_vendor"))
    board_name = _read_text(os.path.join(dmi_root, "board_name"))
    bios_version = _read_text(os.path.join(dmi_root, "bios_version"))
    bios_date = _read_text(os.path.join(dmi_root, "bios_date"))
    ec_rel = _read_text(os.path.join(dmi_root, "ec_firmware_release"))

    pid, plabel, supported, validated, experimental = classify_board(product_name, board_name)
    return BoardInfo(
        sys_vendor=sys_vendor,
        product_name=product_name,
        board_vendor=board_vendor,
        board_name=board_name,
        bios_version=bios_version,
        bios_date=bios_date,
        ec_firmware_release=ec_rel,
        profile_id=pid,
        profile_label=plabel,
        supported=supported,
        validated=validated,
        experimental=experimental,
        lockdown=_detect_lockdown(),
        secure_boot=_detect_secure_boot(),
    )


def ioport_owner(port: int, ioports_path: str = "/proc/ioports") -> Optional[str]:
    """Return kernel driver name owning an x86 I/O port if claimed, else None."""
    try:
        with open(ioports_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if ":" not in line:
                    continue
                rng, owner = line.split(":", 1)
                rng = rng.strip()
                owner = owner.strip()
                if "-" not in rng:
                    continue
                lo_s, hi_s = rng.split("-", 1)
                lo = int(lo_s, 16)
                hi = int(hi_s, 16)
                # Ignore top-level generic ranges like "0000-0cf7 : PCI Bus 0000:00"
                # and "pnp 00:0x" reservations; only report active leaf drivers.
                if lo <= port <= hi:
                    low_owner = owner.lower()
                    if low_owner.startswith("pci bus") or low_owner.startswith("pnp "):
                        continue
                    if (hi - lo) <= 0x10:
                        return owner
    except (OSError, ValueError):
        pass
    return None
