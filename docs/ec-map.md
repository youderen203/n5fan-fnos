# 铭凡 N5 / N5 Pro（F8NAA / ITE IT5571 EC）寄存器与接口映射

> 依据开源社区驱动 [`ltdstudio/minisforum-n5-it5571`](https://github.com/ltdstudio/minisforum-n5-it5571)（GPL-2.0-only，基于 F8NAA EC V0.14 逆向并在 N5 / F8NAA / BIOS 1.04 实机验证）整理。

## 1. 主板与 DMI 识别

| 型号 | `product_name` | `board_name` | 上游验证状态 | 默认写权限 |
|---|---|---|---|---|
| Minisforum N5 | `N5` | `F8NAA` | 已实机验证 | 开放 PWM 写入 |
| Minisforum N5 Pro | `N5 PRO` | `F8NAA` | 实验性（同 F8NAA / IT5571） | 默认只读；需用户显式开启 `experimental_write=1` |
| Minisforum N5 Air | `N5A` / `N5 AIR` | `F8NAB` | 实验性 | 默认只读；需用户显式开启 `experimental_write=1` |

- Super I/O 芯片 ID：`0x2E/0x2F` 进配置模式（写 `0x87, 0x87`），读 `0x20/0x21` 为 **`0x5571`**（ITE IT5571），退出写 `0xAA`。
- 逻辑设备：`LDN 0x11` = PMC1（默认 `0x62/0x66`），`LDN 0x12` = PMC2（默认 `0x68/0x6C`）。

## 2. 主机 I/O 接口

| 接口 | Data 端口 | Command/Status 端口 | 说明 |
|---|---:|---:|---|
| PMC1 (ACPI EC) | `0x62` | `0x66` | 命令 `0x80` 读取 EC RAM 温度字节（IBF=bit1, OBF=bit0） |
| PMC2 (OEM 通道) | `0x68` | `0x6C` | 顶层命令 `0xD5` 两阶段事务读写风扇 RPM / PWM / 自动切换 |

## 3. 风扇通道协议（PMC2 命令族 `0xD5`）

| 逻辑区 | hwmon 节点 | 硬件 PWM / TACH | PWM 写入子命令 | 切手动动作 | 切 EC 自动动作 | RPM 低/高字节子命令 |
|---|---|---|---|---:|---:|---|
| CPU Fan | `pwm1`, `fan1_input` | DCR1, TACH1 | 阈值 `0x22/24/26/28`（置 `5/10/15/20°C`）+ PWM `0x23/25/27/29`（4 曲线点同值） | `0x20` | `0x21` | `0x18` (L), `0x19` (H) |
| SSD Fan | `pwm2`, `fan2_input` | DCR2, TACH2 | `0x2F` | `0x2D` | `0x2E` | `0x16` (L), `0x17` (H) |
| HDD Fan Group（双 92mm） | `pwm3`, `fan3_input` | DCR3+DCR4, TACH3 | `0x2C`（两颗硬盘仓风扇共用一路） | `0x2A` | `0x2B` | `0x14` (L), `0x15` (H) |
| PCIe Fan（预留口） | `pwm4`, `fan4_input` | DCR5，**无 TACH** | `0x33, 0x35, 0x37, 0x39`（4 曲线点同值） | `0x30` | `0x31` | 无（固定返回 `0` RPM） |

### 3.1 Minisforum N5 Pro（F8NAA / BIOS 1.05 / EC 0.14）实机验证补充（2026-11-22）
- **CPU 自定义曲线温度阈值（`SRAM 0x0860–0x0868`）**：
  - `0x0860` 为自定义曲线使能位（`0x20` 置 `1`，`0x21` 清 `0` 交还 EC 内置转速表）。
  - `0x0861–0x0864` 为 `T1–T4` 温度阈值，N5 Pro BIOS 1.05 默认初始化为 **`55, 70, 80, 90°C`**（`0x37, 0x46, 0x50, 0x5A`），`0x0865–0x0868` 为 `P1–P4` PWM。
  - 若仅写 `0x23/25/27/29`（`P1–P4`）而不下调 `0x22/24/26/28`（`T1–T4`），当 CPU 温度低于 `55°C` 时 EC 会强制输出 `DCR1 = 0`（`0 RPM`）。同步写入 `0x22/24/26/28 = {5, 10, 15, 20}` 后，实测 48°C 下 `pwm=240` → `4845 RPM`、`pwm=120` → `2736 RPM`，响应稳定时间 2–3 秒。
- **SSD 风扇（`DCR2 / TACH2`）**：实测 `20% → 1722 RPM` 至 `100% → 4845 RPM` 线性单调，响应时间 2–3 秒。
- **HDD 双 92mm 风扇（`DCR3+DCR4 / TACH3`）**：实测 `DCR3/DCR4` 分步更新（最多错开 ~2–3s）且 EC 固件 `TACH3` 缓存按 **~4–5 秒离散窗口**刷新；从自动 1200 RPM 拉至 100% 在第 9 秒跃升并稳定于 `~3580 RPM`，降至 50% 在第 5 秒稳定于 `~2085 RPM`。因此自检引擎对 HDD 通道采用首档 11 秒、后续 7 秒的稳定等待。

- 16 位 RPM 组合：`RPM = (high << 8) | low`，采用 `high-low-high` 三次一致性采样防止固件刷新撕裂。
- `pwmN` 范围：`0–255`（0%–100%）。
- `pwmN_enable` 语义（`minisforum_n5_it5571` hwmon ABI）：
  - `0`：全速故障保护（写入 255）
  - `1`：用户态手动控制（进入手动模式瞬间驱动自动先置 255 保底）
  - `2`：恢复主板 EC/BIOS 自动策略（卸载模块或停止守护进程时自动恢复）

## 4. EC 温度寄存器（PMC1 `0x80` 读 EC RAM）

| hwmon 节点 | 标签 | EC RAM 偏移 | 说明 |
|---|---|---:|---|
| `temp1_input` | `CPU Temp` | `0x09` | EC 侧 CPU 温度（有符号字节 × 1000 m℃；推荐主控优先使用内核 `k10temp`） |
| `temp2_input` | `System Temp` | `0x04` | 系统温度 |
| `temp3_input` | `Board Temp` | `0x05` | 主板/辅助区温度 |
| `temp4_input` | `Ambient Temp` | `0x06` | 机箱进风/环境温度 |

注：EC 返回 `0x00` 或 `0xFF` 视为无效数据（`-ENODATA`）。

## 5. 本项目安全策略

1. **双后端架构**：
   - **后端 A（首选）**：`minisforum_n5_it5571` 内核模块（附 Linux < 6.11 `platform_driver.remove` 兼容补丁，兼容 fnOS 6.6 / 6.12 / 6.18+ 内核）。
   - **后端 B（零编译降级）**：仅当内核模块未加载且 DMI 匹配 `F8NAA`/`F8NAB` 且 `0x2E/0x2F` 校验芯片 ID 为 `0x5571` 时，可通过 `/dev/port` 走同一套 PMC2 `0xD5` 协议（含文件锁串行化）。
2. **N5 Pro 实验性写保护**：首次安装默认只读监控 + `ec_auto` 模式；确认温度和 3 路转速正常后，由管理员在飞牛应用页面显式开启调速写入。
3. **无条件恢复 EC 自动**：守护进程正常退出、收到信号、异常崩溃、应用停止/卸载，或独立看门狗检测心跳超时 > 15s，均执行 `n5fan-restore` 交还 EC 自动控制。
