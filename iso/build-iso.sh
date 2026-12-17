#!/usr/bin/env bash
# Build a bootable Ubuntu Server 24.04 LTS + DSign Player ISO.
#
# Usage:
#   bash iso/build-iso.sh --docker                 # build in Docker (Windows/macOS/Linux)
#   sudo bash iso/build-iso.sh                     # build natively on Ubuntu/Debian
#   bash iso/build-iso.sh --docker --offline       # bundle all .deb packages (no internet needed on player)
#   bash iso/build-iso.sh --docker --unattended    # zero-click install (auto LVM storage + DHCP)
#
# By default the installer pauses only at Network and Storage confirmation,
# then installs Ubuntu Server + DSign automatically and reboots into the player.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

USE_DOCKER=0
IN_CONTAINER=0
OFFLINE=0
UNATTENDED=0
KEEP_WORK=0
OUT_ISO="${SCRIPT_DIR}/out/dsign-ubuntu-24.04-amd64.iso"
OS_USER="dsign-admin"
ADMIN_PASSWORD="admin"
HOSTNAME="dsign"
TIMEZONE="Europe/Moscow"
LOCALE="ru_RU.UTF-8"
WORK_DIR=""

log()  { printf '\033[1;34m[dsign-iso]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[dsign-iso][WARN]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[dsign-iso][ERROR]\033[0m %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --docker) USE_DOCKER=1; shift ;;
    --in-container) IN_CONTAINER=1; shift ;;
    --offline) OFFLINE=1; shift ;;
    --unattended) UNATTENDED=1; shift ;;
    --keep-work) KEEP_WORK=1; shift ;;
    --output) OUT_ISO="$2"; shift 2 ;;
    --os-user|--admin-user) OS_USER="$2"; shift 2 ;;
    --admin-password|--os-password) ADMIN_PASSWORD="$2"; shift 2 ;;
    --hostname) HOSTNAME="$2"; shift 2 ;;
    --timezone) TIMEZONE="$2"; shift 2 ;;
    --locale) LOCALE="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,12p' "$0"
      exit 0
      ;;
    *) die "Unknown option: $1 (see --help)" ;;
  esac
done

# Validate OS username against Subiquity's rules (subiquity/server/controllers/identity.py).
if [[ ! "$OS_USER" =~ ^[a-z_][a-z0-9_-]*$ ]] || [ "${#OS_USER}" -gt 32 ]; then
  die "Invalid OS username '$OS_USER' (must match [a-z_][a-z0-9_-]* and be <= 32 chars)"
fi
case " root admin administrator ubuntu dsign daemon bin sys sync games man lp mail news uucp proxy www-data backup list irc gnats nobody systemd-network systemd-resolve systemd-timesync messagebus polkitd sshd _apt " in
  *" $OS_USER "*) die "OS username '$OS_USER' is reserved by Ubuntu Subiquity (use e.g. dsign-admin)" ;;
esac
if [[ ! "$HOSTNAME" =~ ^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$ ]]; then
  die "Invalid hostname '$HOSTNAME'"
fi
if [ -z "$ADMIN_PASSWORD" ]; then
  die "Password cannot be empty"
fi

