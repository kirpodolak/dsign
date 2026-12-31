#!/usr/bin/env bash
# DSign installer for Ubuntu Server 24.04 x86_64 (Wayland / labwc + MPV).
#
# Usage on a fresh machine:
#   git clone https://github.com/kirpodolak/dsign.git
#   cd dsign
#   sudo ./install.sh
#
# Safe to re-run: existing database, media, settings.json and tokens are preserved.
set -euo pipefail

DSIGN_USER="${DSIGN_USER:-dsign}"
INSTALL_DIR="${DSIGN_INSTALL_DIR:-/opt/dsign}"
VENV_DIR="${DSIGN_VENV:-${INSTALL_DIR}/.venv}"
DATA_DIR="/var/lib/dsign"
LOG_DIR="/var/log/dsign"
ETC_DIR="/etc/dsign"
ADMIN_USER="${DSIGN_ADMIN_USER:-admin}"
ADMIN_PASSWORD="${DSIGN_ADMIN_PASSWORD:-admin}"

log()  { printf '\033[1;34m[dsign-install]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[dsign-install][WARN]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[dsign-install][ERROR]\033[0m %s\n' "$*" >&2; exit 1; }

[ "${EUID:-$(id -u)}" -eq 0 ] || die "Run as root: sudo ./install.sh"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -f "${SCRIPT_DIR}/deploy/manifest.yaml" ] || die "deploy/manifest.yaml not found next to install.sh"

ARCH="$(uname -m)"
if [ "$ARCH" != "x86_64" ]; then
  warn "Expected x86_64, got ${ARCH}. Continuing, but this installer targets Ubuntu Server x86_64."
fi
if [ -r /etc/os-release ]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  log "OS: ${PRETTY_NAME:-unknown} (${ARCH})"
fi

export DEBIAN_FRONTEND=noninteractive

# ---------------------------------------------------------------------------
# 1. System packages
# ---------------------------------------------------------------------------
log "Installing system packages (Wayland, MPV, VA-API, Python, Nginx)..."
apt-get update -qq
apt-get install -y -qq \
  ca-certificates curl git jq acl util-linux rsync \
  python3 python3-venv python3-pip \
  sqlite3 ffmpeg mpv yt-dlp socat \
  nginx alsa-utils network-manager wpasupplicant polkitd \
  labwc imv seatd wayland-protocols \
  wlr-randr \
  grim foot wtype wlrctl swayidle epiphany-browser \
  mesa-vulkan-drivers vulkan-tools \
  va-driver-all \
  uxplay avahi-daemon \
  coturn \
  gstreamer1.0-alsa \
  gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
  gstreamer1.0-plugins-ugly gstreamer1.0-libav

# AirPlay (UxPlay) advertises the receiver over mDNS — avahi must be running.
systemctl enable --now avahi-daemon >/dev/null 2>&1 || warn "avahi-daemon enable failed (AirPlay discovery may not work)"

# TURN relay for the wireless-screen feature: Chrome hides host IPs behind
# mDNS (.local) names, which this LAN cannot resolve across segments — the
# cast pages therefore also get relay candidates through this coturn.
if [ ! -f /var/lib/dsign/config/turn.env ]; then
  TURN_PASS="$(openssl rand -hex 12)"
  printf 'DSIGN_TURN_USER=dsign\nDSIGN_TURN_PASS=%s\n' "$TURN_PASS" > /var/lib/dsign/config/turn.env
  chmod 600 /var/lib/dsign/config/turn.env
  cat > /etc/turnserver.conf <<EOF
listening-port=3478
fingerprint
lt-cred-mech
user=dsign:${TURN_PASS}
realm=dsign
log-file=/var/log/turnserver.log
min-port=40000
max-port=41000
EOF
fi
systemctl enable --now coturn >/dev/null 2>&1 || warn "coturn enable failed (wincast may not cross network segments)"
# Without network-online, coturn starts before the LAN has an address and
# dies with "Cannot configure any meaningful IP listener address".
mkdir -p /etc/systemd/system/coturn.service.d
printf '[Unit]\nAfter=network-online.target\nWants=network-online.target\n\n[Service]\nRestart=on-failure\nRestartSec=5\n' \
  > /etc/systemd/system/coturn.service.d/override.conf
systemctl daemon-reload

# Intel Quick Sync (VA-API) driver — package name differs across Ubuntu releases.
if apt-cache show intel-media-va-driver >/dev/null 2>&1; then
  apt-get install -y -qq intel-media-va-driver || warn "intel-media-va-driver install failed (non-Intel GPU?)"
