# Third-Party Notices & Acknowledgements / 第三方开源引用与致谢

本项目（`n5fan-fnos`）遵循 **GNU General Public License v2.0 only (`GPL-2.0-only`)** 开源（见根目录 [LICENSE](LICENSE)）。  
项目能够顺利在铭凡 Minisforum N5 / N5 Pro（fnOS）上落地，离不开以下开源项目、文档与社区研究者的工作，特此明确引用与致谢：

---

## 1. 核心硬件驱动与 EC 协议逆向（直接衍生）

### `ltdstudio/minisforum-n5-it5571`
- **仓库地址**：https://github.com/ltdstudio/minisforum-n5-it5571
- **作者**：`ltdstudio` (`Edmond_L`)
- **许可证**：GNU General Public License v2.0 only (`GPL-2.0-only`)
- **引用与使用范围**：
  1. 本项目在 `n5fan/app/kmod/minisforum_n5_it5571.c` 中直接集成并衍生了该项目的 Linux `hwmon` 内核驱动源码，随包完整保留上游 `LICENSE` 与 `DISCLAIMER.md`，并在源码顶部注释及 `n5fan/app/kmod/NOTICE.md` 中按 GPL-2.0 第 2(a) 条标明了全部修改日期与修改内容（Linux `< 6.11` 兼容封装及 N5 Pro BIOS 1.05 CPU `T1–T4` 阈值 `0x22/24/26/28` 修复）。
  2. 本项目的零编译 `/dev/port` 直通降级后端（`n5fan/app/server/hal/backend_devport.py`）与寄存器映射文档（`docs/ec-map.md`、`n5fan/app/data/ec_map.json`）均基于该项目的 IT5571 PMC1 (`0x62/0x66`) / PMC2 (`0x68/0x6C`, cmd `0xD5`) 逆向研究成果实现。

---

## 2. 飞牛 fnOS 应用开发规范与打包工具

### 飞牛私有云 fnOS Developer SDK / `fnpack`
- **官方文档**：https://developer.fnnas.com/docs/cli/fnpack/
- **使用范围**：
  - 应用包目录结构（`manifest`、`config/privilege`、`config/resource`、`cmd/*`、`wizard/*`、`app/ui/config`）、统一网关 Unix 域套接字转发与管理员鉴权头（`X-Trim-Isadmin`）、持久化路径规范（`TRIM_APPDEST` / `TRIM_PKGVAR` / `TRIM_PKGETC`）。
  - 构建脚本 `build.sh` 调用官方 `fnpack` 工具生成 `.fpk` 安装包（本仓库不包含 `fnpack` 二进制文件，构建时请从飞牛开发者官网自行下载对应平台版本）。

---

## 3. 社区硬件探索与运行时外部工具（参考 / 外部调用，未打包分发）

| 项目 / 文档 | 地址 | 许可证 / 性质 | 用途说明 |
|---|---|---|---|
| **Linux Kernel `hwmon` Subsystem** | https://docs.kernel.org/hwmon/ | GPL-2.0 | 标准硬件监控 sysfs ABI（`k10temp`、`amdgpu`、`nvme`、`drivetemp`、`minisforum_n5_it5571`） |
| **`lm-sensors` Issue #400** | https://github.com/lm-sensors/lm-sensors/issues/400 | 社区公开讨论 | ITE IT5571 嵌入式控制器在 Linux 下的社区调研背景参考 |
| **`smartmontools` (`smartctl`)** | https://www.smartmontools.org/ | GPL-2.0+ | 运行时通过子进程调用 `smartctl -n standby` 读取活动机械硬盘温度，确保绝不唤醒休眠硬盘（未随包分发，使用宿主机自带程序） |
| **`hdparm`** | https://sourceforge.net/projects/hdparm/ | BSD-style | 无 `smartctl` 时的可选休眠状态检测回退（未随包分发） |
| **NVIDIA System Management Interface (`nvidia-smi`)** | https://developer.nvidia.com/ | 专有驱动工具 | 若用户加装 NVIDIA 独显时的可选 PCIe 温度读取（未随包分发） |
| **Ubuntu Docker 官方基础镜像 (`ubuntu:26.04`)** | https://hub.docker.com/_/ubuntu | 开源发行版镜像 | 仅在 `n5fan/app/kmod/Dockerfile.n5fan-build` 中作为宿主机缺少 `gcc` 时的可选本地多版本 GCC 编译容器基底 |

---

## 4. 免责声明 / Disclaimer

- 本项目为社区独立开发的开源工具，**与 Minisforum（铭凡 / 深圳美高电子设备有限公司）及飞牛私有云（fnOS）官方均无隶属关系，未获官方认可或担保**。
- 涉及 EC/PWM 硬件写入操作均伴随一定风险，请务必遵循默认只读核对 → 显式开启调速写入的安全流程，详阅 `n5fan/app/kmod/DISCLAIMER.md`。