# ---------------------------------------------------------------------------
# Docker re-exec (so the ISO can be built from Windows Git Bash or macOS)
# ---------------------------------------------------------------------------
if [ "$USE_DOCKER" -eq 1 ] && [ "$IN_CONTAINER" -eq 0 ]; then
  command -v docker >/dev/null 2>&1 || die "docker not found (install Docker Desktop or run natively on Ubuntu)"
  mkdir -p "$(dirname "$OUT_ISO")"
  OUT_ABS="$(cd "$(dirname "$OUT_ISO")" && pwd)/$(basename "$OUT_ISO")"
  REPO_MOUNT="$REPO_ROOT"
  OUT_MOUNT="$(dirname "$OUT_ABS")"
  if command -v cygpath >/dev/null 2>&1; then
    REPO_MOUNT="$(cygpath -m "$REPO_ROOT")"
    OUT_MOUNT="$(cygpath -m "$OUT_MOUNT")"
  fi
  FORWARD_ARGS=(
    --output "/out/$(basename "$OUT_ABS")"
    --os-user "$OS_USER"
    --admin-password "$ADMIN_PASSWORD"
    --hostname "$HOSTNAME"
    --timezone "$TIMEZONE"
    --locale "$LOCALE"
  )
  [ "$OFFLINE" -eq 1 ] && FORWARD_ARGS+=(--offline)
  [ "$UNATTENDED" -eq 1 ] && FORWARD_ARGS+=(--unattended)
  [ "$KEEP_WORK" -eq 1 ] && FORWARD_ARGS+=(--keep-work)

  log "Building ISO inside ubuntu:24.04 Docker container..."
  docker volume create dsign-iso-cache >/dev/null
  # Prevent Git Bash (MSYS) on Windows from rewriting container paths like /out/... to C:/Program Files/Git/out/...
  export MSYS_NO_PATHCONV=1
  export MSYS2_ARG_CONV_EXCL='*'
  docker run --rm \
    -v "${REPO_MOUNT}:/work:ro" \
    -v "${OUT_MOUNT}:/out" \
    -v "dsign-iso-cache:/cache" \
    ubuntu:24.04 \
    bash -c '
      set -euo pipefail
      export DEBIAN_FRONTEND=noninteractive
      apt-get update -qq
      apt-get install -y -qq --no-install-recommends \
        xorriso curl openssl python3 ca-certificates >/dev/null
      exec bash /work/iso/build-iso.sh --in-container "$@"
    ' -- "${FORWARD_ARGS[@]}"
  exit 0
fi

for tool in xorriso curl openssl python3; do
  command -v "$tool" >/dev/null 2>&1 || die "Missing '$tool'. Run with --docker or install xorriso curl openssl python3."
done
[ -f "${SCRIPT_DIR}/user-data.template" ] || die "iso/user-data.template not found"

cleanup() {
  if [ "$KEEP_WORK" -eq 0 ] && [ -n "$WORK_DIR" ] && [ -d "$WORK_DIR" ]; then
    rm -rf "$WORK_DIR"
  else
    [ -n "$WORK_DIR" ] && log "Work directory kept at: $WORK_DIR"
  fi
}
trap cleanup EXIT

if [ "$IN_CONTAINER" -eq 1 ] && [ -d /cache ]; then
  CACHE_DIR="/cache"
else
  CACHE_DIR="${SCRIPT_DIR}/.cache"
fi
mkdir -p "$CACHE_DIR" "$(dirname "$OUT_ISO")"

# ---------------------------------------------------------------------------
# 1. Resolve and download official Ubuntu Server 24.04 ISO + verify SHA256
# ---------------------------------------------------------------------------
log "Fetching Ubuntu Server 24.04 release metadata..."
SHA256SUMS="$(curl -fsSL https://releases.ubuntu.com/24.04/SHA256SUMS)"
ISO_NAME="$(printf '%s\n' "$SHA256SUMS" | grep -oE 'ubuntu-24\.04\.[0-9]+-live-server-amd64\.iso' | sort -uV | tail -n 1)"
[ -n "$ISO_NAME" ] || die "Could not find ubuntu-24.04.*-live-server-amd64.iso in SHA256SUMS"
EXPECTED_SHA="$(printf '%s\n' "$SHA256SUMS" | grep " \*${ISO_NAME}$" | awk '{print $1}')"
ISO_PATH="${CACHE_DIR}/${ISO_NAME}"

download_ok=0
if [ -f "$ISO_PATH" ] && [ -n "$EXPECTED_SHA" ]; then
  if printf '%s  %s\n' "$EXPECTED_SHA" "$ISO_PATH" | sha256sum -c - >/dev/null 2>&1; then
    log "Using cached ${ISO_NAME} (SHA256 verified)"
    download_ok=1
  fi
fi

if [ "$download_ok" -eq 0 ]; then
  log "Downloading ${ISO_NAME} (~4 GB)..."
  curl -fL -sS --retry 3 --connect-timeout 20 -o "$ISO_PATH.part" "https://releases.ubuntu.com/24.04/${ISO_NAME}"
  mv -f "$ISO_PATH.part" "$ISO_PATH"
  if [ -n "$EXPECTED_SHA" ]; then
    log "Verifying SHA256..."
    printf '%s  %s\n' "$EXPECTED_SHA" "$ISO_PATH" | sha256sum -c -
  fi
fi

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/dsign-iso.XXXXXX")"
ISO_ROOT="${WORK_DIR}/iso-root"

