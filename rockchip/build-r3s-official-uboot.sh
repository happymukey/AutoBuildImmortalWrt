#!/bin/bash
set -euo pipefail

# Build mainline U-Boot 2025.10 for FriendlyElec NanoPi R3S (RK3566)
# using FriendlyElec's official rkbin DDR TPL & BL31 blobs (branch: nanopi_r3).

OUT_FILE="${1:-./custom-uboot/nanopi-r3s-rk3566-u-boot-rockchip.bin}"
DDR_FREQ="${2:-${R3S_DDR_FREQ:-1056}}"

case "${DDR_FREQ}" in
  1056|920|780|630|528)
    ;;
  *)
    echo "ERROR: Unsupported R3S_DDR_FREQ='${DDR_FREQ}'. Allowed: 1056, 920, 780, 630, 528." >&2
    exit 1
    ;;
esac

OUT_DIR="$(dirname "$OUT_FILE")"
mkdir -p "$OUT_DIR"
OUT_FILE="$(cd "$OUT_DIR" && pwd)/$(basename "$OUT_FILE")"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PATCH_DIR="${SCRIPT_DIR}/patches/uboot-r3s"

# Pinned upstream versions and SHA-256 checksums
UBOOT_VERSION="2025.10"
UBOOT_TARBALL="u-boot-${UBOOT_VERSION}.tar.bz2"
UBOOT_SHA256="b4f032848e56cc8f213ad59f9132c084dbbb632bc29176d024e58220e0efdf4a"
UBOOT_URLS=(
  "https://mirror.cyberbits.eu/u-boot/${UBOOT_TARBALL}"
  "https://ftp.denx.de/pub/u-boot/${UBOOT_TARBALL}"
)

# FriendlyElec friendlyarm/rkbin branch: nanopi_r3
RKBIN_COMMIT="e5a15adec85c42000ffacf2df3ab1572cb8fbc25"
RKBIN_BASE_URL="https://raw.githubusercontent.com/friendlyarm/rkbin/${RKBIN_COMMIT}/bin/rk35"

TPL_NAME="rk3566_ddr_1056MHz_v1.21.bin"
TPL_SHA256="8c9bf50c0d9220fecd13de06e0b69119c4e10efff83b061e3f09995995ffc8b6"

BL31_NAME="rk3568_bl31_v1.44.elf"
BL31_SHA256="65110f822fdbdd0163ce2dabc60591e7a8a0ffbc9471780e29eef0062f9ed7b6"

DDRBIN_TOOL_URL="https://raw.githubusercontent.com/friendlyarm/rkbin/${RKBIN_COMMIT}/tools/ddrbin_tool"
DDRBIN_TOOL_SHA256="e5eb9c104aeacc7a586976b40a6edb5cb884976a9cbe21392629a40b0d05eef7"

WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT

TARBALL_PATH="${WORK_DIR}/${UBOOT_TARBALL}"
TPL_FILE="${WORK_DIR}/${TPL_NAME}"
BL31_FILE="${WORK_DIR}/${BL31_NAME}"
UBOOT_SRC="${WORK_DIR}/u-boot-${UBOOT_VERSION}"

echo "==> Downloading U-Boot ${UBOOT_VERSION}..."
downloaded=0
for url in "${UBOOT_URLS[@]}"; do
  echo "    Trying: ${url}"
  if curl -fsSL --retry 3 --retry-delay 2 -o "${TARBALL_PATH}" "${url}"; then
    downloaded=1
    break
  fi
  echo "    WARN: Failed to download from ${url}"
done
if [ "${downloaded}" -ne 1 ]; then
  echo "ERROR: Could not download ${UBOOT_TARBALL} from any mirror." >&2
  exit 1
fi

echo "==> Verifying SHA-256 for ${UBOOT_TARBALL}..."
echo "${UBOOT_SHA256}  ${TARBALL_PATH}" | sha256sum -c -