fi

# Google Chrome for live web-page playback (native --kiosk without address bar / autofill popups).
if ! command -v google-chrome >/dev/null 2>&1 && ! command -v chromium >/dev/null 2>&1; then
  log "Installing Google Chrome (kiosk web playback)..."
  CHROME_DEB="$(mktemp /tmp/google-chrome-XXXXXX.deb)"
  if curl -fsSL --connect-timeout 15 -o "$CHROME_DEB" https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb; then
    apt-get install -y -qq "$CHROME_DEB" || warn "Google Chrome install failed; falling back to Epiphany"
  else
    warn "Could not download Google Chrome; falling back to Epiphany"
  fi
  rm -f "$CHROME_DEB"
fi

# ---------------------------------------------------------------------------
# 2. User, groups, runtime directories
# ---------------------------------------------------------------------------
if ! id "$DSIGN_USER" >/dev/null 2>&1; then
  log "Creating user ${DSIGN_USER} (home=${DATA_DIR})..."
  mkdir -p "$DATA_DIR"
  useradd -m -d "$DATA_DIR" -s /bin/bash "$DSIGN_USER"
fi
for grp in video audio input render seat; do
  if getent group "$grp" >/dev/null 2>&1; then
    usermod -aG "$grp" "$DSIGN_USER"
  fi
done

DSIGN_UID="$(id -u "$DSIGN_USER")"
log "User ${DSIGN_USER}: uid=${DSIGN_UID}"
loginctl enable-linger "$DSIGN_USER" 2>/dev/null || warn "loginctl enable-linger failed (compositor pre-creates /run/user/${DSIGN_UID})"

mkdir -p \
  "$DATA_DIR/media/tmp" "$DATA_DIR/media/thumbnails" "$DATA_DIR/media/cache" \
  "$DATA_DIR/mpv/archive" "$DATA_DIR/config" "$DATA_DIR/labwc" \
  "$DATA_DIR/mpv-minimal/profiles" "$DATA_DIR/ota" \
  "$LOG_DIR" "$ETC_DIR"

# ---------------------------------------------------------------------------
# 3. Application tree (/opt/dsign) + Python venv
# ---------------------------------------------------------------------------
if [ "$SCRIPT_DIR" != "$INSTALL_DIR" ]; then
  log "Syncing repository ${SCRIPT_DIR} -> ${INSTALL_DIR}..."
  mkdir -p "$INSTALL_DIR"
  if command -v rsync >/dev/null 2>&1; then
    rsync -a --delete \
      --exclude '.venv/' --exclude 'venv/' --exclude '__pycache__/' \
      --exclude '.pytest_cache/' --exclude '*.egg-info/' \
      "${SCRIPT_DIR}/" "${INSTALL_DIR}/"
  else
    cp -a "${SCRIPT_DIR}/." "${INSTALL_DIR}/"
  fi
else
  log "Installing in-place from ${INSTALL_DIR}"
fi

mkdir -p "${INSTALL_DIR}/dsign/static/images" "${INSTALL_DIR}/dsign/static/playlists"
chown -R "$DSIGN_USER:$DSIGN_USER" "$INSTALL_DIR" "$DATA_DIR" "$LOG_DIR"

log "Creating/updating Python venv at ${VENV_DIR}..."
if [ ! -x "${VENV_DIR}/bin/python" ]; then
  sudo -u "$DSIGN_USER" python3 -m venv "$VENV_DIR"
fi
sudo -u "$DSIGN_USER" "${VENV_DIR}/bin/pip" install --quiet --upgrade pip wheel
sudo -u "$DSIGN_USER" "${VENV_DIR}/bin/pip" install --quiet -r "${INSTALL_DIR}/requirements.txt"

# ---------------------------------------------------------------------------
# 4. Secrets & runtime config (never overwrite user secrets on re-run)
# ---------------------------------------------------------------------------
if [ ! -s "${DATA_DIR}/config/secret_key" ]; then
  log "Generating Flask SECRET_KEY..."
  sudo -u "$DSIGN_USER" python3 -c 'import secrets; print(secrets.token_hex(32))' > "${DATA_DIR}/config/secret_key"
fi
chmod 0600 "${DATA_DIR}/config/secret_key"
chown "$DSIGN_USER:$DSIGN_USER" "${DATA_DIR}/config/secret_key"

