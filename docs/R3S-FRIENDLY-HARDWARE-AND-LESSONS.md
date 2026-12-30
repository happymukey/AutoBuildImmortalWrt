# NanoPi R3S `friendly` 分支：官方硬件参数对齐与全流程踩坑复盘

> **分支目标**：在 `AutoBuildImmortalWrt` 下建立独立的 `friendly` 分支（基于 `dev` @ `e15eb1f`，不改动 `dev` / `master`），使用 **ImmortalWrt 25.12.x (ImageBuilder)** 构建，**严格对齐友善官方（FriendlyElec）NanoPi R3S 硬件参数**，**完全移除 `cpufreq` / `luci-app-cpufreq` 等超频/限频工具**，保留同体系 `sysupgrade -n -p` 在线安全升级能力。

---

## 1. 硬件根因分析与官方 vs 主线参数严格对照表

对比来源：
- 官方内核树：`friendlyarm/kernel-rockchip@nanopi6-v6.1.y`（`rk3566.dtsi`、`rk356x.dtsi`、`rk3568-nanopi5-common.dtsi`、`nanopi6_linux_defconfig`）
- 官方引导固件：`friendlyarm/rkbin@nanopi_r3`（`e5a15adec85c42000ffacf2df3ab1572cb8fbc25`）
- 现网 ImmortalWrt `25.12.2` 内核 FIT 实测 DTB（`kernel.img.orig`）

| 硬件项 | 友善官方 FriendlyWrt `25.12` (BSP `6.1`) | 主线 ImmortalWrt `25.12.2` (Kernel `6.12`) | `friendly` 分支严格对齐策略 |
| :--- | :--- | :--- | :--- |
| **LPDDR4X / TPL** | `rk3566_ddr_1056MHz_v1.21.bin` (`lpddr4x_params freq_0 = <1056>`) | 社区通用 TPL（曾引发 DRAM 位翻转与 `futex_wait_queue` 死锁） | 启用 `build-r3s-official-uboot.sh` 重编 U-Boot `2025.10`，注入官方 **`1056 MHz` v1.21 TPL**（严格官方频率，不做 780 MHz 降频魔改） |
| **ATF / BL31** | `rk3568_bl31_v1.44.elf` | 社区旧版 BL31 | 同上，SHA-256 锁定并注入官方 **`v1.44`** |
| **CPU `opp-1992000000`** | **无**（RK3568 专属超频档位） | **误留** `1992 MHz @ 1150 mV` | **从 DTB 彻底删除**（不靠用户态限频遮盖） |
| **CPU `opp-1800000000`** | L0: **`1150 mV`** | `1050 mV`（偏低 100 mV，实测压测翻转） | DTB 补丁提至官方 L0 **`1150 mV`** |
| **CPU `opp-1608000000`** | L0: **`1100 mV`** | `975 mV`（偏低 125 mV） | DTB 补丁提至官方 L0 **`1100 mV`** |
| **CPU `opp-1416000000`** | L0: **`1025 mV`** | `900 mV`（偏低 125 mV） | DTB 补丁提至官方 L0 **`1025 mV`** |
| **CPU `408–1104 MHz`** | `850–900 mV` (L0) | `900 mV` | 保持 `900 mV`（均 ≥ 官方 L0） |
| **PMIC `vdd_logic` (`RK809 DCDC_REG1`)** | `500–1350 mV`，`mbist-vmin=<825 900 950>` + `rockchip-dmc`/`pvtm` 动态稳压 | `500–1350 mV`，**无 `rockchip-dmc`/`pvtm` 驱动** | 锁定 **`min=max=950 mV`**（对齐官方 `mbist-vmin` 最高安全底压，强制主线内核开机执行 `apply_uV`） |
| **PMIC `vdd_cpu` (`tcs4525@1c`)** | `712.5–1390 mV`, ramp `2300` | `800–1150 mV`, ramp `2300` | 保留主线安全上限 `1150 mV` + ramp `2300`（完全覆盖官方 L0 最高 `1150 mV`） |
| **温控阈值 (`thermal-zones`)** | `75 / 85 / 115 °C` | `70 / 75 / 95 °C` | 保留主线更保守的温控保护 |
| **CPU 调频策略** | `CONFIG_CPU_FREQ_DEFAULT_GOV_CONSERVATIVE=y` | 默认 `schedutil` + 自带 `luci-app-cpufreq` | **彻底移除 `cpufreq` / `luci-app-cpufreq` / 中文包**；新增轻量 `init.d/r3s-official-hw`（不碰频点上限，若内核支持则切换 `conservative` 并写诊断日志） |
| **OpenClash 内核** | Mihomo Smart 内核 | `build25.sh` 原拉取普通 `meta` 内核 | 改为 `smart/clash-linux-arm64.tar.gz` 并加 `curl --retry 5` |

---

## 2. 历史踩坑全面复盘与工程防呆