echo "==> Downloading FriendlyElec R3S official rkbin (${RKBIN_COMMIT})..."
curl -fsSL --retry 3 --retry-delay 2 -o "${TPL_FILE}" "${RKBIN_BASE_URL}/${TPL_NAME}"
curl -fsSL --retry 3 --retry-delay 2 -o "${BL31_FILE}" "${RKBIN_BASE_URL}/${BL31_NAME}"

echo "==> Verifying SHA-256 for rkbin blobs..."
echo "${TPL_SHA256}  ${TPL_FILE}" | sha256sum -c -
echo "${BL31_SHA256}  ${BL31_FILE}" | sha256sum -c -

if [ "${DDR_FREQ}" != "1056" ]; then
  DDRBIN_TOOL="${WORK_DIR}/ddrbin_tool"
  echo "==> Downloading ddrbin_tool from friendlyarm/rkbin (${RKBIN_COMMIT:0:12})..."
  curl -fsSL --retry 3 --retry-delay 2 -o "${DDRBIN_TOOL}" "${DDRBIN_TOOL_URL}"
  echo "${DDRBIN_TOOL_SHA256}  ${DDRBIN_TOOL}" | sha256sum -c -
  chmod +x "${DDRBIN_TOOL}"

  echo "==> Original TPL DDR parameters:"
  "${DDRBIN_TOOL}" rk3566 -g "${WORK_DIR}/orig_param.txt" "${TPL_FILE}"
  grep -E '^(lp4x_freq|lp4_freq|lp4x_f[1-3]_freq_mhz|lp4_f[1-3]_freq_mhz)=' "${WORK_DIR}/orig_param.txt" || true

  case "${DDR_FREQ}" in
    920)
      F1=""; F2=""; F3=""
      ;;
    780)
      F1="324"; F2="528"; F3="630"
      ;;
    630)
      F1="324"; F2="396"; F3="528"
      ;;
    528)
      F1="324"; F2="396"; F3="396"
      ;;
  esac

  {
    echo "start tag=0x12345678"
    echo "lp4x_freq=${DDR_FREQ}"
    echo "lp4_freq=${DDR_FREQ}"
    if [ -n "${F1}" ]; then
      echo "lp4x_f1_freq_mhz=${F1}"
      echo "lp4x_f2_freq_mhz=${F2}"
      echo "lp4x_f3_freq_mhz=${F3}"
      echo "lp4_f1_freq_mhz=${F1}"
      echo "lp4_f2_freq_mhz=${F2}"
      echo "lp4_f3_freq_mhz=${F3}"
    fi
    echo "end"
  } > "${WORK_DIR}/ddrbin_param.txt"

  echo "==> Applying LPDDR4/4X frequency ${DDR_FREQ} MHz to ${TPL_NAME}..."
  "${DDRBIN_TOOL}" rk3566 "${WORK_DIR}/ddrbin_param.txt" "${TPL_FILE}"

  echo "==> Verifying modified TPL DDR parameters:"
  "${DDRBIN_TOOL}" rk3566 -g "${WORK_DIR}/new_param.txt" "${TPL_FILE}"
  grep -E '^(lp4x_freq|lp4_freq|lp4x_f[1-3]_freq_mhz|lp4_f[1-3]_freq_mhz)=' "${WORK_DIR}/new_param.txt" || true
  if ! grep -q "^lp4x_freq=${DDR_FREQ}$" "${WORK_DIR}/new_param.txt" || ! grep -q "^lp4_freq=${DDR_FREQ}$" "${WORK_DIR}/new_param.txt"; then
    echo "ERROR: ddrbin_tool verification failed — expected lp4x_freq=${DDR_FREQ} and lp4_freq=${DDR_FREQ}" >&2
    exit 1
  fi
fi
TPL_EFF_SHA256="$(sha256sum "${TPL_FILE}" | awk '{print $1}')"

echo "==> Extracting ${UBOOT_TARBALL}..."
tar -xjf "${TARBALL_PATH}" -C "${WORK_DIR}"