[ -f "${ETC_DIR}/dsign.env" ] || cp "${INSTALL_DIR}/deploy/config/dsign.env.example" "${ETC_DIR}/dsign.env"
[ -f "${ETC_DIR}/ota.env" ] || cp "${INSTALL_DIR}/deploy/config/ota.env.example" "${ETC_DIR}/ota.env"

if [ ! -f "${DATA_DIR}/config/wayland.env" ]; then
  cp "${INSTALL_DIR}/deploy/config/wayland.env.example" "${DATA_DIR}/config/wayland.env"
fi
# Always keep runtime dir aligned with the real uid of dsign (UID 1000 may belong to another user).
python3 - "$DATA_DIR/config/wayland.env" "$DSIGN_UID" <<'PY'
import re, sys
from pathlib import Path
path, uid = Path(sys.argv[1]), sys.argv[2]
text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
text = re.sub(r"^XDG_RUNTIME_DIR=.*$", f"XDG_RUNTIME_DIR=/run/user/{uid}", text, flags=re.M)
text = re.sub(r"^DBUS_SESSION_BUS_ADDRESS=.*$", f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus", text, flags=re.M)
path.write_text(text, encoding="utf-8")
PY

[ -f "${DATA_DIR}/config/network-assistant.env" ] || cp "${INSTALL_DIR}/deploy/config/network-assistant.env.example" "${DATA_DIR}/config/network-assistant.env"

if [ -f "${DATA_DIR}/settings.json" ]; then
  if ! python3 -m json.tool "${DATA_DIR}/settings.json" >/dev/null 2>&1; then
    warn "Existing settings.json is invalid JSON — backing up to settings.json.install-bak"
    cp "${DATA_DIR}/settings.json" "${DATA_DIR}/settings.json.install-bak"
    cp "${INSTALL_DIR}/deploy/config/settings.json.example" "${DATA_DIR}/settings.json"
  fi
else
  cp "${INSTALL_DIR}/deploy/config/settings.json.example" "${DATA_DIR}/settings.json"
fi
if ! sudo -u "$DSIGN_USER" "${VENV_DIR}/bin/python" -c \
  'import sys; from PIL import Image; im = Image.open(sys.argv[1]); im.verify()' \
  "${DATA_DIR}/media/idle_logo.jpg" >/dev/null 2>&1; then
  log "Seeding default idle logo (missing or invalid existing file)..."
  cp "${INSTALL_DIR}/dsign/static/images/placeholder.jpg" "${DATA_DIR}/media/idle_logo.jpg"
fi
chown -R "$DSIGN_USER:$DSIGN_USER" "${DATA_DIR}/config" "${DATA_DIR}/settings.json" "${DATA_DIR}/media/idle_logo.jpg"

# ---------------------------------------------------------------------------
# 5. Deploy manifest (scripts, systemd, sudoers, mpv, labwc, tmpfiles)
# ---------------------------------------------------------------------------
log "Applying deploy manifest..."
for tool in dsign-deploy-manifest.py dsign-apply-install dsign-verify-install; do
  install -m 0755 "${INSTALL_DIR}/scripts/${tool}" "/usr/local/bin/${tool}"
  sed -i 's/\r$//' "/usr/local/bin/${tool}"
done

if ! id www-data >/dev/null 2>&1; then
  warn "www-data user missing (nginx not installed properly?)"
else
  setfacl -R -m u:www-data:rX "${INSTALL_DIR}/dsign/static" "${DATA_DIR}/media" 2>/dev/null || true
fi

DSIGN_PROJECT_ROOT="$INSTALL_DIR" \
DSIGN_VENV="$VENV_DIR" \
DSIGN_DISPLAY_BACKEND=wayland \
  dsign-apply-install

systemctl restart systemd-journald.service 2>/dev/null || true

# ---------------------------------------------------------------------------
# 5b. i915 kernel flags (black-flicker fix for some TV EDIDs)
# ---------------------------------------------------------------------------
# PSR / panel-replay / display-C-state transitions produce brief black
# flashes on certain TVs (seen on a 4K "Disguise Technologies" EDID over
# HDMI); disabling them costs a little idle power and is harmless elsewhere.
# Applied only when an iGPU (i915) is present; active after the next reboot.
if lsmod | grep -q '^i915' || modinfo i915 >/dev/null 2>&1; then
  GRUB_DROPIN=/etc/default/grub.d/99-dsign-i915.cfg
  if ! grep -qs "i915.enable_psr=0" "$GRUB_DROPIN" \
     || ! grep -qs "i915.enable_panel_replay=0" "$GRUB_DROPIN" \
     || ! grep -qs "i915.enable_dc=0" "$GRUB_DROPIN"; then
    printf 'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT i915.enable_psr=0 i915.enable_panel_replay=0 i915.enable_dc=0"\n' \
      > "$GRUB_DROPIN"
    if update-grub >/dev/null 2>&1; then
      log "i915 kernel flags installed (black-flicker fix); effective after reboot"
    else
      warn "update-grub failed; i915 flags will not apply"
    fi
  fi
fi

# API Bearer token (created once)
if [ ! -s "${ETC_DIR}/api.env" ]; then
  log "Generating API Bearer token (/etc/dsign/api.env)..."
  /usr/local/bin/dsign-api-token install -q || warn "dsign-api-token install failed"
fi
chown root:root "${ETC_DIR}/dsign.env" "${ETC_DIR}/ota.env"
chmod 0644 "${ETC_DIR}/dsign.env" "${ETC_DIR}/ota.env"
if [ -f "${ETC_DIR}/api.env" ]; then
  chown root:root "${ETC_DIR}/api.env"
  chmod 0600 "${ETC_DIR}/api.env"
fi

# ---------------------------------------------------------------------------
# 6. Database schema + default admin (without requiring MPV to be up yet)
# ---------------------------------------------------------------------------
log "Initializing SQLite database and admin user (${ADMIN_USER})..."
sudo -u "$DSIGN_USER" DSIGN_PROJECT_ROOT="$INSTALL_DIR" \
  "${VENV_DIR}/bin/python" - "$INSTALL_DIR" "$ADMIN_USER" "$ADMIN_PASSWORD" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from flask import Flask
from dsign.config.config import config
from dsign.extensions import db, bcrypt
import dsign.models as models

app = Flask(__name__)
app.config.from_object(config)
db.init_app(app)
bcrypt.init_app(app)

with app.app_context():
    db.create_all()
    # Idempotent column additions for existing databases (create_all only
    # creates missing tables, it never ALTERs).
    from sqlalchemy import text
    for stmt in (
        "ALTER TABLE playlist_files ADD COLUMN pdf_mode VARCHAR(16)",
        "ALTER TABLE playlist_files ADD COLUMN pdf_interval INTEGER",
    ):
        try:
            db.session.execute(text(stmt))
            db.session.commit()
        except Exception:
            db.session.rollback()
    user = models.User.query.filter_by(username=sys.argv[2]).first()
    if user is None:
        user = models.User(username=sys.argv[2], is_admin=True)
        user.set_password(sys.argv[3])
        db.session.add(user)
        db.session.commit()
        print(f"Created admin user: {sys.argv[2]}")
    else:
        print(f"Admin user {sys.argv[2]} already exists (password unchanged)")
PY
chown "$DSIGN_USER:$DSIGN_USER" "${DATA_DIR}/database.db"

# ---------------------------------------------------------------------------
# 7. Nginx reverse proxy (1 GiB uploads + WebSocket upgrade)
# ---------------------------------------------------------------------------
log "Configuring Nginx..."

# TLS for the wireless-screen sender page: browsers only allow screen
# capture (getDisplayMedia) in a secure context, so the box serves HTTPS
# with its own CA. Distribute /dsign-ca.crt to sender machines once.
TLS_DIR="/var/lib/dsign/tls"
if [ ! -f "$TLS_DIR/server.crt" ]; then
  log "Generating box TLS certificate..."
  mkdir -p "$TLS_DIR"
  SAN="DNS:dsign.local,DNS:dsign"
  for ip in $(ip -o -4 addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1); do
    SAN="$SAN,IP:$ip"
  done
  openssl req -x509 -newkey rsa:4096 -keyout "$TLS_DIR/dsign-ca.key" -out "$TLS_DIR/dsign-ca.crt" \
    -days 3650 -nodes -subj "/CN=DSign Local CA/O=DSign" 2>/dev/null
  openssl req -newkey rsa:2048 -keyout "$TLS_DIR/server.key" -out "$TLS_DIR/server.csr" \
    -nodes -subj "/CN=dsign" 2>/dev/null
  printf "[req_ext]\nsubjectAltName=%s\n" "$SAN" > "$TLS_DIR/san.cnf"
  openssl x509 -req -in "$TLS_DIR/server.csr" -CA "$TLS_DIR/dsign-ca.crt" -CAkey "$TLS_DIR/dsign-ca.key" \
    -CAcreateserial -out "$TLS_DIR/server.crt" -days 3650 -extensions req_ext -extfile "$TLS_DIR/san.cnf" 2>/dev/null
  chmod 600 "$TLS_DIR/dsign-ca.key" "$TLS_DIR/server.key"
fi

cat > /etc/nginx/sites-available/dsign <<'NGINX'
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;

    client_max_body_size 1024m;
    proxy_read_timeout 300s;

    location /dsign-ca.crt {
        alias /var/lib/dsign/tls/dsign-ca.crt;
        add_header Content-Type application/x-x509-ca-cert;
    }

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    location /socket.io/ {
        proxy_pass http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }

    location /static/ {
        alias /opt/dsign/dsign/static/;
        expires 7d;
        location ~* \.(?:js|css)$ {
            add_header Cache-Control "no-cache";
        }
    }

    location /media/ {
        alias /var/lib/dsign/media/;
        expires 1h;
    }
}

