# N5 Pro 风扇控制（`n5fan`）开发、实机特性与维护记录

> 最后更新：2026-11-22（当前版本 **`v0.1.5`**）  
> 用途：沉淀 Minisforum N5 Pro 实机测得的 EC/风扇硬件特性、已踩坑记录、常见修改入口与标准打包升级流程，方便后续随时微调曲线、UI 或适配新内核。

---

## 1. 实机验证环境档案

| 项目 | 实测值 |
|---|---|
| 主机型号 / 主板 DMI | `Minisforum N5 PRO` / `F8NAA`（实验性写保护白名单） |
| BIOS / EC 版本 | `BIOS 1.05` / `EC 0.14` |
| EC 芯片 | `ITE IT5571`（Super I/O Chip ID `0x5571`） |
| 系统与内核 | 飞牛 fnOS（Debian 12），Linux `6.18.18.c1186-trim` |
| 安全启动 / 锁定 | `Secure Boot: disabled` / `lockdown: none` |
| 编译环境 | 宿主机 `gcc-12` + `/lib/modules/<kver>/build` + Docker 均可用 |
| 关键 hwmon | `k10temp`（CPU Tctl）、`amdgpu`（核显）、`nvme*`、`minisforum_n5_it5571`（驱动模块） |
| 卸载洁净度 | **已实机验证零残留**（卸载后自动停服务、恢复 EC 自动、卸载 `.ko`、删除 `/var/apps/n5fan`、清理锁与临时目录） |

---

## 2. N5 Pro 实机测得的风扇与 EC 硬件特性（调优核心依据）

### 2.1 四区风扇实测转速与响应特性

| 通道 | 硬件 PWM / TACH | EC 自动默认转速 | 实测可控转速范围 | 响应稳定时间 | 实机关键注意点 |
|---|---|---|---|---|---|
| **CPU 风扇** (`pwm1`) | `DCR1` / `TACH1` | BIOS 曲线 `<55°C` 停转 `0 RPM`；EC 内置表 `2000 RPM` (`DCR1≈85`) | `47% (120) → ~2736 RPM`<br>`94% (240) → ~4845 RPM` | **2–3 秒** | 必须同步写 `0x22/24/26/28` 下调 `T1–T4` 至 `{5,10,15,20}°C`，否则 `<55°C` 时 `0x20` 会强制停转 `0 RPM` |
| **SSD 风扇** (`pwm2`) | `DCR2` / `TACH2` | EC 内置表 `~2200 RPM` (`DCR2≈74`) | `20% → 1722 RPM`<br>`25% → 2036 RPM`<br>`30% → 2296 RPM`<br>`40% → 2764 RPM`<br>`50% → 3203 RPM`<br>`65% → 3743 RPM`<br>`80% → 4244 RPM`<br>`100% → 4845 RPM` | **2–3 秒** | 线性度极好，最低启转稳定（实测 20% 仍稳转 1722 RPM） |
| **HDD 双 92mm** (`pwm3`) | `DCR3+DCR4` / `TACH3` | EC 内置表 `~1200 RPM` (`DCR3/4≈85/87`) | `20–25% → ~925 RPM`（最低平台）<br>`50% (128) → ~2085 RPM`<br>`100% (255) → ~3580 RPM` | **100% 起转 ~9 秒；降速 ~5 秒** | `DCR3`/`DCR4` 分步错开 2–3 秒更新，且 `TACH3` 按 **~4–5 秒离散窗口**刷新；自检必须首档等 11s、后续每档等 7s |
| **PCIe 预留口** (`pwm4`) | `DCR5` / 无 TACH | 无反馈 (`0 RPM`) | 支持 `0–255` PWM | — | 无硬件测速，固定 `0 RPM` 为正常行为，不触发停转保护 |

### 2.2 IT5571 内部 SRAM 关键地址速查（I2EC `0x2E/0x2F` 只读诊断用）

| SRAM 地址 | 含义 | N5 Pro 实机观测值 |
|---|---|---|
| `0x0304 / 0x0305 / 0x0306 / 0x0309` | System / Board / Ambient / CPU 温度（°C） | 与 `hwmon temp2/3/4/1` 及 `k10temp` 一致 |
| `0x0310–0x0327` | EC 原生 CPU 自动 RPM 目标表 | `0x14=2000`、`0x17=2300` … `0x22=3400 RPM` |
| `0x0330–0x0338` | EC 原生 SSD 自动 RPM 目标表 | `0x16=2200`、`0x1a=2600 RPM` |
| `0x0370–0x0381` | EC 原生 HDD 自动 RPM 目标表 | `0x0c=1200`、`0x10=1600 RPM` |
| `0x0860` | CPU 自定义曲线使能位 | `0x20` 置 `1`、`0x21` 清 `0`（交还 EC 内置表） |
| `0x0861–0x0864` | CPU 曲线温度阈值 `T1–T4` | BIOS 1.05 默认 `37 46 50 5a`（`55/70/80/90°C`），对应 PMC2 **`0x22/24/26/28`** |
| `0x0865–0x0868` | CPU 曲线输出 `P1–P4` | 对应 PMC2 **`0x23/25/27/29`** |
| `0x087a / 0x087b / 0x087c` | CPU / SSD / HDD 当前手动输出缓存 | 写入 PWM 后实时更新 |
| `0x1802–0x1809` | 硬件 `DCR0–DCR7` 实时占空比（`0–255`） | `DCR1=CPU`、`DCR2=SSD`、`DCR3+4=HDD`、`DCR5=PCIe` |