if [ -d "${PATCH_DIR}" ]; then
  shopt -s nullglob
  PATCHES=("${PATCH_DIR}"/*.patch)
  shopt -u nullglob
  if [ "${#PATCHES[@]}" -gt 0 ]; then
    echo "==> Applying ${#PATCHES[@]} Rockchip U-Boot patch(es)..."
    for p in "${PATCHES[@]}"; do
      echo "    Applying: $(basename "$p")"
      patch -d "${UBOOT_SRC}" -p1 < "$p"
    done
  fi
fi

echo "==> Configuring nanopi-r3s-rk3566_defconfig..."
make -C "${UBOOT_SRC}" \
  ARCH=arm \
  CROSS_COMPILE=aarch64-linux-gnu- \
  HOSTCFLAGS="-std=gnu11" \
  nanopi-r3s-rk3566_defconfig

echo "==> Building U-Boot with FriendlyElec R3S official TPL/BL31..."
make -C "${UBOOT_SRC}" -j"$(nproc)" \
  ARCH=arm \
  CROSS_COMPILE=aarch64-linux-gnu- \
  HOSTCFLAGS="-std=gnu11" \
  BL31="${BL31_FILE}" \
  ROCKCHIP_TPL="${TPL_FILE}" \
  LOCALVERSION="-ImmortalWrt-R3S-DDR${DDR_FREQ}"

UBOOT_BIN="${UBOOT_SRC}/u-boot-rockchip.bin"

echo "==> Running structural anti-brick checks on u-boot-rockchip.bin..."
if [ ! -f "${UBOOT_BIN}" ]; then
  echo "ERROR: Expected output ${UBOOT_BIN} was not produced." >&2
  exit 1
fi

BIN_SIZE="$(stat -c%s "${UBOOT_BIN}")"
MIN_SIZE=8500000
if [ "${BIN_SIZE}" -lt "${MIN_SIZE}" ]; then
  echo "ERROR: ${UBOOT_BIN} size (${BIN_SIZE} bytes) is smaller than minimum expected (${MIN_SIZE} bytes)." >&2
  exit 1
fi

IDB_MAGIC="$(od -An -tx1 -N4 -j0 "${UBOOT_BIN}" | tr -d ' \n')"
if [ "${IDB_MAGIC}" != "524b4e53" ]; then
  echo "ERROR: Invalid RK356x v2 IDB header magic at offset 0: got 0x${IDB_MAGIC}, expected 0x524b4e53 (RKNS)." >&2
  exit 1
fi

ITB_OFFSET=8355840
ITB_MAGIC="$(od -An -tx1 -N4 -j"${ITB_OFFSET}" "${UBOOT_BIN}" | tr -d ' \n')"
if [ "${ITB_MAGIC}" != "d00dfeed" ]; then
  echo "ERROR: Invalid FIT u-boot.itb magic at offset ${ITB_OFFSET} (0x7f8000): got 0x${ITB_MAGIC}, expected 0xd00dfeed." >&2
  exit 1
fi

cp -f "${UBOOT_BIN}" "${OUT_FILE}"
OUT_SHA256="$(sha256sum "${OUT_FILE}" | awk '{print $1}')"
echo "${OUT_SHA256}  $(basename "${OUT_FILE}")" > "${OUT_FILE}.sha256"

echo "============================================================"
echo "Successfully built NanoPi R3S U-Boot with FriendlyElec rkbin"
echo "  U-Boot : ${UBOOT_VERSION}"
echo "  rkbin  : friendlyarm/rkbin@nanopi_r3 (${RKBIN_COMMIT:0:12})"
echo "  TPL    : ${TPL_NAME} (orig sha256: ${TPL_SHA256})"
echo "  TPL Eff: ${TPL_EFF_SHA256}"
echo "  DDR Frq: ${DDR_FREQ} MHz"
echo "  BL31   : ${BL31_NAME} (sha256: ${BL31_SHA256})"
echo "  Output : ${OUT_FILE}"
echo "  Size   : ${BIN_SIZE} bytes"
echo "  IDB    : 0x${IDB_MAGIC} (RKNS) @ offset 0"
echo "  FIT    : 0x${ITB_MAGIC} @ offset ${ITB_OFFSET} (0x7f8000)"
echo "  SHA256 : ${OUT_SHA256}"
echo "============================================================"
