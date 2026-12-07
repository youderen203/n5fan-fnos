# N5 Pro 风扇控制（飞牛 fnOS 应用）

> 专为 **铭凡 Minisforum N5 / N5 Pro（主板 `F8NAA` / ITE `IT5571` EC）** 与 **N5 Air（`F8NAB`）** 打造的飞牛私有云 fnOS 原生应用（`.fpk`），支持飞牛网页端一键手动安装、桌面图标直达、四区独立温控曲线与硬件安全保护。

---

## 核心特性

- **飞牛原生风格与统一网关集成**：
  - 双栏浅色 / 深色主题，内置纯离线单页 Web UI（零外部 CDN/字体/埋点），通过飞牛统一网关 Unix 域套接字 `app.sock` 转发，不开任何额外 TCP/UDP 端口。
  - Linux 内核 `SO_PEERCRED` 对端身份校验 + `X-Trim-Isadmin` 管理员鉴权，防止本机普通用户越权伪造请求头；配置与状态目录严格采用 `0700` / `0600` 最小权限。
- **四区独立风道监控与调速（已在 N5 Pro / F8NAA / BIOS 1.05 / EC 0.14 实机验证）**：
  - `CPU 风扇`（`pwm1` / `DCR1` / `TACH1`）：已修复上游驱动在 N5 Pro BIOS 1.05 低温（`<55°C`）停转问题（同步下调 `T1–T4` 阈值 `0x22/24/26/28`）。
  - `SSD 风扇`（`pwm2` / `DCR2` / `TACH2`）：实测 `20%–100%` 线性调速（`~1722–4845 RPM`）。
  - `HDD 硬盘仓风扇`（`pwm3` / `DCR3+DCR4` / `TACH3`）：双 92mm 联动调速（`~925–3580 RPM`），已适配 EC 慢速测速刷新窗口。
  - `PCIe 预留风扇`（`pwm4` / `DCR5`）：支持 PWM 调速（硬件无 TACH 反馈，固定 `0 RPM` 不误报停转）。
- **双硬件后端自适应**：
  - **后端 A（首选）**：内置开源 `minisforum_n5_it5571` Linux `hwmon` 内核驱动源码（GPL-2.0-only，已附 Linux `< 6.11` 兼容补丁与 N5 Pro CPU 阈值修复，自动按内核头文件离线快速编译，升级通过源码 SHA-256 自动重编重载）。
  - **后端 B（零编译降级）**：宿主机暂缺内核头文件时，在通过 DMI 白名单与 IT5571 芯片 ID (`0x5571`) 双重校验后，可通过 `/dev/port` 走同一套 PMC2 `0xD5` 协议工作。
- **丰富温度源 & 休眠硬盘免唤醒**：
  - 自动聚合 `k10temp`（CPU）、`amdgpu`（核显）、`nvme*`（固态硬盘）、EC 四路板载温度、SATA/SAS 机械硬盘及 NVIDIA 独显温度。
  - 机械硬盘在后台异步线程严格通过 `smartctl -n standby` 采样，**绝不唤醒休眠硬盘**。
- **可视化调速、自检扫频与升级无损保留**：
  - 交互式 SVG 曲线编辑器（支持拖拽/增删节点、多区草稿保留、安全下限红色保护区、迟滞防抖与平滑步进限速）。
  - 安全向下扫频自检（100%→20% 分通道稳定等待，过温自动中止）与 24 小时温度/转速趋势图。
  - 配置文件（含四区自定义曲线与校准数据）原子双写镜像至 `TRIM_PKGVAR` 与 `TRIM_PKGETC`，覆盖升级无损保留；卸载勾选不保留配置时彻底零残留清理。
- **七重安全失效保护**：
  1. DMI 主板白名单拦截，绝不在无关主板写 EC；
  2. N5 Pro / N5 Air 首次安装默认**只读监控 + EC 自动**，核对读数无误后由管理员显式开启调速写入；
  3. 温度源丢失自动拉升该区至 100%；
  4. CPU ≥ 95°C 强制全机四区 100%；
  5. 任一活动 HDD ≥ 55°C 强制硬盘仓 100%；
  6. 有测速风扇指令 > 30% 且持续 10s 为 0 RPM 时告警并 100% 尝试重启；
  7. 正常退出、应用停止、卸载或独立看门狗（`n5fan-watchdog`）检测到心跳超时 15s，均自动执行 `n5fan-restore` 交还主板 EC 自动控温。