### A. 云端 GitHub Actions（`AutoBuildFriendlyWrt` & `AutoBuildImmortalWrt`）
1. **6 小时源码编译超时**：源码全量编 FriendlyWrt 时，`tools/llvm-bpf` 单独耗时 **>3h10m**，Ruby `YJIT` 拉起 `rust/host`（`rustc-1.94.0`）再耗 **~1h+**。
   - **修复**：回到 `AutoBuildImmortalWrt` 的 **ImageBuilder + 精准重编 U-Boot + 二进制 FIT/DTB 补丁**路线，整次构建仅 **~3–5 分钟**。
2. **私有仓库月度 2,000 分钟额度拦截**（`Run 52715125772` `prepare_release` `steps: []` 报 billing/spending limit 错误）。
   - **修复**：`AutoBuildImmortalWrt` 为 **`public`** 仓库（零硬编码密钥/密码，Actions 免费不计分钟数）。切记：**公开仓库手动触发时不要填写真实 PPPoE 账号密码**。
3. **非默认分支 `workflow_dispatch` 不可用**：GitHub 要求同名 workflow 文件存在于默认分支 `master`。
   - **修复**：直接复用 `master` 已注册的 `.github/workflows/build-rockchip-25.12.x.yml`，在 `friendly` 分支将 Release tag 独立为 `Friendly-ImmortalWrt-R3S`，避免覆盖 `dev`/`master` 的 `Autobuild` tag。
4. **`apk` 冲突 / 脏 `go-mod-cache` / 默认混入 `cpufreq`**：
   - **修复**：ImageBuilder 使用上游一致的官方软件源；在 `imm25.config` 关闭全部 5 项 `cpufreq` 配置，并在 `build25.sh` 的 `PACKAGES` 中显式排除 `-cpufreq -luci-app-cpufreq -luci-i18n-cpufreq-zh-cn`，构建完成后硬校验 `*.manifest`。
5. **瞬态网络断流与静默漏补丁**：
   - **修复**：对 `git clone wukongdaily/apk`、Mihomo Smart、GeoIP/GeoSite、OpenClash APK 增加重试；构建后在最终 `.img.gz` 上执行**三重硬断言**：
     1. 第 64 扇区 U-Boot SHA-256 校验；
     2. `patch-r3s-official-voltages-dtb.py verify "$img"`（确认 `1992MHz` 已删、L0 电压与 `vdd_logic=950mV` 及 FIT hash 全部生效）；
     3. `*.manifest` 零 `cpufreq` 校验。

### B. 本地 Mac 编译与下载
1. **Apple Silicon Rosetta `x86_64` 编译耗时失控**（跑了 ~17.5h 仍未完成且多次退回 `-j1` 串行竞争）。
   - **决策**：彻底放弃本地全量源码编译，全部交由 GitHub Actions ImageBuilder（~3–5 分钟）。
2. **macOS 系统 LibreSSL 3.3.6 `bad decrypt` + `gh release download` 无断点续传**（连续 2 次 `unexpected EOF`）。
   - **修复**：下载大镜像统一用支持 Range 的 `curl -fL -C - --http1.1` 并做 SHA-256 + `gzip -t` 校验。
3. **macOS TCC 限制 `osascript` 提权助手**：无法读取 `~/Downloads`，也无法打开 `/dev/rdiskX`。
   - **决策**：写 TF 卡仅作救砖备选（直接用系统「终端」`sudo` 或 BalenaEtcher）；日常同体系升级直接用在线 `sysupgrade -n -p`。

### C. 刷机与配置迁移
1. **跨生态分区不兼容 & TF 引导失败**：FriendlyWrt 采用 Rockchip 10 分区 GPT（`uboot`..`userdata`+`opt`），无法从 ImmortalWrt 在线 `sysupgrade`，且实测本机 TF 卡未能成功引导。
   - **优势**：`friendly` 分支保持 ImmortalWrt 2 分区标准布局，可直接通过 **`sysupgrade -n -p`** 在线刷写并同步重写第 64 扇区 U-Boot（**必须带 `-p`**，否则分区表未变时 `platform.sh` 会跳过更新 U-Boot！）。
2. **配置恢复禁忌**：切勿把旧备份里的 `/etc/apk/world`、`/etc/config/cpufreq`、`/etc/init.d/cpufreq` 或 `/etc/rc.d/S*cpufreq` 恢复到 `friendly` 分支固件中。

---

## 3. 刷机后必做验收清单

```sh
# 1. 验证官方 U-Boot 已写入 eMMC 第 64 扇区
# (对照 Release 中的 u-boot-rockchip.bin SHA256)

# 2. 验证 CPU 频点与调频策略（无 1992000，无 cpufreq 包）
cat /sys/devices/system/cpu/cpufreq/policy0/scaling_available_frequencies
cat /sys/devices/system/cpu/cpufreq/policy0/scaling_governor
apk list -I cpufreq luci-app-cpufreq 2>/dev/null || echo "NO_CPUFREQ_OK"
cat /tmp/r3s-official-hw.log

# 3. 验证 vdd_logic 实测电压为 950000 uV (950 mV)
for d in /sys/class/regulator/regulator.*; do
  [ "$(cat "$d/name" 2>/dev/null)" = "vdd_logic" ] && echo "vdd_logic=$(cat "$d/microvolts") uV"
done

# 4. 压测确认稳压生效（无位翻转 / 无 futex 死锁）
```