server {
    listen 443 ssl default_server;
    listen [::]:443 ssl default_server;
    server_name _;

    ssl_certificate     /var/lib/dsign/tls/server.crt;
    ssl_certificate_key /var/lib/dsign/tls/server.key;

    client_max_body_size 1024m;
    proxy_read_timeout 300s;

    location /dsign-ca.crt {
        alias /var/lib/dsign/tls/dsign-ca.crt;
        add_header Content-Type application/x-x509-ca-cert;
    }

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    location /socket.io/ {
        proxy_pass http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }

    location /static/ {
        alias /opt/dsign/dsign/static/;
        expires 7d;
        location ~* \.(?:js|css)$ {
            add_header Cache-Control "no-cache";
        }
    }

    location /media/ {
        alias /var/lib/dsign/media/;
        expires 1h;
    }
}
NGINX
ln -sf /etc/nginx/sites-available/dsign /etc/nginx/sites-enabled/dsign
rm -f /etc/nginx/sites-enabled/default
nginx -t
systemctl enable nginx >/dev/null 2>&1 || true
systemctl restart nginx

# ---------------------------------------------------------------------------
# 8. Kiosk console (no display manager / getty on tty1)
# ---------------------------------------------------------------------------
systemctl set-default multi-user.target >/dev/null 2>&1 || true
for dm in gdm3.service gdm.service lightdm.service sddm.service; do
  if systemctl list-unit-files "$dm" >/dev/null 2>&1 && systemctl list-unit-files "$dm" | grep -q "$dm"; then
    systemctl disable --now "$dm" >/dev/null 2>&1 || true
  fi