---

## 支持型号与验证状态

| 型号 | DMI (`product_name` / `board_name`) | 默认权限 | 验证状态 |
|---|---|---|---|
| **Minisforum N5** | `N5` / `F8NAA` | 开放 PWM 写入 | 上游已验证（BIOS 1.04 / Unraid） |
| **Minisforum N5 Pro** | `N5 PRO` / `F8NAA` | 默认只读（页面一键开启调速写入） | **本项目已在 fnOS（Linux `6.18.18-trim` / BIOS 1.05 / EC 0.14）完成四区实机验证** |
| **Minisforum N5 Air** | `N5A` 或 `N5 AIR` / `F8NAB` | 默认只读（实验性） | 未实机验证，请谨慎测试 |

---

## 安装与首次使用

### 1. 前置准备
- 建议在主板 BIOS/UEFI 中关闭 **Secure Boot**（否则未签名的 `minisforum_n5_it5571.ko` 模块与 `/dev/port` 会被内核 lockdown 拦截）。

### 2. 安装 `.fpk`
1. 从本仓库的 **Releases** 页面下载最新 `n5fan.fpk`（或按下方说明自行打包）。
2. 登录飞牛 fnOS 网页端 → **应用中心** → **手动安装** → 上传 `n5fan.fpk`。
3. 首次安装建议保持默认只读监控与 `EC 自动` 完成安装。

### 3. N5 Pro 首次启用流程
1. 从飞牛桌面打开 **「N5 Pro 风扇控制」**，在 **「总览监控」** 核对识别到的主板型号、CPU/SSD/HDD 转速与温度读数。
2. 若需编译驱动且缺头文件，可在 **「驱动与诊断」** 页点击「安装内核头文件」→「编译并加载内核驱动」。
3. 核对读数无误后，点击顶部黄色提示条中的 **「开启调速写入」** 并确认。
4. 可先在 **「风扇自检」** 页对 CPU / SSD / HDD 执行安全扫频，再到 **「温控曲线」** 选用静音/均衡/性能预设或拖拽定制自己的曲线。
5. 任何时候点击左下角红色 **「恢复 EC 自动」** 即可秒级交还主板原生控温。

---

## SSH 命令行工具

安装后自动链接至 `/usr/local/bin/`：

```bash
n5fanctl status                 # 查看四区风扇转速、PWM 与温度
sudo n5fanctl mode balanced     # 切换全局模式 (ec_auto/quiet/balanced/performance/custom/fixed)
sudo n5fanctl set hdd 45        # 临时固定 HDD 仓风扇为 45%
sudo n5fanctl auto              # 立即全部交还 EC 自动
sudo n5fan-restore              # 独立紧急恢复脚本（不依赖守护进程）
sudo n5fan-kmod status          # 查看内核驱动编译与加载状态
sudo n5fan-kmod rebuild         # 内核升级后一键重编并加载驱动
sudo n5fan-probe                # 只读硬件探测并生成诊断归档
```

---

## 从源码自行测试与打包

1. 从飞牛开发者官网下载对应平台（macOS / Linux）的 `fnpack` 工具：https://developer.fnnas.com/docs/cli/fnpack/ ，放到 `.tools/fnpack`（或加入系统 `PATH`）并赋予执行权限 `chmod +x`。
2. 运行单元测试与一键打包：

```bash
python3 -m unittest discover -s tests -v
bash build.sh
# 产物输出至: n5fan/n5fan.fpk
```

- 实机验证数据、目录结构、防踩坑清单与版本演进记录：[docs/DEV-NOTES.md](docs/DEV-NOTES.md)
- IT5571 EC / PMC2 寄存器与 N5 Pro 实测协议映射：[docs/ec-map.md](docs/ec-map.md)

---

## 开源引用与致谢 / Credits & References

本项目严格尊重上游开源作者的版权与许可证要求，全部第三方引用与修改记录详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)：

