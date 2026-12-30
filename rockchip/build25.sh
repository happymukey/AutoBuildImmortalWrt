#!/bin/bash
# Log file for debugging
source shell/apk-custom-packages.sh
echo "第三方APK软件包: $CUSTOM_PACKAGES"
LOGFILE="/tmp/uci-defaults-log.txt"
echo "Starting 99-custom.sh at $(date)" >> $LOGFILE
# yml 传入的路由器型号 PROFILE
echo "Building for profile: $PROFILE"
# yml 传入的固件大小 ROOTFS_PARTSIZE
echo "Building for ROOTFS_PARTSIZE: $ROOTFS_PARTSIZE"

echo "Create pppoe-settings"
mkdir -p  /home/build/immortalwrt/files/etc/config

# 创建pppoe配置文件 yml传入环境变量ENABLE_PPPOE等 写入配置文件 供99-custom.sh读取
cat << EOF > /home/build/immortalwrt/files/etc/config/pppoe-settings
enable_pppoe=${ENABLE_PPPOE}
pppoe_account=${PPPOE_ACCOUNT}
pppoe_password=${PPPOE_PASSWORD}
EOF

echo "cat pppoe-settings"
cat /home/build/immortalwrt/files/etc/config/pppoe-settings

if [ -z "$CUSTOM_PACKAGES" ]; then
  echo "⚪️ 未选择 任何第三方软件包"