---

## 3. 代码结构与常见调整入口速查

| 你想调整什么 | 修改哪个文件 | 说明 |
|---|---|---|
| 静音 / 均衡 / 性能默认曲线、安全下限曲线 | `n5fan/app/data/presets.json` | 改完打包升级生效；安全下限决定用户曲线不可低于的底线 |
| 默认迟滞、步进、停转检测秒数、过温阈值 | `n5fan/app/server/config_store.py` | 含字段范围钳位逻辑 |
| 调速算法、自检扫频档位与等待时间、7 重保护 | `n5fan/app/server/engine.py` | `_self_test_wait_s()` 控制各通道每档等待秒数 |
| 温度源采集、休眠硬盘免唤醒策略 | `n5fan/app/server/sensors.py` | `smartctl -n standby` 后台异步线程，不阻塞 2s 主循环 |
| 内核驱动 EC/PMC2 写入协议 | `n5fan/app/kmod/minisforum_n5_it5571.c` | **修改后须同步修改** `base.py` / `backend_devport.py` / `ec_map.json`，并保留 GPL-2.0 修改说明与递增 `MODULE_VERSION` |
| Web UI 布局、配色、图表、侧边栏 SVG 图标 | `n5fan/app/www/index.html` | 单文件零外部依赖，支持浅色/深色主题与飞牛统一网关前缀 `/app/n5fan` |
| 桌面 64/256px PNG 图标 | `.tools/gen_icons.py` | 运行 `python3 .tools/gen_icons.py` 自动更新 4 处 PNG |
| 驱动自动编译、SHA-256 缓存校验与重载 | `n5fan/app/scripts/n5fan-kmod` | 缓存 `.ko` 时同步写入 `.src.sha256`，源码变动自动重编 |
| 应用安装 / 升级 / 启停 / 卸载清理钩子 | `n5fan/cmd/*` | 全部使用 `--fast` + 超时保护，绝不阻塞飞牛应用中心 |
| 应用版本号与更新日志 | `n5fan/manifest` | **每次要覆盖安装前必须递增 `version`** |

---

## 4. 修改 → 验证 → 打包 → 升级标准流程（防踩坑清单）

1. **递增版本号（必做）**：
   - 修改 `n5fan/manifest` 中的 `version`（例如 `0.1.2` → `0.1.3`）并补充 `changelog`。
   - **坑点**：飞牛应用中心不允许相同版本号覆盖安装，否则会弹窗报「已安装相同或更高版本」。
2. **如修改了驱动源码 `minisforum_n5_it5571.c`**：
   - 在文件顶部注释追加修改日期与改动摘要（GPL-2.0 Section 2a 要求），递增 `MODULE_VERSION`。
   - 同步更新 `n5fan/app/server/hal/base.py`、`backend_devport.py` 和 `ec_map.json`。
   - 升级安装后 `n5fan-kmod` 会自动识别 `.src.sha256` 变化并重编重载新 `.ko`。
3. **如修改了图标脚本 `.tools/gen_icons.py`**：
   ```bash
   python3 .tools/gen_icons.py
   ```
4. **本地测试与打包（一键执行）**：
   ```bash
   cd n5fan-fnos
   python3 -m unittest discover -s tests -v
   bash -n build.sh n5fan/cmd/* n5fan/app/scripts/*
   bash build.sh
   # 确认包内版本号：
   tar -xOf n5fan/n5fan.fpk manifest | head -n 3
   ```
5. **在飞牛端升级**：
   - 打开飞牛网页端「应用中心 → 手动安装」，上传 `n5fan/n5fan.fpk` 即可无缝覆盖升级（自动保留 `/var/apps/n5fan/var/config.json` 配置与曲线）。

---

## 5. 版本演进与已踩坑记录

### `v0.1.0`（2026-11-22）
- 首个完整可安装 `.fpk`：飞牛原生浅/深色双栏界面、4 区温控曲线、双后端（`minisforum_n5_it5571` 内核驱动 + `/dev/port` 直通）、免唤醒机械硬盘测温、24h 趋势图、7 重失效保护与独立看门狗。
- 关键防坑设计：
  - `install_callback` / `main` 启动路径只走 `--fast` 离线快速编译 + 45s 超时，防止联网拉镜像卡死飞牛启停；
  - `smartctl`/`nvidia-smi` 放后台线程 + 严格 `confirmed_awake` 守卫，不阻塞调速主循环、不唤醒休眠盘；
  - `heartbeat` 原子替换 + 卸载脚本强制恢复 EC 自动、卸载模块、清理进程与残留文件。