| 项目 / 来源 | 作者 / 维护方 | 许可证 | 本项目引用方式 |
|---|---|---|---|
| [**`ltdstudio/minisforum-n5-it5571`**](https://github.com/ltdstudio/minisforum-n5-it5571) | `ltdstudio` (`Edmond_L`) | `GPL-2.0-only` | **核心硬件基础**：集成并衍生其 `minisforum_n5_it5571.c` 内核驱动源码及 IT5571 PMC1/PMC2 `0xD5` 协议逆向成果；按 GPL-2.0 完整随包附带源码、[LICENSE](n5fan/app/kmod/LICENSE)、[DISCLAIMER.md](n5fan/app/kmod/DISCLAIMER.md) 与修改说明 [NOTICE.md](n5fan/app/kmod/NOTICE.md) |
| [**飞牛 fnOS 开发者文档与 `fnpack`**](https://developer.fnnas.com/docs/cli/fnpack/) | 飞牛私有云（fnOS） | 官方开发者工具 | 遵循 fnOS `.fpk` 目录规范、统一网关鉴权与持久化生命周期规范，使用官方 `fnpack` 打包 |
| [**Linux Kernel `hwmon` ABI**](https://docs.kernel.org/hwmon/) | Linux Kernel 社区 | `GPL-2.0` | 标准温度/风扇/PWM sysfs 规范（`k10temp`、`amdgpu`、`nvme`、`drivetemp`） |
| [**`lm-sensors` Issue #400**](https://github.com/lm-sensors/lm-sensors/issues/400) | lm-sensors 社区贡献者 | 公开社区讨论 | ITE IT5571 嵌入式控制器在 Linux 下的前期调研参考 |
| [**`smartmontools`**](https://www.smartmontools.org/) (`smartctl`) / `hdparm` | smartmontools / Linux 社区 | `GPL-2.0+` / BSD | 运行时外部 CLI 调用（`-n standby` 免唤醒读取机械硬盘温度，未打包分发） |

> **AI 辅助开发声明与致谢**：本仓库的应用代码、前端界面、运维脚本、自动化单元测试及文档在人工需求设计、实机调试与验收的基础上，均借助 AI 编程助手协作生成与优化（底层驱动与硬件协议严格衍生自 `ltdstudio/minisforum-n5-it5571` 并已完成实机四区验证与 9/9 单元测试）；特此公开说明并向 AI 助手的协助表示感谢，欢迎社区审阅源码与提交改进。

---

## 开源许可证与免责声明 / License & Disclaimer

- 本仓库整体采用 **GNU General Public License v2.0 only (`GPL-2.0-only`)** 许可证发布，详见 [LICENSE](LICENSE)。
- 本项目为社区独立开发工具，**与 Minisforum（铭凡）及飞牛私有云（fnOS）官方均无隶属关系**；软件按“现状（AS IS）”提供，使用硬件调速前请仔细阅读 [n5fan/app/kmod/DISCLAIMER.md](n5fan/app/kmod/DISCLAIMER.md) 并先完成只读核对。

> **⚠️ 重要免责声明（Disclaimer）**
> 1. **硬件与温控风险**：本项目涉及通过 Linux 内核驱动或底层 I/O 端口读写主板嵌入式控制器（ITE IT5571 EC）寄存器以控制风扇转速。尽管内置了白名单拦截、只读默认态、高温强制满速与看门狗交还 EC 等多重保护，但不同主板批次、BIOS/EC 固件版本或非预期异常仍可能导致风扇停转、转速异常、设备过热甚至硬件损坏。
> 2. **数据与业务安全**：在 NAS / 生产存储设备上启用自定义风扇调速前，请先做好重要数据备份，并在默认只读模式下核对全部温度与转速读数正常后再手动开启写入权限；请勿将温控下限设得过低。
> 3. **无担保声明**：本项目及附带驱动、脚本与打包产物均按 **“现状（AS IS）”** 免费开源提供，不附带任何明示或暗示的担保（包括但不限于适销性、特定用途适用性及不侵权担保）。在任何情况下，作者与贡献者均不对因使用或无法使用本项目而导致的任何直接、间接、偶然或连带损失（包括硬件损坏、保修失效、数据丢失或业务中断）承担任何责任。
> 4. **风险自担**：下载、编译、安装或运行本项目即表示您已充分理解上述风险，并同意自行承担全部后果。