# ---------------------------------------------------------------------------
# 2. Extract ISO (xorriso preserves Rock Ridge names, symlinks and permissions)
# ---------------------------------------------------------------------------
log "Extracting ISO..."
mkdir -p "$ISO_ROOT"
xorriso -osirrox on -indev "$ISO_PATH" -extract / "$ISO_ROOT" >/dev/null 2>&1
chmod -R u+w "$ISO_ROOT"
[ -f "${ISO_ROOT}/casper/vmlinuz" ] || die "Extracted ISO has no /casper/vmlinuz"
[ -f "${ISO_ROOT}/boot/grub/grub.cfg" ] || die "Extracted ISO has no /boot/grub/grub.cfg"

# ---------------------------------------------------------------------------
# 3. Bundle DSign repository
# ---------------------------------------------------------------------------
log "Bundling DSign repository into /dsign..."
mkdir -p "${ISO_ROOT}/dsign"
tar -C "$REPO_ROOT" \
  --exclude='./.git' \
  --exclude='./.venv' \
  --exclude='./.test_venv' \
  --exclude='./dsign/.venv' \
  --exclude='./dsign/__pycache__' \
  --exclude='./dsign/.pytest_cache' \
  --exclude='./dsign/*.egg-info' \
  --exclude='./iso/out' \
  --exclude='./iso/.cache' \
  --exclude='__pycache__' \
  -cf - . | tar -C "${ISO_ROOT}/dsign" -xf -
chmod 0755 "${ISO_ROOT}/dsign/install.sh"
find "${ISO_ROOT}/dsign/scripts" -maxdepth 1 -type f -exec chmod 0755 {} +

# ---------------------------------------------------------------------------
# 4. Optional offline .deb bundle
# ---------------------------------------------------------------------------
OFFLINE_ENV=""
if [ "$OFFLINE" -eq 1 ]; then
  log "Bundling offline .deb packages (this downloads ~500 MB)..."
  DEBS_DIR="${ISO_ROOT}/dsign/debs"
  mkdir -p "${DEBS_DIR}/partial"
  PKGS=(
    ca-certificates curl git jq acl util-linux rsync
    python3 python3-venv python3-pip
    sqlite3 ffmpeg mpv yt-dlp socat
    nginx alsa-utils network-manager wpasupplicant polkitd
    labwc imv seatd wayland-protocols
    grim foot wtype wlrctl swayidle epiphany-browser
    mesa-vulkan-drivers vulkan-tools
    va-driver-all openssh-server
  )
  if apt-cache show intel-media-va-driver >/dev/null 2>&1; then
    PKGS+=(intel-media-va-driver)
  fi
  apt-get update -qq
  apt-get install --download-only --reinstall -y -qq \
    -o "Dir::Cache::archives=${DEBS_DIR}" \
    "${PKGS[@]}" || warn "Some offline debs could not be pre-fetched; installer will use network if needed"
  rm -rf "${DEBS_DIR}/partial" "${DEBS_DIR}/lock"
  curl -fsSL --connect-timeout 15 -o "${DEBS_DIR}/google-chrome-stable_current_amd64.deb" \
    https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb || warn "Chrome .deb download failed"
  OFFLINE_ENV="DSIGN_LOCAL_DEBS=/cdrom/dsign/debs"
fi

# ---------------------------------------------------------------------------
# 5. Render Subiquity autoinstall (user-data + meta-data)
# ---------------------------------------------------------------------------
log "Rendering autoinstall configuration..."
mkdir -p "${ISO_ROOT}/autoinstall"
cp "${SCRIPT_DIR}/meta-data" "${ISO_ROOT}/autoinstall/meta-data"

PASS_HASH="$(openssl passwd -6 "$ADMIN_PASSWORD")"
PASS_SHELL="$(printf '%s' "$ADMIN_PASSWORD" | sed "s/'/'\\\\''/g")"
STORAGE_SECTION=""
NETWORK_SECTION=""
if [ "$UNATTENDED" -eq 1 ]; then
  STORAGE_SECTION=$'  storage:\n    layout:\n      name: lvm\n'
  NETWORK_SECTION=$'  network:\n    version: 2\n    ethernets:\n      dsign-en:\n        match:\n          name: "en*"\n        dhcp4: true\n      dsign-eth:\n        match:\n          name: "eth*"\n        dhcp4: true\n'
fi

python3 - "$SCRIPT_DIR/user-data.template" "${ISO_ROOT}/autoinstall/user-data" <<PY
from pathlib import Path
import sys

