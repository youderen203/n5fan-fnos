# Third-Party Kernel Module Notice

`minisforum_n5_it5571.c` is derived from the open-source community project:
- **Upstream**: https://github.com/ltdstudio/minisforum-n5-it5571
- **Author**: ltdstudio (Edmond_L)
- **License**: GNU General Public License v2.0 only (`GPL-2.0-only`), see `LICENSE`
- **Disclaimer**: see `DISCLAIMER.md`

## Modifications for fnOS (`n5fan`, 2026-11-22)

1. **Linux `< 6.11` compatibility wrapper (`v0.2.0` → `v0.2.1-n5fan`)**:
   - Added `#include <linux/version.h>` and `n5_remove_compat()` guarded by `#if LINUX_VERSION_CODE < KERNEL_VERSION(6, 11, 0)` so the module builds cleanly on Debian 12 / fnOS LTS kernels (such as Linux 6.6.x) as well as Linux 6.11+.
2. **Minisforum N5 Pro (BIOS 1.05 / EC 0.14) CPU manual PWM fix (`v0.2.1-n5fan`)**:
   - In `n5_set_pwm_locked()` for channel `0` (CPU fan), before writing `P1..P4` (`0x23/0x25/0x27/0x29`) and issuing action `0x20`, write CPU curve temperature thresholds `T1..T4` via PMC2 subcommands `0x22/0x24/0x26/0x28 = {5, 10, 15, 20}` °C.
   - Without this, EC SRAM `0x0861..0x0864` remains at N5 Pro BIOS 1.05 defaults `{55, 70, 80, 90}` °C and forces `DCR1 = 0` (`0 RPM`) whenever CPU temperature is below 55 °C.
3. All other hardware register definitions, DMI allowlists (`N5/F8NAA`, `N5 PRO/F8NAA`, `N5A/F8NAB`, `N5 AIR/F8NAB`), experimental read-only write guards (`experimental_write=1`), and hwmon ABI interfaces remain faithful to upstream `ltdstudio/minisforum-n5-it5571`.