### `v0.1.1`（2026-11-22，N5 Pro 实机调优版）
- **修复 CPU 低温扫频/调速 0 RPM**：实机查出 N5 Pro BIOS 1.05 默认 `SRAM 0x0861–0x0864` (`T1–T4`) 为 `55/70/80/90°C`，补上 PMC2 `0x22/24/26/28` 下调至 `{5,10,15,20}°C`。
- **修复 HDD 扫频驼峰异常**：实机测出 `DCR3/DCR4` 错开更新 + `TACH3` ~4–5s 离散刷新窗口，将 HDD 扫频改为首档 11s、后续每档 7s。
- **修复自检 0 RPM 误报「自检完成」**：测速通道 100% 仍为 `0 RPM` 时直接判 `failed` 并红字报错，不覆盖校准数据。
- **修复界面蓝色只读横幅误显**：补上 `[hidden]{display:none !important}`，避免 `.banner{display:flex}` 覆盖 `hidden` 属性。
- **增加驱动源码 SHA-256 缓存校验**（`n5fan-kmod`），确保 `.fpk` 升级自动重编新版 `.ko`。
- **优化低温停转提示**：EC 自动模式下低温 `0 RPM` 显示绿色「低温停转」标签。

### `v0.1.2`（2026-11-22）
- **修复侧边栏 SVG 图标 5 片扇叶非等分问题**：改为单路径绕 `(32, 32)` 精确旋转 `0°/72°/144°/216°/288°` + `transform-box: view-box`，消除视觉不均与旋转偏心。
- 递增版本号为 `0.1.2` 以支持在已装 `0.1.1` 的飞牛系统上直接覆盖升级。

### `v0.1.3`（2026-11-22）
- **消除左上角重复标题**：移除左侧边栏顶部冗余的 `.brand` 图标与标题块（飞牛桌面窗口顶栏已自带应用图标与「N5 Pro 风扇控制」标题），左侧直接呈现导航栏，与飞牛原生应用（「应用中心」等）风格完全一致；硬件平台与驱动信息仍在右上主区副标题完整显示。

### `v0.1.4`（2026-11-22，安全加固版）
- **Linux 内核 `SO_PEERCRED` 对端身份校验**：[api.py](n5fan/app/server/api.py) 在处理 `app.sock` 连接时通过内核 `SO_PEERCRED` 验证真实进程 UID，仅信任 `root`（UID 0）及非交互系统服务网关进程（`0 < UID < 1000` 且属 `www-data/nginx/trim*` 或 `nologin/false`）提交的 `X-Trim-Isadmin: true`；普通本机 SSH 用户（`UID >= 1000`）或 `nobody`（`65534`）即便直接连接 `app.sock` 伪造管理员请求头也会被 `403` 拦截。
- **最小文件权限收敛**：`n5fand` 启用 `umask(0077)`，`/var/apps/n5fan/var` 设为 `0700`，`config.json` 设为 `0600`。
- **HTTP 安全响应头**：增加 `X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer` 与严格的同源 `Content-Security-Policy`（含 `frame-ancestors 'self'` 兼容飞牛桌面窗口嵌入）。

### `v0.1.5`（2026-11-22，配置与校准数据防丢修复）
- **修复旧缓存覆盖清空校准数据**：`ConfigStore.patch()` / `PUT /api/config` / `PUT /api/zone/<id>` 改为原子局部合并，且服务端默认强制保留现有 `calibration`（前端任何保存曲线、切开关、改保护阈值操作均不再携带或清空 `calibration`）。
- **双路径持久化 + 升级自动备份恢复**：`config.json` 每次写入原子同步至 `TRIM_PKGVAR/config.json`、`TRIM_PKGVAR/config.json.bak` 与 `TRIM_PKGETC/config.json`；`upgrade_init` 升级前先校验并备份配置，`upgrade_callback` 升级后自动校验并补回缺失的曲线/校准数据；`install_callback` 检测到已有旧配置时保留用户曲线、校准与运行模式，不再用向导默认值覆盖。
- **前端多区草稿保留 + `config_rev` 实时同步**：在「温控曲线」页切换 CPU / SSD / HDD / PCIe 不再静默丢弃未保存曲线，标签带 `•` 提示且点一次「保存并应用」即可保存全部已修改分区；后端 `config_rev` 变更时前端自动刷新 `state.config`。

---

## 6. 后续可继续微调的方向（备忘）

1. **预设曲线精调**：基于实测转速区间（CPU `2700–4850`、SSD `1722–4845`、HDD `925–3580 RPM`），可按你放在客厅/书房的实际听感继续微调 `n5fan/app/data/presets.json` 中「静音 / 均衡 / 性能」三套曲线。
2. **PCIe 扩展风扇实测**：若后续在 PCIe 槽加装独显/扩展卡并接入 PCIe 风扇，可顺手验证 `0x32/34/36/38` 是否与 CPU `0x22/24/26/28` 对称（目前未实测，暂保持上游行为不盲写）。
3. **飞牛系统内核大版本升级后**：`n5fan-kmod` 会按新内核版本自动离线重编；若新版 fnOS 未预装对应 `linux-headers`，在「驱动与诊断」页点击「安装内核头文件」→「编译并加载内核驱动」即可。