src, dst = Path(sys.argv[1]), Path(sys.argv[2])
text = src.read_text(encoding="utf-8")
replacements = {
    "__LOCALE__": "$LOCALE",
    "__TIMEZONE__": "$TIMEZONE",
    "__HOSTNAME__": "$HOSTNAME",
    "__OS_USER__": "$OS_USER",
    "__ADMIN_PASSWORD_HASH__": "$PASS_HASH",
    "__ADMIN_PLAIN_PASSWORD__": "$PASS_SHELL",
    "__STORAGE_SECTION__": """$STORAGE_SECTION""",
    "__NETWORK_SECTION__": """$NETWORK_SECTION""",
    "__OFFLINE_ENV__": "$OFFLINE_ENV",
}
for k, v in replacements.items():
    text = text.replace(k, v)
dst.write_text(text, encoding="utf-8")
PY
chmod 0644 "${ISO_ROOT}/autoinstall/user-data" "${ISO_ROOT}/autoinstall/meta-data"

# ---------------------------------------------------------------------------
# 6. Add default DSign boot entry to GRUB (keeping stock Ubuntu entries as fallback)
# ---------------------------------------------------------------------------
log "Patching GRUB configuration..."
python3 - "${ISO_ROOT}/boot/grub/grub.cfg" <<'PY'
from pathlib import Path
import sys

cfg = Path(sys.argv[1])
text = cfg.read_text(encoding="utf-8")
if "Install DSign Player" not in text:
    entry = (
        'set default=0\n'
        'set timeout=10\n\n'
        'menuentry "Install DSign Player (Ubuntu Server 24.04 + DSign)" {\n'
        '    set gfxpayload=keep\n'
        '    linux /casper/vmlinuz autoinstall ds=nocloud\\;s=/cdrom/autoinstall/ ---\n'
        '    initrd /casper/initrd\n'
        '}\n\n'
    )
    cfg.write_text(entry + text, encoding="utf-8")

loop = cfg.parent / "loopback.cfg"
if loop.is_file():
    ltext = loop.read_text(encoding="utf-8")
    if "Install DSign Player" not in ltext:
        lentry = (
            'menuentry "Install DSign Player (Ubuntu Server 24.04 + DSign)" {\n'
            '    set gfxpayload=keep\n'
            '    linux /casper/vmlinuz autoinstall ds=nocloud\\;s=/cdrom/autoinstall/ ---\n'
            '    initrd /casper/initrd\n'
            '}\n\n'
        )
        loop.write_text(lentry + ltext, encoding="utf-8")
PY

# ---------------------------------------------------------------------------
# 7. Rebuild bootable ISO preserving original El Torito (UEFI + BIOS) options
# ---------------------------------------------------------------------------
log "Rebuilding bootable ISO..."
# The ISO was verified against Ubuntu's SHA256SUMS above; eval decodes shell-quoted
# values emitted by xorriso -report_el_torito as_mkisofs (dates, local_fs intervals).
eval "BOOT_ARGS=( $(xorriso -indev "$ISO_PATH" -report_el_torito as_mkisofs 2>/dev/null | grep -v '^-V ' | grep -v '^-volid ') )"
xorriso -as mkisofs \
  -V "DSIGN_UBUNTU_24_04" \
  -r -J -joliet-long \
  "${BOOT_ARGS[@]}" \
  -o "$OUT_ISO" \
  "$ISO_ROOT" 2>&1 | tail -n 6

chmod 0644 "$OUT_ISO" 2>/dev/null || true
SIZE_MB="$(du -m "$OUT_ISO" | awk '{print $1}')"
OUT_SHA="$(sha256sum "$OUT_ISO" | awk '{print $1}')"

cat <<EOF

================================================================================
 DSign Player ISO built successfully
================================================================================
 File:    ${OUT_ISO} (${SIZE_MB} MB)
 SHA256:  ${OUT_SHA}
 Mode:    $([ "$OFFLINE" -eq 1 ] && echo "offline (bundled .deb packages)" || echo "online (downloads packages during install)")
 Install: $([ "$UNATTENDED" -eq 1 ] && echo "fully unattended (auto storage + DHCP)" || echo "2 confirmations: Network -> Storage, then automatic")
 OS user: ${OS_USER} (SSH/sudo)
 Web UI:  admin (DSign admin panel)

 Flash with Rufus (DD mode), balenaEtcher or Ventoy.
================================================================================
EOF