else
  # ============= 同步第三方插件库==============
  # 同步第三方软件仓库run/apk
  echo "🔄 正在同步第三方软件仓库 Cloning run file repo..."
  rm -rf /tmp/store-apk-repo
  CLONE_OK=0
  for attempt in 1 2 3; do
    if git clone --depth=1 https://github.com/wukongdaily/apk.git /tmp/store-apk-repo; then
      CLONE_OK=1
      break
    fi
    echo "⚠️ 克隆失败 (第 ${attempt}/3 次)，3 秒后重试..."
    rm -rf /tmp/store-apk-repo
    sleep 3
  done
  if [ "$CLONE_OK" -ne 1 ]; then
    echo "❌ 无法克隆第三方软件仓库 wukongdaily/apk"
    exit 1
  fi

  # 拷贝 run/arm64 下所有 run 文件和apk文件 到 extra-packages 目录
  mkdir -p /home/build/immortalwrt/extra-packages
  cp -r /tmp/store-apk-repo/run/arm64/* /home/build/immortalwrt/extra-packages/

  echo "✅ Run files copied to extra-packages:"
  # 解压并拷贝apk到packages目录
  sh shell/apk-prepare-packages.sh
  ls -lah /home/build/immortalwrt/packages/
fi

# 输出调试信息
echo "$(date '+%Y-%m-%d %H:%M:%S') - 开始构建固件..."
echo "查看repositories信息——————"
cat repositories
# 定义所需安装的包列表 下列插件你都可以自行删减
PACKAGES=""
PACKAGES="$PACKAGES curl"
PACKAGES="$PACKAGES openssh-sftp-server"
PACKAGES="$PACKAGES luci-i18n-diskman-zh-cn"
PACKAGES="$PACKAGES luci-i18n-package-manager-zh-cn"
PACKAGES="$PACKAGES luci-i18n-firewall-zh-cn"
PACKAGES="$PACKAGES luci-theme-argon"
PACKAGES="$PACKAGES luci-app-argon-config"
PACKAGES="$PACKAGES luci-i18n-argon-config-zh-cn"
PACKAGES="$PACKAGES luci-i18n-ttyd-zh-cn"
# 判断是否需要编译 Docker 插件
if [ "$INCLUDE_DOCKER" = "yes" ]; then
    PACKAGES="$PACKAGES luci-i18n-dockerman-zh-cn"
    echo "Adding package: luci-i18n-dockerman-zh-cn"
fi
# 文件管理器
PACKAGES="$PACKAGES luci-i18n-filemanager-zh-cn"
# ======== shell/custom-packages.sh =======
# 合并imm仓库以外的第三方插件
PACKAGES="$PACKAGES $CUSTOM_PACKAGES"
# friendly 分支：严格排除 cpufreq 等超频/限频工具，硬件参数完全由官方 rkbin + DTB 决定
PACKAGES="$PACKAGES -cpufreq -luci-app-cpufreq -luci-i18n-cpufreq-zh-cn"

# 构建镜像
echo "$(date '+%Y-%m-%d %H:%M:%S') - Building image with the following packages:"
echo "$PACKAGES"

# 若构建openclash 则添加内核（Mihomo Smart）
if echo "$PACKAGES" | grep -q "luci-app-openclash"; then
    echo "✅ 已选择 luci-app-openclash，添加 OpenClash Mihomo Smart core"
    mkdir -p files/etc/openclash/core
    # Download Mihomo Smart clash_meta
    SMART_URL="https://raw.githubusercontent.com/vernesong/OpenClash/core/master/smart/clash-linux-arm64.tar.gz"
    curl -fsSL --retry 5 --retry-delay 3 "$SMART_URL" | tar xOvz > files/etc/openclash/core/clash_meta
    chmod +x files/etc/openclash/core/clash_meta
    # Download GeoIP and GeoSite
    curl -fsSL --retry 5 --retry-delay 3 "https://github.com/Loyalsoldier/v2ray-rules-dat/releases/latest/download/geoip.dat" -o files/etc/openclash/GeoIP.dat
    curl -fsSL --retry 5 --retry-delay 3 "https://github.com/Loyalsoldier/v2ray-rules-dat/releases/latest/download/geosite.dat" -o files/etc/openclash/GeoSite.dat
    # Download latest openclash Client
    URL="$(curl -fsSL --retry 5 --retry-delay 3 https://api.github.com/repos/vernesong/OpenClash/releases/latest \
      | grep "browser_download_url.*apk" \
      | head -n1 \
      | cut -d '"' -f 4)"
    if [ -z "$URL" ]; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') - Error: Failed to resolve latest OpenClash apk URL!"
        exit 1
    fi
    echo "OpenClash latest apk: $URL"
    curl -fsSL --retry 5 --retry-delay 3 "$URL" -o "/home/build/immortalwrt/packages/$(basename "$URL")"
else
    echo "⚪️ 未选择 luci-app-openclash"
fi

if echo "$PACKAGES" | grep -q "luci-app-ssr-plus"; then
    echo "✅ 已选择 luci-app-ssr-plus，添加 mihomo core"
    mkdir -p files/usr/bin
    # Download mihomo
    MIHOMO_URL="https://github.com/MetaCubeX/mihomo/releases/download/v1.19.24/mihomo-linux-arm64-v1.19.24.gz"
    mkdir -p files/usr/bin
    wget -qO- "$MIHOMO_URL" | gzip -dc > files/usr/bin/mihomo
    chmod +x files/usr/bin/mihomo
    echo "✅ 已下载 mihomo core"
    ls -lah files/usr/bin
else
    echo "⚪️ 未选择 luci-app-ssr-plus"
fi


if [ "$PROFILE" = "friendlyarm_nanopi-r3s" ] && [ "${USE_R3S_OFFICIAL_RKBIN:-false}" = "true" ]; then
    CUSTOM_UBOOT="/home/build/immortalwrt/custom-uboot/nanopi-r3s-rk3566-u-boot-rockchip.bin"
    if [ ! -f "$CUSTOM_UBOOT" ]; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') - Error: Custom U-Boot not found at $CUSTOM_UBOOT"
        exit 1
    fi
    mapfile -t TARGET_UBOOTS < <(find /home/build/immortalwrt/staging_dir -maxdepth 4 -type f -name 'nanopi-r3s-rk3566-u-boot-rockchip.bin')
    if [ "${#TARGET_UBOOTS[@]}" -ne 1 ]; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') - Error: Expected exactly 1 nanopi-r3s-rk3566-u-boot-rockchip.bin in staging_dir, found ${#TARGET_UBOOTS[@]}"
        printf '  %s\n' "${TARGET_UBOOTS[@]}"
        exit 1
    fi
    TARGET_UBOOT="${TARGET_UBOOTS[0]}"
    echo "🔧 发现目标 U-Boot: $TARGET_UBOOT"
    echo "   原 SHA256: $(sha256sum "$TARGET_UBOOT" | awk '{print $1}')"
    cp -f "$CUSTOM_UBOOT" "$TARGET_UBOOT"
    echo "   新 SHA256: $(sha256sum "$TARGET_UBOOT" | awk '{print $1}')"
    echo "✅ 已注入友善官方 rkbin 重编的 NanoPi R3S U-Boot"
fi

if [ "$PROFILE" = "friendlyarm_nanopi-r3s" ] && [ "${USE_R3S_OFFICIAL_VOLTAGES_DTB:-true}" = "true" ]; then
    DTB_PATCHER="/home/build/immortalwrt/rockchip/patch-r3s-official-voltages-dtb.py"
    if [ ! -f "$DTB_PATCHER" ]; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') - Error: Official voltages DTB patcher not found at $DTB_PATCHER"
        exit 1
    fi
    if ! command -v python3 >/dev/null 2>&1; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') - Error: python3 is required for USE_R3S_OFFICIAL_VOLTAGES_DTB"
        exit 1
    fi
    mapfile -t TARGET_DTBS < <(find /home/build/immortalwrt/build_dir /home/build/immortalwrt/staging_dir -type f -name '*rk3566-nanopi-r3s*.dtb' 2>/dev/null)
    mapfile -t TARGET_KFIT < <(find /home/build/immortalwrt/build_dir /home/build/immortalwrt/staging_dir -type f -name '*friendlyarm_nanopi-r3s*kernel.bin' 2>/dev/null)
    if [ "${#TARGET_DTBS[@]}" -eq 0 ] && [ "${#TARGET_KFIT[@]}" -eq 0 ]; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') - Error: No NanoPi R3S DTB or kernel FIT image found to patch"
        exit 1
    fi
    for dtb_file in "${TARGET_DTBS[@]}"; do
        echo "🔧 对齐友善官方 L0 OPP + vdd_logic=950mV DTB: $dtb_file"
        python3 "$DTB_PATCHER" patch-dtb "$dtb_file" || exit 1
    done
    for kfit_file in "${TARGET_KFIT[@]}"; do
        echo "🔧 对齐友善官方 L0 OPP + vdd_logic=950mV FIT 内核镜像: $kfit_file"
        python3 "$DTB_PATCHER" patch-fit "$kfit_file" || exit 1
    done
    echo "✅ 已完成 NanoPi R3S 官方 L0 CPU 电压表 (删 1992MHz) 与 vdd_logic=950mV DTB/FIT 修补"
fi

make image PROFILE=$PROFILE PACKAGES="$PACKAGES" FILES="/home/build/immortalwrt/files" ROOTFS_PARTSIZE=$ROOTFS_PARTSIZE

if [ $? -ne 0 ]; then
    echo "$(date '+%Y-%m-%d %H:%M:%S') - Error: Build failed!"
    exit 1
fi

if [ "$PROFILE" = "friendlyarm_nanopi-r3s" ] && [ "${USE_R3S_OFFICIAL_RKBIN:-false}" = "true" ]; then
    UBOOT_BYTES=$(stat -c%s "$CUSTOM_UBOOT")
    EXPECTED_SHA=$(sha256sum "$CUSTOM_UBOOT" | awk '{print $1}')
    shopt -s nullglob
    R3S_IMAGES=(/home/build/immortalwrt/bin/targets/rockchip/armv8/*friendlyarm_nanopi-r3s*sysupgrade.img.gz)
    shopt -u nullglob
    if [ "${#R3S_IMAGES[@]}" -eq 0 ]; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') - Error: No NanoPi R3S sysupgrade.img.gz image found for U-Boot verification!"
        exit 1
    fi
    for img in "${R3S_IMAGES[@]}"; do
        ACTUAL_SHA=$((gzip -dc "$img" || true) | tail -c +32769 | head -c "$UBOOT_BYTES" | sha256sum | awk '{print $1}')
        if [ "$ACTUAL_SHA" != "$EXPECTED_SHA" ]; then
            echo "$(date '+%Y-%m-%d %H:%M:%S') - Error: U-Boot verification failed for $img"
            echo "   Expected: $EXPECTED_SHA"
            echo "   Actual  : $ACTUAL_SHA"
            exit 1
        fi
        echo "✅ 已校验镜像引导区 U-Boot SHA256 匹配: $(basename "$img") ($ACTUAL_SHA)"
    done
fi

if [ "$PROFILE" = "friendlyarm_nanopi-r3s" ] && [ "${USE_R3S_OFFICIAL_VOLTAGES_DTB:-true}" = "true" ]; then
    shopt -s nullglob
    R3S_DTB_IMAGES=(/home/build/immortalwrt/bin/targets/rockchip/armv8/*friendlyarm_nanopi-r3s*sysupgrade.img.gz)
    shopt -u nullglob
    if [ "${#R3S_DTB_IMAGES[@]}" -eq 0 ]; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') - Error: No NanoPi R3S sysupgrade.img.gz image found for DTB verification!"
        exit 1
    fi
    for img in "${R3S_DTB_IMAGES[@]}"; do
        python3 /home/build/immortalwrt/rockchip/patch-r3s-official-voltages-dtb.py verify "$img" || exit 1
        echo "✅ 已校验镜像 FIT/DTB 官方 L0 + vdd_logic=950mV 生效: $(basename "$img")"
    done
fi

# Hard assertion: zero cpufreq / overclock tools in final firmware manifest
shopt -s nullglob
MANIFESTS=(/home/build/immortalwrt/bin/targets/rockchip/armv8/*"${PROFILE}"*.manifest)
if [ "${#MANIFESTS[@]}" -eq 0 ]; then
    MANIFESTS=(/home/build/immortalwrt/bin/targets/rockchip/armv8/*.manifest)
fi
shopt -u nullglob
if [ "${#MANIFESTS[@]}" -eq 0 ]; then
    echo "$(date '+%Y-%m-%d %H:%M:%S') - Error: No build manifest found for cpufreq assertion!"
    exit 1
fi
for mf in "${MANIFESTS[@]}"; do
    if grep -E '^(cpufreq|luci-app-cpufreq|luci-i18n-cpufreq)\b' "$mf"; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') - Error: Forbidden cpufreq package found in $(basename "$mf")!"
        exit 1
    fi
    echo "✅ 已校验 manifest 无 cpufreq/超频工具: $(basename "$mf")"
done

echo "$(date '+%Y-%m-%d %H:%M:%S') - Build completed successfully."