done
systemctl mask getty@tty1.service >/dev/null 2>&1 || true

# ---------------------------------------------------------------------------
# 9. Enable & start services
# ---------------------------------------------------------------------------
log "Enabling and starting DSign services..."
systemctl enable seatd.service \
  dsign-compositor.service dsign-logo.service dsign-cursor.service \
  dsign-mpv.service dsign-network-assistant.service \
  dsign-netsetup.service dsign-netsetup-boot.service \
  digital-signage.service >/dev/null

if [ -f "${DATA_DIR}/config/network-assistant.env" ] \
   && ! grep -q '^DSIGN_NETSETUP_ON_BOOT=' "${DATA_DIR}/config/network-assistant.env"; then
  echo 'DSIGN_NETSETUP_ON_BOOT=1' >> "${DATA_DIR}/config/network-assistant.env"
fi

if command -v nmcli >/dev/null 2>&1 \
   && nmcli -t -f TYPE,STATE device status 2>/dev/null | awk -F: '($1=="wifi" || $1=="ethernet") && $2=="unmanaged" {u=1} END {exit !u}' \
   && ls /etc/netplan/*.yaml >/dev/null 2>&1; then
  log "Switching netplan renderer to NetworkManager (detached rollback armed for 35s)..."
  /usr/local/bin/dsign-netplan-to-nm --apply || warn "NetworkManager migration deferred (rollback restored previous network config)"
fi

if python3 -c 'import json,sys; d=json.load(open("/var/lib/dsign/settings.json")); sys.exit(0 if int((d.get("display") or {}).get("preview_auto_interval_sec") or 0) > 0 else 1)' 2>/dev/null; then
  systemctl enable --now screenshot.timer >/dev/null 2>&1 || true
else
  systemctl disable --now screenshot.timer >/dev/null 2>&1 || true
fi

# Boot-time display re-probe: recover signal when the panel wakes after the
# compositor already started with zero outputs. Always on, no-op when a
# display is already connected.
systemctl daemon-reload >/dev/null 2>&1 || true
systemctl enable --now dsign-display-reprobe.timer >/dev/null 2>&1 || true

# Appliance: unattended-upgrades restarts services (ssh, fwupd, dsign-mpv) when
# libraries change, which interrupts playback at random hours. Keep the box on a
# fixed package set; update deliberately via "apt upgrade" during maintenance.
systemctl disable --now apt-daily-upgrade.timer apt-daily.timer >/dev/null 2>&1 || true
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "0";
APT::Periodic::Unattended-Upgrade "0";
APT::Periodic::AutocleanInterval "0";
EOF

# Boot must not block on "network online": the unplugged Ethernet port keeps
# systemd-networkd-wait-online spinning for its full ~2 min timeout, and
# NetworkManager-wait-online can add another minute while probing internet
# connectivity on a closed LAN. DSign links in the background on its own.
systemctl disable systemd-networkd-wait-online.service NetworkManager-wait-online.service >/dev/null 2>&1 || true

# Dracut initrd drops a catch-all "DHCP=yes" network file into /run that makes
# systemd-networkd lease a second address on the Wi-Fi interface in parallel
# with NetworkManager (one NIC answering on two IPs after every reboot).
# A same-named file in /etc shadows the /run copy on every boot.
install -d -m 0755 /etc/systemd/network
printf '[Match]\nOriginalName=dsign-shadow-never-match\n\n[Network]\nDHCP=no\n' \
  > /etc/systemd/network/zzzz-dracut-default.network
networkctl reload >/dev/null 2>&1 || true
install -d -m 0755 /etc/NetworkManager/conf.d
cat > /etc/NetworkManager/conf.d/90-dsign-appliance.conf <<'EOF'
[connectivity]
enabled=false
EOF
# Feed DNS into systemd-resolved; otherwise /etc/resolv.conf (resolved stub) has
# no servers and every name lookup on the box fails (streams, NTP, updates).
cat > /etc/NetworkManager/conf.d/90-dsign-dns.conf <<'EOF'
[main]
dns=systemd-resolved
EOF
systemctl reload NetworkManager >/dev/null 2>&1 || true

systemctl daemon-reload
systemctl stop digital-signage.service 2>/dev/null || true
# Primakov console bridge: idle until enabled in the settings UI (the agent
# no-ops when its config is absent/disabled).
systemctl enable dsign-primakov-agent.service >/dev/null 2>&1 || true
systemctl restart dsign-primakov-agent.service >/dev/null 2>&1 || true
if [ "${DSIGN_SKIP_DISPLAY_RESTART:-0}" = "1" ]; then
  # Routine code deploys: do NOT tear down the display stack. Restarting
  # labwc retrains the DP/HDMI link, and a half-dead adapter then needs a
  # physical re-plug before the panel shows a picture again.
  log "DSIGN_SKIP_DISPLAY_RESTART=1 — keeping the compositor/display stack running"
  systemctl restart dsign-network-assistant.service
  systemctl restart digital-signage.service dsign-netsetup.service
else
  systemctl restart seatd.service
  systemctl restart dsign-network-assistant.service
  systemctl restart dsign-compositor.service
  sleep 1
  systemctl restart dsign-logo.service dsign-cursor.service dsign-mpv.service
  systemctl restart digital-signage.service dsign-netsetup.service
fi
systemctl start dsign-show-startup-ip.service || true
systemctl start --no-block dsign-netsetup-boot.service || true

PRIMARY_IP="$(ip -4 -o addr show scope global 2>/dev/null | awk '{split($4,a,"/"); print a[1]; exit}')"
PRIMARY_IP="${PRIMARY_IP:-127.0.0.1}"

cat <<EOF

================================================================================
 DSign installed successfully (Ubuntu Server x86_64 / Wayland + MPV)
================================================================================
 Web UI:        http://${PRIMARY_IP}/   (direct: http://${PRIMARY_IP}:5000/)
 Admin login:   ${ADMIN_USER} / ${ADMIN_PASSWORD}  (change after first login!)
 API token:     sudo dsign-api-token show

 Service status:
   systemctl status dsign-compositor dsign-logo dsign-cursor dsign-mpv digital-signage

 Logs & diagnostics:
   journalctl -u digital-signage -u dsign-mpv -f
   sudo dsign-diagnose-bundle
   sudo dsign-verify-install
================================================================================
EOF
