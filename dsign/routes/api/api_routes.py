from threading import Lock, Thread
import json
import os
import shutil
import subprocess
import socket
import traceback
import time
from pathlib import Path 
from flask import jsonify, request, send_from_directory, abort, current_app, send_file
from flask_login import login_required, current_user, login_user, logout_user
from flask_wtf.csrf import validate_csrf
from werkzeug.utils import secure_filename
from dsign.models import (
    PlaybackProfile,
    PlaylistProfileAssignment,
    Playlist,
    User,
    db,
    MediaFolder,
    MediaItemMeta,
)
from dsign.config.mpv_settings_schema import MPV_SETTINGS_SCHEMA
from dsign.services.playback_constants import PlaybackConstants
from dsign.services.api_token_auth import api_session_or_token_required
from dsign.services.api_rate_limit import (
    RATE_LIMIT_PLAYBACK_PLAY,
    RATE_LIMIT_PLAYBACK_STOP,
    RATE_LIMIT_SCREENSHOT_CAPTURE,
    RATE_LIMIT_SERVICE_RESTART,
    RATE_LIMIT_SYSTEM_REBOOT,
    api_rate_limit,
    enforce_global_api_rate_limit,
)
from dsign.services.subprocess_limits import (
    AMIXER_TIMEOUT_SEC,
    DISPLAY_APPLY_TIMEOUT_SEC,
    IP_ADDR_TIMEOUT_SEC,
)
from PIL import Image
from dsign.config.config import THUMBNAIL_FOLDER, THUMBNAIL_URL
import re
# Import service classes directly from their modules (dsign.services no longer re-exports them).

thumbnail_lock = Lock()


def _on_air_screenshot_path(static_folder: str) -> str:
    ram_preview = os.path.join("/run/dsign/preview", "on_air_screen.jpg")
    if os.path.isfile(ram_preview):
        return ram_preview
    return os.path.join(static_folder, "images", "on_air_screen.jpg")


_thumb_gen_executor = None
_thumb_gen_pending: set[str] = set()
_thumb_gen_pending_lock = Lock()


def _schedule_thumbnail_generation(app, filename: str) -> None:
    """Queue thumbnail generation off the request path so gallery/modal never waits on ffmpeg."""
    global _thumb_gen_executor
    key = str(filename or "")
    if not key:
        return
    with _thumb_gen_pending_lock:
        if key in _thumb_gen_pending:
            return
        _thumb_gen_pending.add(key)
        if _thumb_gen_executor is None:
            from concurrent.futures import ThreadPoolExecutor

            _thumb_gen_executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="dsign-thumb"
            )
        executor = _thumb_gen_executor

    app_obj = app._get_current_object() if hasattr(app, "_get_current_object") else app

    def _run() -> None:
        try:
            with app_obj.app_context():
                app_obj.thumbnail_service.generate_thumbnail(key)
        except Exception:
            pass
        finally:
            with _thumb_gen_pending_lock:
                _thumb_gen_pending.discard(key)

    executor.submit(_run)


# ---- Auto folders by content type ---------------------------------------------
# Lazily created when matching content appears; matched by name so manually
# created folders with the same name are reused.

AUTO_FOLDER_RUTUBE = "Rutube"
AUTO_FOLDER_VKVIDEO = "VK Видео"
AUTO_FOLDER_KIOSK = "Киоск"
AUTO_FOLDER_IMAGES = "Изображения"
AUTO_FOLDER_VIDEOS = "Видео"
AUTO_FOLDER_PDF = "PDF"

AUTO_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".tif", ".tiff"}
AUTO_VIDEO_EXTS = {
    ".mp4", ".webm", ".avi", ".mov", ".mkv", ".m4v", ".mpg", ".mpeg",
    ".wmv", ".flv", ".ts", ".m2ts", ".3gp",
}


def _ensure_media_folder(name: str) -> int:
    from dsign.models import MediaFolder

    row = db.session.query(MediaFolder).filter_by(name=name).first()
    if row:
        return int(row.id)
    row = MediaFolder(name=name, created_at=int(time.time()))
    db.session.add(row)
    db.session.commit()
    return int(row.id)


def _auto_assign_storage_key(storage_key: str, folder_id: int, *, only_if_unset: bool = True) -> None:
    from dsign.models import MediaItemMeta

    row = db.session.get(MediaItemMeta, storage_key)
    if row is not None:
        if only_if_unset and row.folder_id is not None:
            return
        row.folder_id = folder_id
        db.session.commit()
    else:
        db.session.add(MediaItemMeta(storage_key=storage_key, folder_id=folder_id))
        db.session.commit()


def _external_auto_folder_id(provider: str) -> int:
    p = str(provider or "").strip().lower()
    if p == "rutube":
        return _ensure_media_folder(AUTO_FOLDER_RUTUBE)
    if p == "vkvideo":
        return _ensure_media_folder(AUTO_FOLDER_VKVIDEO)
    if p == "webpage":
        return _ensure_media_folder(AUTO_FOLDER_KIOSK)
    return _ensure_media_folder(AUTO_FOLDER_VIDEOS)


def _parse_sysfs_temp_millicelsius(raw: str) -> float | None:

    """
    sysfs thermal temp is usually millidegrees C (47234 -> 47.2°C).
    Broken zones emit huge signed millidegrees; dividing only when raw > 1000 turns
    -269200000 into -269200°C instead of rejecting.
    """
    try:
        v = float((raw or "").strip())
    except (TypeError, ValueError):
        return None
    if abs(v) >= 500:
        c = v / 1000.0
    else:
        c = v
    if c < -40.0 or c > 125.0:
        return None
    return round(c, 1)


def init_api_routes(api_bp, services):
    settings_service = services.get('settings_service')
    playback_service = services.get('playback_service')
    playlist_service = services.get('playlist_service')
    schedule_service = services.get('schedule_service')
    file_service = services.get('file_service')
    thumbnail_service = services.get('thumbnail_service')
    socketio = services.get('socketio')
    UPLOAD_LOGO_NAME = "idle_logo.jpg"
    MAX_LOGO_SIZE = 5 * 1024 * 1024  # 5MB
    # Throttle expensive MPV screenshot capture requests (software fallback is CPU-heavy on Pi 3B+).
    screenshot_capture_lock = Lock()
    last_screenshot_capture_ts: float = 0.0
    screenshot_min_interval_sec: float = 10.0
    # screenshot.service is Type=oneshot with TimeoutStartSec=120; systemctl start blocks until done.
    screenshot_systemctl_timeout_sec: float = 125.0

    # ======================
    # System status / audio (dashboard)
    # ======================
    # These endpoints may be polled from multiple pages and/or multiple open tabs.
    # On Raspberry Pi, spawning subprocesses (amixer/nmcli/ip) can be expensive, so cache results briefly.
    _system_status_cache: dict = {"ts": 0.0, "payload": None}
    _system_status_cache_lock = Lock()
    _system_status_cache_ttl_sec: float = 2.0

    _mpv_audio_poll_cache: dict = {"ts": 0.0, "payload": None}
    _mpv_audio_poll_cache_lock = Lock()
    _mpv_audio_poll_cache_ttl_sec: float = 12.0

    def _invalidate_system_status_cache() -> None:
        """So the next /api/system/status poll returns fresh audio (not a stale snapshot)."""
        with _system_status_cache_lock:
            _system_status_cache["payload"] = None
            _system_status_cache["ts"] = 0.0
        with _mpv_audio_poll_cache_lock:
            _mpv_audio_poll_cache["payload"] = None
            _mpv_audio_poll_cache["ts"] = 0.0

    _network_status_cache: dict = {"ts": 0.0, "payload": None}
    _network_status_cache_lock = Lock()
    _network_status_cache_ttl_sec: float = 60.0

    _health_cache: dict = {"ts": 0.0, "payload": None}
    _health_cache_lock = Lock()
    _health_cache_ttl_sec: float = 3.0

    # ======================
    # System services status / restart (Settings page)
    # ======================
    _svc_status_cache: dict = {"ts": 0.0, "payload": None}
    _svc_status_cache_lock = Lock()
    _svc_status_cache_ttl_sec: float = 1.0

    _svc_allowlist: dict[str, str] = {
        "digital-signage": "digital-signage.service",
        "mpv": "dsign-mpv.service",
        "compositor": "dsign-compositor.service",
        "logo": "dsign-logo.service",
        "network-assistant": "dsign-network-assistant.service",
        "screenshot": "screenshot.service",
        "ssh": "ssh.service",
    }

    @api_bp.before_request
    def _enforce_global_api_rate_limit():
        if request.method == "OPTIONS":
            return None
        blocked = enforce_global_api_rate_limit()
        if blocked is not None:
            return blocked
        return None

    _netassist_env_path = Path("/var/lib/dsign/config/network-assistant.env")

    def _read_network_assistant_flags() -> tuple[bool, bool, bool]:
        interactive = False
        force_prompt = False
        debug = False
        try:
            if not _netassist_env_path.is_file():
                return interactive, force_prompt, debug
            for raw in _netassist_env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key == "DSIGN_NETWORK_ASSISTANT_INTERACTIVE":
                    interactive = val in ("1", "true", "yes", "on")
                elif key == "DSIGN_NETWORK_ASSISTANT_FORCE_PROMPT":
                    force_prompt = val in ("1", "true", "yes", "on")
                elif key == "DSIGN_NETWORK_ASSISTANT_DEBUG":
                    debug = val in ("1", "true", "yes", "on")
        except Exception:
            pass
        return interactive, force_prompt, debug

    def _network_assistant_boot_mode(interactive: bool, force_prompt: bool, debug: bool) -> str:
        if debug and interactive:
            return "debug"
        if not interactive:
            return "off"
        if force_prompt:
            return "force"
        return "auto"

    def _write_network_assistant_env(
        interactive: bool,
        force_prompt: bool,
        *,
        debug: bool = False,
        status_display_sec: int = 10,
    ) -> None:
        _netassist_env_path.parent.mkdir(parents=True, exist_ok=True)
        wifi_on_display = interactive and (debug or force_prompt)
        netsetup_on_boot = "1"
        if _netassist_env_path.is_file():
            for line in _netassist_env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("DSIGN_NETSETUP_ON_BOOT="):
                    netsetup_on_boot = line.split("=", 1)[1].strip() or "1"
        body = (
            "# Written by Digital Signage Settings\n"
            f"DSIGN_NETWORK_ASSISTANT_INTERACTIVE={'1' if interactive else '0'}\n"
            f"DSIGN_NETWORK_ASSISTANT_FORCE_PROMPT={'1' if force_prompt else '0'}\n"
            f"DSIGN_NETWORK_ASSISTANT_DEBUG={'1' if debug else '0'}\n"
            f"DSIGN_NETWORK_WIFI_ON_DISPLAY={'1' if wifi_on_display else '0'}\n"
            f"DSIGN_NETWORK_STATUS_DISPLAY_SEC={max(3, min(120, int(status_display_sec or 10)))}\n"
            f"DSIGN_NETWORK_WIFI_PROMPT_SEC={60 if wifi_on_display else 0}\n"
            f"DSIGN_NETSETUP_ON_BOOT={netsetup_on_boot}\n"
        )
        _netassist_env_path.write_text(body, encoding="utf-8")
        try:
            os.chmod(_netassist_env_path, 0o664)
        except Exception:
            pass

    def _is_admin_user() -> bool:
        try:
            return bool(getattr(current_user, "is_admin", False) or current_user.username == "admin")
        except Exception:
            return False

    def _systemctl_unit_state(unit: str) -> dict:
        """
        Return structured systemd unit state.
        Uses `systemctl show` (works without polkit prompts) and is fast enough for a small allowlist.
        """
        try:
            res = subprocess.run(
                ["systemctl", "show", "--no-page", "--property=ActiveState,SubState", unit],
                check=False,
                capture_output=True,
                text=True,
                timeout=2.5,
            )
            active_state = None
            sub_state = None
            for line in (res.stdout or "").splitlines():
                if line.startswith("ActiveState="):
                    active_state = line.split("=", 1)[1].strip() or None
                elif line.startswith("SubState="):
                    sub_state = line.split("=", 1)[1].strip() or None
            ok = bool(active_state)
            return {
                "available": ok,
                "active_state": active_state,
                "sub_state": sub_state,
            }
        except Exception:
            return {"available": False, "active_state": None, "sub_state": None}

    def _os_linux_status() -> dict:
        try:
            if os.path.exists("/proc/uptime"):
                # If procfs is readable we consider OS alive; use uptime seconds for a tiny signal.
                uptime = None
                try:
                    up = Path("/proc/uptime").read_text(encoding="utf-8").strip().split()
                    uptime = float(up[0]) if up else None
                except Exception:
                    uptime = None
                return {"available": True, "active": True, "uptime_sec": uptime}
        except Exception:
            pass
        return {"available": False, "active": False, "uptime_sec": None}

    _amixer_pick_cache: dict = {"ts": 0.0, "value": None, "v": 0}
    _amixer_pick_cache_lock = Lock()
    _amixer_pick_cache_ttl_sec: float = 60.0
    # Bump when heuristics change so a stale (wrong) card/ctl is not served for 60s.
    _amixer_pick_cache_version: int = 7

    def _read_cpu_temp_c() -> float | None:
        thermal_root = Path("/sys/class/thermal")
        paths: list[Path] = []
        try:
            if thermal_root.is_dir():
                for z in sorted(thermal_root.glob("thermal_zone*")):
                    tf = z / "temp"
                    if tf.is_file():
                        paths.append(tf)
        except Exception:
            pass
        for legacy in (
            Path("/sys/devices/virtual/thermal/thermal_zone0/temp"),
            Path("/sys/class/hwmon/hwmon0/temp1_input"),
        ):
            if legacy.is_file() and legacy not in paths:
                paths.append(legacy)

        preferred: list[Path] = []
        rest: list[Path] = []
        for tf in paths:
            try:
                typ = (tf.parent / "type").read_text(encoding="utf-8").strip().lower()
            except Exception:
                typ = ""
            if any(x in typ for x in ("cpu", "core", "x86", "k10temp", "zen", "acpi", "soc")):
                preferred.append(tf)
            else:
                rest.append(tf)

        for tf in preferred + rest:
            try:
                parsed = _parse_sysfs_temp_millicelsius(tf.read_text(encoding="utf-8"))
                if parsed is not None:
                    return parsed
            except Exception:
                continue
        return None

    def _read_cpu_load_percent() -> float | None:
        try:
            load1, _, _ = os.getloadavg()
            cpu_count = os.cpu_count() or 1
            return round(min(100.0, (load1 / cpu_count) * 100.0), 1)
        except Exception:
            return None

    _procstat_last: dict = {"total": None, "idle": None, "ts": None}

    def _read_cpu_percent_procstat() -> float | None:
        """
        "Real" CPU% from /proc/stat delta.
        Returns percent usage since last call (needs 2 samples).
        """
        try:
            p = "/proc/stat"
            if not os.path.exists(p):
                return None
            first = Path(p).read_text(encoding="utf-8", errors="ignore").splitlines()[0]
            # cpu  user nice system idle iowait irq softirq steal guest guest_nice
            parts = first.split()
            if len(parts) < 5 or parts[0] != "cpu":
                return None
            nums = [int(x) for x in parts[1:]]
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total = sum(nums)

            last_total = _procstat_last["total"]
            last_idle = _procstat_last["idle"]
            _procstat_last["total"] = total
            _procstat_last["idle"] = idle
            _procstat_last["ts"] = time.time()

            if last_total is None or last_idle is None:
                return None
            dt_total = total - last_total
            dt_idle = idle - last_idle
            if dt_total <= 0:
                return None
            usage = (dt_total - dt_idle) / dt_total * 100.0
            return round(max(0.0, min(100.0, usage)), 1)
        except Exception:
            return None

    def _disk_usage(path: str) -> dict | None:
        try:
            usage = shutil.disk_usage(path)
            used = usage.used
            total = usage.total
            free = usage.free
            pct = round((used / total) * 100.0, 1) if total else None
            return {"path": path, "total": total, "used": used, "free": free, "used_percent": pct}
        except Exception:
            return None

    def _read_display_status() -> dict:
        """
        Read actual DRM/KMS output mode from Linux sysfs.
        Returns best-effort data for dashboard display metrics.
        """
        result = {
            "current_resolution": None,
            "connector": None,
            "connected": False,
        }
        try:
            drm_root = Path("/sys/class/drm")
            if not drm_root.exists():
                return result

            connectors = [
                p for p in drm_root.glob("card*-*")
                if p.is_dir() and (p / "status").exists()
            ]
            connectors.sort(key=lambda p: ("HDMI" not in p.name.upper(), p.name))

            for conn in connectors:
                try:
                    status = (conn / "status").read_text(encoding="utf-8", errors="ignore").strip().lower()
                except Exception:
                    status = ""
                if status != "connected":
                    continue

                result["connected"] = True
                result["connector"] = conn.name

                mode = ""
                try:
                    mode = (conn / "mode").read_text(encoding="utf-8", errors="ignore").strip()
                except Exception:
                    mode = ""
                if mode:
                    result["current_resolution"] = mode
                    return result

                try:
                    modes = (conn / "modes").read_text(encoding="utf-8", errors="ignore").splitlines()
                    if modes:
                        result["current_resolution"] = modes[0].strip() or None
                except Exception:
                    pass
                return result
        except Exception:
            return result
        return result

    def _amixer_available() -> bool:
        try:
            subprocess.run(
                ["amixer", "--version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=AMIXER_TIMEOUT_SEC,
            )
            return True
        except Exception:
            return False

    def _read_pi_hdmi_card_ids() -> list[int]:
        """
        Raspberry Pi: HDMI audio is on vc4hdmi0 / vc4hdmi1 (cards 1 and 2 on many images).
        /proc/asound/cards is the most reliable way to get the right card index.
        """
        ids: list[int] = []
        try:
            p = Path("/proc/asound/cards")
            if not p.exists():
                return ids
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                m = re.match(r"^\s*(\d+)\s+\[([^\]]+)\]", line)
                if not m:
                    continue
                cid = int(m.group(1))
                br = (m.group(2) or "").lower()
                if "vc4hdmi" in br or "vc4-hdmi" in br or "vc4_hdmi" in br:
                    ids.append(cid)
        except Exception:
            return ids
        # De-dupe, stable order
        out: list[int] = []
        for i in ids:
            if i not in out:
                out.append(i)
        return out

    def _vc4hdmi_pcm_targets() -> list[tuple[int, str]]:
        """All Pi HDMI cards that expose a PCM simple control (both HDMI ports when present)."""
        out: list[tuple[int, str]] = []
        for cid in _read_pi_hdmi_card_ids():
            try:
                am_out = subprocess.check_output(
                    ["amixer", "-c", str(cid), "scontrols"],
                    text=True,
                    stderr=subprocess.STDOUT,
                    timeout=AMIXER_TIMEOUT_SEC,
                )
                names = re.findall(r"Simple mixer control '([^']+)'", am_out)
            except Exception:
                continue
            if "PCM" in names:
                out.append((cid, "PCM"))
        return out

    def _wpctl_available() -> bool:
        return shutil.which("wpctl") is not None

    def _wpctl_get_default_sink() -> dict:
        """
        PipeWire: default audio sink volume (when MPV/PipeWire route through it, amixer may not affect output).
        Returns { available, volume_percent, muted } or { available: False }.
        """
        if not _wpctl_available():
            return {"available": False, "volume_percent": None, "muted": None}
        try:
            out = subprocess.check_output(
                ["wpctl", "get", "@DEFAULT_AUDIO_SINK@"],
                text=True,
                stderr=subprocess.STDOUT,
                timeout=3.0,
            )
        except Exception:
            return {"available": False, "volume_percent": None, "muted": None}
        vol = None
        muted = None
        mv = re.search(r"Volume:\s*([0-9.]+)", out) or re.search(r"(\d+)\s*%", out)
        if mv:
            s = mv.group(1)
            try:
                v = float(s)
                vol = int(round(v * 100.0)) if v <= 1.5 else int(round(v))
            except ValueError:
                pass
        if re.search(r"Muted:\s*yes", out, re.I):
            muted = True
        elif re.search(r"Muted:\s*no", out, re.I):
            muted = False
        return {"available": True, "volume_percent": vol, "muted": muted}

    def _wpctl_set_default_sink(
        vol_pct: int | None = None,
        muted: bool | None = None,
    ) -> None:
        if not _wpctl_available():
            return
        try:
            if vol_pct is not None:
                v = int(max(0, min(100, int(vol_pct))))
                subprocess.run(
                    ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{v}%"],
                    check=False,
                    timeout=3.0,
                )
            if muted is not None:
                subprocess.run(
                    ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1" if muted else "0"],
                    check=False,
                    timeout=3.0,
                )
        except Exception:
            pass

    def _alsa_hdmi_has_simple_pcm() -> bool:
        """True if vc4hdmi* cards expose a PCM simple mixer (amixer scontrols is non-empty on Pi)."""
        return len(_vc4hdmi_pcm_targets()) > 0

    def _audio_path_is_mpv_direct_hdmi() -> bool:
        """
        True when the Pi exposes vc4hdmi* ALSA cards but no simple PCM mixers on them (Bookworm
        direct HDMI). Then the only meaningful volume is MPV's `volume` property — not card0
        Master / unrelated sinks (which caused a stuck dashboard, e.g. 77%).
        """
        if not _amixer_available():
            return False
        if _alsa_hdmi_has_simple_pcm():
            return False
        return len(_read_pi_hdmi_card_ids()) > 0

    def _audio_get_mpv() -> dict | None:
        """MPV software volume (0..100) when output bypasses amixer (common on Bookworm + direct HDMI)."""
        mgr = getattr(playback_service, "_mpv_manager", None) if playback_service else None
        if not mgr:
            return None
        try:
            env_ttl_raw = os.getenv("DSIGN_MPV_AUDIO_POLL_CACHE_SEC", "").strip()
            ttl = (
                float(env_ttl_raw)
                if env_ttl_raw
                else float(_mpv_audio_poll_cache_ttl_sec)
            )
        except ValueError:
            ttl = float(_mpv_audio_poll_cache_ttl_sec)
        ttl = max(2.0, min(120.0, ttl))

        now = time.time()
        with _mpv_audio_poll_cache_lock:
            cached = _mpv_audio_poll_cache.get("payload")
            ts = float(_mpv_audio_poll_cache.get("ts") or 0.0)
            if cached is not None and (now - ts) < ttl:
                return dict(cached)

        # Playlist EOF polling already hammers MPV IPC; avoid extra snapshots from dashboard status.
        if getattr(mgr, "_playback_session_active", False):
            return dict(cached) if cached is not None else None

        try:
            snap = mgr.get_properties_snapshot(["volume", "mute"], timeout=2.0)
        except Exception:
            return None
        if not snap:
            return None
        vraw = snap.get("volume")
        mraw = snap.get("mute")
        if vraw is None and mraw is None:
            return None

        try:
            vnum = int(round(float(vraw)))
        except (TypeError, ValueError):
            vnum = None

        if mraw is None:
            mdata = None
        elif isinstance(mraw, bool):
            mdata = mraw
        elif isinstance(mraw, (int, float)):
            mdata = bool(mraw)
        else:
            ms = str(mraw).strip().lower()
            mdata = ms in ("yes", "true", "1", "on")

        payload = {
            "available": True,
            "volume_percent": vnum,
            "muted": mdata,
        }
        try:
            with _mpv_audio_poll_cache_lock:
                _mpv_audio_poll_cache["payload"] = dict(payload)
                _mpv_audio_poll_cache["ts"] = now
        except Exception:
            pass
        return payload

    def _audio_set_mpv(volume_percent: int | None, muted: bool | None) -> None:
        try:
            mgr = getattr(playback_service, "_mpv_manager", None) if playback_service else None
            if not mgr:
                return
            if volume_percent is not None:
                v = float(max(0, min(100, int(volume_percent))))
                mgr._send_command({"command": ["set_property", "volume", v]}, timeout=2.0)
            if muted is not None:
                mgr._send_command(
                    {"command": ["set_property", "mute", "yes" if bool(muted) else "no"]},
                    timeout=2.0,
                )
            pm = getattr(playback_service, "_playlist_manager", None) if playback_service else None
            if pm is not None and volume_percent is not None and hasattr(pm, "try_clear_global_mute_on_volume"):
                pm.try_clear_global_mute_on_volume(volume_percent)
            if pm is not None and hasattr(pm, "reapply_effective_mute_to_mpv"):
                pm.reapply_effective_mute_to_mpv()
        except Exception:
            pass

    def _mpv_manager_available() -> bool:
        try:
            return getattr(playback_service, "_mpv_manager", None) is not None if playback_service else False
        except Exception:
            return False

    def _prefer_mpv_volume() -> bool:
        """When MPV drives ALSA directly, wpctl default sink is unrelated — prefer IPC volume/mute."""
        return os.getenv("DSIGN_PREFER_MPV_VOLUME", "1").strip().lower() in ("1", "true", "yes", "on")

    def _amixer_pick_control() -> tuple[int, str] | None:
        """
        Pick ALSA simple mixer control for global volume. On Pi HDMI the effective control is
        usually **PCM** on card **vc4hdmi0** — not a control whose *name* contains "HDMI".
        """
        now = time.time()
        with _amixer_pick_cache_lock:
            ver_ok = int(_amixer_pick_cache.get("v") or 0) == _amixer_pick_cache_version
            if (
                ver_ok
                and _amixer_pick_cache["value"] is not None
                and (now - float(_amixer_pick_cache["ts"] or 0.0)) < _amixer_pick_cache_ttl_sec
            ):
                return _amixer_pick_cache["value"]

        if not _amixer_available():
            with _amixer_pick_cache_lock:
                _amixer_pick_cache["value"] = None
                _amixer_pick_cache["ts"] = now
                _amixer_pick_cache["v"] = _amixer_pick_cache_version
            return None
        try:
            def read_scontrol_names(card: int) -> list[str]:
                out = subprocess.check_output(
                    ["amixer", "-c", str(card), "scontrols"],
                    text=True,
                    stderr=subprocess.STDOUT,
                    timeout=AMIXER_TIMEOUT_SEC,
                )
                return re.findall(r"Simple mixer control '([^']+)'", out)

            def try_card_ctl(card: int, ctl: str) -> tuple[int, str] | None:
                if not ctl:
                    return None
                try:
                    subprocess.check_output(
                        ["amixer", "-c", str(card), "sget", ctl],
                        text=True,
                        stderr=subprocess.STDOUT,
                        timeout=AMIXER_TIMEOUT_SEC,
                    )
                    return (card, ctl)
                except Exception:
                    return None

            # Optional override: DSIGN_ALSA_CARD=1 DSIGN_ALSA_CTL=PCM
            env_card = (os.getenv("DSIGN_ALSA_CARD") or "").strip()
            env_ctl = (os.getenv("DSIGN_ALSA_CTL") or "PCM").strip() or "PCM"
            if env_card.isdigit():
                picked = try_card_ctl(int(env_card), env_ctl)
                if picked:
                    with _amixer_pick_cache_lock:
                        _amixer_pick_cache["value"] = picked
                        _amixer_pick_cache["ts"] = now
                        _amixer_pick_cache["v"] = _amixer_pick_cache_version
                    return picked

            hdmi_card_ids = _read_pi_hdmi_card_ids()
            # Typical Pi4: 1=vc4hdmi0, 2=vc4hdmi1. Prefer first detected (HDMI-0) when active.
            card_order: list[int] = list(hdmi_card_ids) if hdmi_card_ids else [1, 2, 0, 3, 4, 5]

            picked: tuple[int, str] | None = None
            for card in card_order:
                try:
                    names = read_scontrol_names(card)
                except Exception:
                    continue
                if not names:
                    continue
                # VC4 HDMI: volume lives on "PCM" (aplay -L: hdmi:CARD=vc4hdmi0,...)
                if "PCM" in names:
                    picked = (card, "PCM")
                    break
                for n in names:
                    if "hdmi" in n.lower():
                        picked = (card, n)
                        break
                if picked is not None:
                    break

            if not picked:
                # Fallback: first matching name in preferred order on any card
                preferred = ["HDMI", "PCM", "Master", "Headphone", "Speaker", "Line", "Digital"]
                for card in range(0, 6):
                    try:
                        names = read_scontrol_names(card)
                    except Exception:
                        continue
                    for p in preferred:
                        if p in names:
                            picked = (card, p)
                            break
                    if picked:
                        break

            if picked:
                with _amixer_pick_cache_lock:
                    _amixer_pick_cache["value"] = picked
                    _amixer_pick_cache["ts"] = now
                    _amixer_pick_cache["v"] = _amixer_pick_cache_version
                return picked
        except Exception:
            with _amixer_pick_cache_lock:
                _amixer_pick_cache["value"] = None
                _amixer_pick_cache["ts"] = now
                _amixer_pick_cache["v"] = _amixer_pick_cache_version
            return None
        with _amixer_pick_cache_lock:
            _amixer_pick_cache["value"] = None
            _amixer_pick_cache["ts"] = now
            _amixer_pick_cache["v"] = _amixer_pick_cache_version
        return None

    def _amixer_sget_parsed(card: int, ctl: str) -> tuple[int | None, bool | None]:
        try:
            out = subprocess.check_output(
                ["amixer", "-c", str(card), "sget", ctl],
                text=True,
                stderr=subprocess.STDOUT,
                timeout=AMIXER_TIMEOUT_SEC,
            )
        except Exception:
            return (None, None)
        m_vol = re.search(r"\[(\d{1,3})%\]", out)
        m_mute = re.findall(r"\[(on|off)\]", out)
        vol = int(m_vol.group(1)) if m_vol else None
        umuted = (m_mute[-1] == "off") if m_mute else None
        return (vol, umuted)

    def _master_audio_state() -> dict:
        """
        Master volume from settings.json — single source of truth for dashboard and playback sync.
        """
        svc = settings_service
        if not svc:
            return {"available": False, "volume_percent": None, "muted": None}
        try:
            st = svc.load_settings()
            vol = int(round(float(st.get("volume", 80))))
            vol = max(0, min(100, vol))
            muted = bool(st.get("mute", False))
            path_ok = (
                _mpv_manager_available()
                or _amixer_available()
                or _wpctl_available()
            )
            return {
                "available": bool(path_ok),
                "volume_percent": vol,
                "muted": muted,
            }
        except Exception:
            return {"available": False, "volume_percent": None, "muted": None}

    def _cache_master_audio_state(state: dict) -> None:
        if not state or state.get("volume_percent") is None:
            return
        try:
            with _mpv_audio_poll_cache_lock:
                _mpv_audio_poll_cache["payload"] = {
                    "available": True,
                    "volume_percent": state.get("volume_percent"),
                    "muted": state.get("muted"),
                }
                _mpv_audio_poll_cache["ts"] = time.time()
        except Exception:
            pass

    def _audio_get() -> dict:
        """
        Global volume display for the dashboard:
        Master volume lives in settings.json (persisted by POST /api/system/audio).
        Playback applies the same value to MPV on each loadfile via _sync_settings_audio_to_mpv.
        """
        master = _master_audio_state()
        if master.get("volume_percent") is not None:
            if not master.get("available"):
                master = {**master, "available": True}
            return master

        # Legacy fallback when settings service is unavailable
        # 1) Real HDMI hardware mixers on Pi (rare on Bookworm; often empty)
        if _amixer_available() and _alsa_hdmi_has_simple_pcm():
            targs = _vc4hdmi_pcm_targets()
            vsum = 0
            vcount = 0
            m_any_off = False
            m_any = False
            for card, ctl in targs:
                v, m = _amixer_sget_parsed(card, ctl)
                if v is not None:
                    vsum += v
                    vcount += 1
                if m is not None:
                    m_any = True
                    if m:
                        m_any_off = True
            if vcount:
                return {
                    "available": True,
                    "volume_percent": int(round(vsum / vcount)),
                    "muted": m_any_off if m_any else None,
                }

        # After vc4hdmi hardware mixers: if signage MPV is running, its ao is often ALSA/PipeWire bypass.
        # Prefer MPV readback before wpctl so the dashboard matches audible output (x86 + --ao=alsa).
        if _prefer_mpv_volume() and _mpv_manager_available():
            mpv = _audio_get_mpv()
            if mpv:
                return mpv

        # 2) MPV is the real volume knob for `alsa/hdmi:CARD=vc4hdmi0` when vc4 has no scontrols
        if _audio_path_is_mpv_direct_hdmi():
            mpv = _audio_get_mpv()
            if mpv:
                return mpv
            # Do not fall through to card0 Master / unrelated sinks — that caused stuck ~77% UI.
            return {"available": False, "volume_percent": None, "muted": None}

        # 3) PipeWire (only when not in MPV-direct-HDMI mode, to avoid wrong default sink %)
        wp = _wpctl_get_default_sink()
        if wp.get("available") and (wp.get("volume_percent") is not None or wp.get("muted") is not None):
            return {"available": True, "volume_percent": wp.get("volume_percent"), "muted": wp.get("muted")}

        if not _amixer_available():
            mpv = _audio_get_mpv()
            return mpv if mpv else {"available": False, "volume_percent": None, "muted": None}

        picked = _amixer_pick_control()
        if not picked:
            mpv = _audio_get_mpv()
            return mpv if mpv else {"available": False, "volume_percent": None, "muted": None}
        v, m = _amixer_sget_parsed(picked[0], picked[1])
        if v is not None or m is not None:
            return {"available": True, "volume_percent": v, "muted": m}
        mpv = _audio_get_mpv()
        return mpv if mpv else {"available": True, "volume_percent": None, "muted": None}

    def _audio_set(volume_percent: int | None = None, muted: bool | None = None) -> dict:
        """
        Apply master volume: persist settings.json first, then hardware (MPV / ALSA / PipeWire).
        """
        if settings_service and (volume_percent is not None or muted is not None):
            try:
                settings_service.set_master_audio(
                    volume_percent=volume_percent,
                    muted=muted,
                )
            except Exception:
                pass

        use_pw = (os.getenv("DSIGN_USE_PIPEWIRE_AUDIO", "1").strip().lower() in ("1", "true", "yes", "on")) and _wpctl_available()
        v_pct = int(max(0, min(100, int(volume_percent)))) if volume_percent is not None else None

        alsa_targs: list[tuple[int, str]] = []
        if _amixer_available() and _alsa_hdmi_has_simple_pcm():
            alsa_targs = list(_vc4hdmi_pcm_targets())
        for card, ctl in alsa_targs:
            if v_pct is not None:
                subprocess.run(
                    ["amixer", "-c", str(card), "sset", ctl, f"{v_pct}%"],
                    check=False,
                    timeout=AMIXER_TIMEOUT_SEC,
                )
            if muted is not None:
                subprocess.run(
                    ["amixer", "-c", str(card), "sset", ctl, "mute" if muted else "unmute"],
                    check=False,
                    timeout=AMIXER_TIMEOUT_SEC,
                )

        if alsa_targs:
            _invalidate_system_status_cache()
            state = _audio_get()
            _cache_master_audio_state(state)
            return state

        if _prefer_mpv_volume() and _mpv_manager_available():
            _audio_set_mpv(v_pct, muted)
        elif use_pw:
            _wpctl_set_default_sink(vol_pct=v_pct, muted=muted)
        else:
            _audio_set_mpv(v_pct, muted)

        _invalidate_system_status_cache()
        state = _audio_get()
        _cache_master_audio_state(state)
        return state

    def _is_nmcli_available() -> bool:
        return shutil.which("nmcli") is not None

    def _run_nmcli(args: list[str], timeout_sec: int = 20) -> tuple[bool, str, str]:
        if not _is_nmcli_available():
            return False, "", "nmcli is not available"
        try:
            result = subprocess.run(
                ["nmcli", *args],
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
            return (
                result.returncode == 0,
                (result.stdout or "").strip(),
                (result.stderr or "").strip(),
            )
        except subprocess.TimeoutExpired:
            return False, "", "nmcli command timed out"
        except Exception as e:
            return False, "", str(e)

    def _split_nmcli_terse_line(line: str) -> list[str]:
        r"""
        Parse nmcli terse output where ':' is a delimiter and may be escaped as '\:'.
        """
        parts: list[str] = []
        current: list[str] = []
        escaped = False
        for ch in line:
            if escaped:
                current.append(ch)
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if ch == ":":
                parts.append("".join(current))
                current = []
                continue
            current.append(ch)
        parts.append("".join(current))
        return parts

    def _get_wifi_device_info() -> dict | None:
        ok, out, _ = _run_nmcli(["-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"])
        if not ok and not out:
            return None
        for raw_line in out.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = _split_nmcli_terse_line(line)
            while len(parts) < 4:
                parts.append("")
            device, dev_type, state, connection = parts[:4]
            if dev_type == "wifi":
                return {
                    "device": device.strip(),
                    "state": state.strip(),
                    "connection": connection.strip(),
                }
        return None

    def _get_ipv4_addresses() -> list[dict]:
        try:
            out = subprocess.check_output(
                ["ip", "-4", "-o", "addr", "show", "scope", "global"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=IP_ADDR_TIMEOUT_SEC,
            )
        except Exception:
            return []

        addresses: list[dict] = []
        for line in out.splitlines():
            # Example: "2: eth0    inet 192.168.1.20/24 brd ..."
            match = re.match(r"^\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)/(\d+)", line.strip())
            if not match:
                continue
            iface, ip_addr, prefix = match.groups()
            addresses.append(
                {
                    "interface": iface,
                    "ip": ip_addr,
                    "prefix": int(prefix),
                }
            )
        return addresses

    def _has_internet_connectivity(timeout_sec: float = 1.5) -> bool:
        # Fast outbound connectivity probe. If any public DNS endpoint is reachable, assume internet is up.
        probes = (("1.1.1.1", 53), ("8.8.8.8", 53), ("9.9.9.9", 53))
        for host, port in probes:
            try:
                with socket.create_connection((host, port), timeout=timeout_sec):
                    return True
            except OSError:
                continue
        return False

    def _collect_network_status() -> dict:
        wifi_info = _get_wifi_device_info()
        ip_addresses = _get_ipv4_addresses()
        primary_ip = next((item["ip"] for item in ip_addresses if item.get("ip")), None)
        has_ip = bool(primary_ip)
        internet_online = _has_internet_connectivity() if has_ip else False
        wifi_ssid = None
        if wifi_info:
            connection_name = wifi_info.get("connection")
            if connection_name and connection_name not in ("--", "N/A"):
                wifi_ssid = connection_name
        return {
            "internet_online": internet_online,
            "has_ip": has_ip,
            "primary_ip": primary_ip,
            "ip_addresses": ip_addresses,
            "wifi_supported": _is_nmcli_available(),
            "wifi_device": wifi_info.get("device") if wifi_info else None,
            "wifi_state": wifi_info.get("state") if wifi_info else None,
            "wifi_connected_ssid": wifi_ssid,
            "timestamp": int(time.time()),
        }

    def _scan_wifi_networks() -> list[dict]:
        ok, out, err = _run_nmcli(
            ["-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", "auto"],
            timeout_sec=25,
        )
        if not ok and not out:
            raise RuntimeError(err or "Failed to scan Wi-Fi networks")

        dedup: dict[str, dict] = {}
        for raw_line in out.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = _split_nmcli_terse_line(line)
            while len(parts) < 4:
                parts.append("")
            in_use_raw, ssid_raw, signal_raw, security_raw = parts[:4]
            ssid = ssid_raw.strip()
            if not ssid:
                continue
            try:
                signal = int(signal_raw)
            except Exception:
                signal = 0
            security = security_raw.strip()
            if security in ("", "--"):
                security = "open"
            candidate = {
                "ssid": ssid,
                "signal": max(0, min(signal, 100)),
                "security": security,
                "in_use": in_use_raw.strip() == "*",
            }
            existing = dedup.get(ssid)
            if (
                existing is None
                or candidate["in_use"] and not existing["in_use"]
                or candidate["signal"] > existing["signal"]
            ):
                dedup[ssid] = candidate

        networks = list(dedup.values())
        networks.sort(key=lambda item: (not item["in_use"], -item["signal"], item["ssid"].lower()))
        return networks

    def _connect_wifi(ssid: str, password: str | None = None, hidden: bool = False) -> tuple[bool, str]:
        command = ["device", "wifi", "connect", ssid]
        if password:
            command.extend(["password", password])
        if hidden:
            command.extend(["hidden", "yes"])
        wifi_info = _get_wifi_device_info()
        wifi_device = (wifi_info or {}).get("device")
        if wifi_device:
            command.extend(["ifname", wifi_device])

        ok, out, err = _run_nmcli(command, timeout_sec=45)
        message = out or err or "Failed to connect Wi-Fi network"
        return ok, message

    def _health_service_units() -> dict[str, str]:
        units = {
            "digital-signage": "digital-signage.service",
            "mpv": PlaybackConstants.mpv_systemd_unit(),
            "network-assistant": "dsign-network-assistant.service",
        }
        if PlaybackConstants.is_wayland_backend():
            units["compositor"] = PlaybackConstants.COMPOSITOR_SYSTEMD_UNIT
            units["logo"] = PlaybackConstants.LOGO_SYSTEMD_UNIT
        return units

    def _is_audio_playback_path(path: object) -> bool:
        if not path:
            return False
        ext = Path(str(path)).suffix.lower()
        return ext in PlaybackConstants.AUDIO_EXTENSIONS

    def _evaluate_health(
        playback: dict,
        display: dict,
        services: dict[str, dict],
    ) -> tuple[bool, list[str]]:
        issues: list[str] = []
        if not playback.get("socket_ok"):
            issues.append("mpv_socket_unavailable")
        if not display.get("connected"):
            issues.append("display_not_connected")
        signage = services.get("digital-signage") or {}
        if signage.get("active_state") != "active":
            issues.append("digital_signage_not_active")
        mpv = services.get("mpv") or {}
        if mpv.get("active_state") != "active":
            issues.append("mpv_not_active")
        if (
            playback.get("playback_session_active")
            and playback.get("vo_configured") is False
            and not _is_audio_playback_path(playback.get("path"))
        ):
            issues.append("vo_not_configured_during_playback")
        return (len(issues) == 0, issues)

    @api_bp.route('/health', methods=['GET'])
    @api_session_or_token_required
    def get_health():
        """
        Fleet/monitoring aggregate: playback IPC health + system/display/network/services.
        """
        try:
            now = time.time()
            with _health_cache_lock:
                cached = _health_cache.get("payload")
                ts = float(_health_cache.get("ts") or 0.0)
                if cached is not None and (now - ts) < _health_cache_ttl_sec:
                    return jsonify(cached)

            playback: dict = {}
            if playback_service is not None and hasattr(playback_service, "health_check"):
                try:
                    playback = playback_service.health_check() or {}
                except Exception as e:
                    playback = {"error": str(e)}

            display = _read_display_status()
            network = _collect_network_status()
            upload_folder = current_app.config.get("UPLOAD_FOLDER", "/var/lib/dsign/media")

            services_payload: dict[str, dict] = {}
            for short, unit in _health_service_units().items():
                st = _systemctl_unit_state(unit)
                services_payload[short] = {**st, "unit": unit}

            cache_state: dict = {}
            content_cache = services.get("content_cache")
            if content_cache is not None and hasattr(content_cache, "get_status_summary"):
                try:
                    cache_state = content_cache.get_status_summary() or {}
                except Exception:
                    cache_state = {}

            network_health = playback.pop("network_playback", None)
            if not isinstance(network_health, dict):
                network_health = {}

            healthy, health_issues = _evaluate_health(playback, display, services_payload)

            payload = {
                "success": True,
                "healthy": healthy,
                "health_issues": health_issues,
                "timestamp": int(now),
                "display_backend": PlaybackConstants.display_backend(),
                "playback": playback,
                "network_health": network_health,
                "system": {
                    "os": _os_linux_status(),
                    "cpu": {
                        "temp_c": _read_cpu_temp_c(),
                        "usage_percent": _read_cpu_percent_procstat(),
                        "load_percent": _read_cpu_load_percent(),
                    },
                    "storage": {
                        "root": _disk_usage("/"),
                        "media": _disk_usage(upload_folder),
                    },
                },
                "display": display,
                "network": network,
                "services": services_payload,
                "cache_state": cache_state,
            }
            with _health_cache_lock:
                _health_cache["payload"] = payload
                _health_cache["ts"] = now
            return jsonify(payload)
        except Exception as e:
            current_app.logger.error(f"Error getting health: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    def _with_server_time(payload):
        """Attach the current server clock to a system status payload.

        Time is injected after the cache lookup so the value is never stale
        even when the rest of the payload is served from cache.
        """
        try:
            from datetime import datetime
            block = {"epoch": time.time(), "iso": datetime.now().astimezone().isoformat(timespec="seconds")}
        except Exception:
            block = {"epoch": time.time(), "iso": ""}
        out = dict(payload)
        status = dict(out.get("status") or {})
        status["time"] = block
        out["status"] = status
        return out

    @api_bp.route('/system/status', methods=['GET'])
    @login_required
    def get_system_status():
        try:
            now = time.time()
            with _system_status_cache_lock:
                cached = _system_status_cache.get("payload")
                ts = float(_system_status_cache.get("ts") or 0.0)
                if cached is not None and (now - ts) < _system_status_cache_ttl_sec:
                    return jsonify(_with_server_time(cached))

            upload_folder = current_app.config.get("UPLOAD_FOLDER", "/var/lib/dsign/media")
            payload = {
                "success": True,
                "status": {
                    "storage": {
                        "root": _disk_usage("/"),
                        "media": _disk_usage(upload_folder),
                    },
                    "cpu": {
                        "temp_c": _read_cpu_temp_c(),
                        # Prefer procstat CPU% (delta) when available; fall back to loadavg-based estimate.
                        "usage_percent": _read_cpu_percent_procstat(),
                        "load_percent": _read_cpu_load_percent(),
                    },
                    "display": _read_display_status(),
                    "audio": _audio_get(),
                },
            }
            payload = _with_server_time(payload)
            with _system_status_cache_lock:
                _system_status_cache["payload"] = payload
                _system_status_cache["ts"] = now
            return jsonify(payload)
        except Exception as e:
            current_app.logger.error(f"Error getting system status: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/system/network/status', methods=['GET'])
    @login_required
    def get_network_status():
        try:
            now = time.time()
            with _network_status_cache_lock:
                cached = _network_status_cache.get("payload")
                ts = float(_network_status_cache.get("ts") or 0.0)
                if cached is not None and (now - ts) < _network_status_cache_ttl_sec:
                    return jsonify(cached)

            payload = {
                "success": True,
                "network": _collect_network_status(),
                "assistant": {
                    "boot_mode": _network_assistant_boot_mode(*_read_network_assistant_flags()),
                },
            }
            with _network_status_cache_lock:
                _network_status_cache["payload"] = payload
                _network_status_cache["ts"] = now
            return jsonify(payload)
        except Exception as e:
            current_app.logger.error(f"Error getting network status: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/system/services/status', methods=['GET'])
    @login_required
    def get_system_services_status():
        """
        Small allowlist of systemd services shown on Settings page.
        """
        try:
            now = time.time()
            with _svc_status_cache_lock:
                cached = _svc_status_cache.get("payload")
                ts = float(_svc_status_cache.get("ts") or 0.0)
                if cached is not None and (now - ts) < _svc_status_cache_ttl_sec:
                    return jsonify(cached)

            services_payload: dict[str, dict] = {}
            for short, unit in _svc_allowlist.items():
                st = _systemctl_unit_state(unit)
                services_payload[short] = {**st, "unit": unit}

            payload = {
                "success": True,
                "os": _os_linux_status(),
                "services": services_payload,
            }
            with _svc_status_cache_lock:
                _svc_status_cache["payload"] = payload
                _svc_status_cache["ts"] = now
            return jsonify(payload)
        except Exception as e:
            current_app.logger.error(f"Error getting services status: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/system/network/assistant', methods=['GET'])
    @login_required
    def get_network_assistant_settings():
        try:
            interactive, force_prompt, debug = _read_network_assistant_flags()
            boot_mode = _network_assistant_boot_mode(interactive, force_prompt, debug)
            return jsonify({
                "success": True,
                "boot_mode": boot_mode,
                "interactive_on_boot": interactive,
                "force_prompt_on_boot": force_prompt,
                "debug_on_boot": debug,
                "env_file": str(_netassist_env_path),
            })
        except Exception as e:
            current_app.logger.error(f"Error reading network assistant settings: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/system/network/assistant', methods=['POST'])
    @login_required
    def set_network_assistant_settings():
        try:
            if not _is_admin_user():
                return jsonify({"success": False, "error": "Unauthorized"}), 403
            data = request.get_json(silent=True) or {}
            boot_mode = str(data.get("boot_mode", "")).strip().lower()
            if boot_mode not in ("off", "auto", "force", "debug"):
                return jsonify({"success": False, "error": "boot_mode must be off, auto, force, or debug"}), 400
            interactive = boot_mode in ("auto", "force", "debug")
            force_prompt = boot_mode == "force"
            debug = boot_mode == "debug"
            status_display_sec = int(data.get("status_display_sec") or 10)
            _write_network_assistant_env(
                interactive,
                force_prompt,
                debug=debug,
                status_display_sec=status_display_sec,
            )

            systemctl = shutil.which("systemctl") or "/bin/systemctl"
            for cmd in (
                ["sudo", "-n", systemctl, "daemon-reload"],
                ["sudo", "-n", systemctl, "restart", "dsign-network-assistant.service"],
            ):
                try:
                    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=25.0)
                except FileNotFoundError:
                    return jsonify({"success": False, "error": "systemctl not found"}), 500
                except subprocess.TimeoutExpired:
                    return jsonify({"success": False, "error": "Timed out"}), 504
                except subprocess.CalledProcessError as e:
                    msg = (e.stderr or e.stdout or "").strip() or f"Command failed: {e.returncode}"
                    msg_l = msg.lower()
                    if (
                        "a terminal is required" in msg_l
                        or "password is required" in msg_l
                        or "interactive authentication is required" in msg_l
                    ):
                        msg = "sudoers not configured (NOPASSWD) for this action"
                    return jsonify({"success": False, "error": msg}), 403

            with _svc_status_cache_lock:
                _svc_status_cache["payload"] = None
                _svc_status_cache["ts"] = 0.0

            return jsonify({
                "success": True,
                "boot_mode": boot_mode,
                "interactive_on_boot": interactive,
                "force_prompt_on_boot": force_prompt,
                "debug_on_boot": debug,
            })
        except Exception as e:
            current_app.logger.error(f"Error saving network assistant settings: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/system/services/<string:service_key>/restart', methods=['POST'])
    @api_rate_limit(*RATE_LIMIT_SERVICE_RESTART, bucket="system_service_restart")
    @login_required
    def restart_system_service(service_key: str):
        try:
            if not _is_admin_user():
                return jsonify({"success": False, "error": "Unauthorized"}), 403
            unit = _svc_allowlist.get(str(service_key))
            if not unit:
                return jsonify({"success": False, "error": "Unknown service"}), 404
            # Requires sudoers: allow dsign to run `systemctl restart <unit>` without a password.
            # Use -n to avoid hanging / requiring a tty in web context.
            systemctl = shutil.which("systemctl") or "/bin/systemctl"
            cmd = ["sudo", "-n", systemctl, "restart", unit]
            mpv_mgr = None
            if service_key == "mpv" and playback_service is not None:
                mpv_mgr = getattr(playback_service, "_mpv_manager", None)
                if mpv_mgr is not None and hasattr(mpv_mgr, "mark_app_initiated_restart"):
                    mpv_mgr.mark_app_initiated_restart()
            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=20.0)
            except FileNotFoundError:
                return jsonify({"success": False, "error": "systemctl not found"}), 500
            except subprocess.TimeoutExpired:
                return jsonify({"success": False, "error": "Timed out"}), 504
            except subprocess.CalledProcessError as e:
                msg = (e.stderr or e.stdout or "").strip() or f"Command failed: {e.returncode}"
                msg_l = msg.lower()
                if (
                    "a terminal is required" in msg_l
                    or "password is required" in msg_l
                    or "interactive authentication is required" in msg_l
                ):
                    msg = "sudoers not configured (NOPASSWD) for this action"
                return jsonify({"success": False, "error": msg}), 403
            with _svc_status_cache_lock:
                _svc_status_cache["payload"] = None
                _svc_status_cache["ts"] = 0.0
            if service_key == "mpv" and playback_service is not None:
                def _recover_mpv_playback() -> None:
                    try:
                        playback_service.recover_after_mpv_systemd_restart()
                    except Exception as exc:
                        current_app.logger.warning(
                            "MPV service restart: playback recover failed",
                            exc_info=exc,
                        )

                Thread(target=_recover_mpv_playback, name="mpv-api-restart-recover", daemon=True).start()
            return jsonify({"success": True, "service": service_key, "unit": unit})
        except Exception as e:
            current_app.logger.error(f"Error restarting service {service_key}: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/system/reboot', methods=['POST'])
    @api_rate_limit(*RATE_LIMIT_SYSTEM_REBOOT, bucket="system_reboot")
    @login_required
    def system_reboot():
        try:
            if not _is_admin_user():
                return jsonify({"success": False, "error": "Unauthorized"}), 403
            # Requires sudoers: allow dsign to reboot without a password.
            cmd = ["sudo", "-n", "/sbin/reboot"]
            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=5.0)
            except FileNotFoundError:
                # Fallback
                try:
                    systemctl = shutil.which("systemctl") or "/bin/systemctl"
                    subprocess.run(["sudo", "-n", systemctl, "reboot"], check=True, capture_output=True, text=True, timeout=5.0)
                except Exception as e:
                    return jsonify({"success": False, "error": str(e)}), 500
            except subprocess.CalledProcessError as e:
                msg = (e.stderr or e.stdout or "").strip() or f"Command failed: {e.returncode}"
                msg_l = msg.lower()
                if (
                    "a terminal is required" in msg_l
                    or "password is required" in msg_l
                    or "interactive authentication is required" in msg_l
                ):
                    msg = "sudoers not configured (NOPASSWD) for this action"
                return jsonify({"success": False, "error": msg}), 403
            return jsonify({"success": True})
        except Exception as e:
            current_app.logger.error(f"Error rebooting system: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/system/network/wifi/scan', methods=['GET'])
    @login_required
    def scan_wifi_networks():
        if not _is_nmcli_available():
            return jsonify({
                "success": False,
                "error": "Wi-Fi management is unavailable on this device",
            }), 501
        try:
            networks = _scan_wifi_networks()
            return jsonify({
                "success": True,
                "networks": networks,
                "supports_hidden_network": True,
            })
        except Exception as e:
            current_app.logger.error(f"Error scanning Wi-Fi networks: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/system/network/wifi/setup-on-display', methods=['POST'])
    @login_required
    def wifi_setup_on_display():
        """Open the styled network setup modal on the HDMI/Wayland display (same screen as content)."""
        try:
            if not _is_admin_user():
                return jsonify({"success": False, "error": "Unauthorized"}), 403
            try:
                proc = subprocess.Popen(
                    ["sudo", "-n", "/usr/local/bin/dsign-netsetup-launch", "open"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                )
            except FileNotFoundError:
                return jsonify({"success": False, "error": "sudo not found"}), 500
            except Exception as e:
                return jsonify({"success": False, "error": str(e)}), 500
            time.sleep(0.8)
            if proc.poll() is not None and proc.returncode != 0:
                err = (proc.stderr.read() if proc.stderr else "").strip()
                return jsonify({"success": False, "error": err or f"exit {proc.returncode}"}), 500
            return jsonify({"success": True, "message": "Network setup opened on display"})
        except Exception as e:
            current_app.logger.error(f"Error starting network setup on display: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/system/network/wifi/connect', methods=['POST'])
    @login_required
    def connect_wifi_network():
        if not _is_nmcli_available():
            return jsonify({
                "success": False,
                "error": "Wi-Fi management is unavailable on this device",
            }), 501

        try:
            data = request.get_json(silent=True) or {}
            ssid = str(data.get("ssid", "")).strip()
            password_raw = data.get("password")
            password = str(password_raw) if password_raw is not None else None
            hidden = bool(data.get("hidden", False))

            if not ssid:
                return jsonify({
                    "success": False,
                    "error": "SSID is required",
                }), 400

            ok, message = _connect_wifi(ssid=ssid, password=password, hidden=hidden)
            if not ok:
                return jsonify({
                    "success": False,
                    "error": message,
                }), 400

            # Give NetworkManager a moment to apply IP and routes.
            time.sleep(1.0)
            status = _collect_network_status()
            return jsonify({
                "success": True,
                "message": message,
                "network": status,
            })
        except Exception as e:
            current_app.logger.error(f"Error connecting Wi-Fi: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    def _run_net_ipv4_helper(args: list[str], timeout_sec: int = 30) -> tuple[int, dict]:
        helper = "/usr/local/bin/dsign-net-ipv4"
        proc = subprocess.run(
            ["sudo", "-n", helper, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        raw = (proc.stdout or "").strip()
        payload = None
        for line in reversed(raw.splitlines()):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    payload = parsed
                    break
            except ValueError:
                continue
        if payload is None:
            err = (proc.stderr or raw or f"dsign-net-ipv4 exited with {proc.returncode}").strip()
            payload = {"success": False, "error": err}
        return proc.returncode, payload

    @api_bp.route('/system/network/ipv4', methods=['GET'])
    @login_required
    def get_network_ipv4():
        try:
            code, payload = _run_net_ipv4_helper(["status"], timeout_sec=20)
            return jsonify(payload), 200 if payload.get("success") else 500
        except FileNotFoundError:
            return jsonify({"success": False, "error": "dsign-net-ipv4 helper is not installed"}), 500
        except Exception as e:
            current_app.logger.error(f"Error reading IPv4 settings: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/system/network/ipv4', methods=['POST'])
    @login_required
    def apply_network_ipv4():
        if not _is_admin_user():
            return jsonify({"success": False, "error": "Unauthorized"}), 403
        try:
            data = request.get_json(silent=True) or {}
            method = str(data.get("method") or "auto").strip().lower()
            if method not in ("auto", "manual", "dhcp"):
                return jsonify({"success": False, "error": "Invalid method"}), 400
            try:
                timeout_sec = max(20, min(int(data.get("timeout") or 45), 120))
            except (TypeError, ValueError):
                return jsonify({"success": False, "error": "Invalid timeout"}), 400

            cmd_args = ["apply", "--method", "auto" if method == "dhcp" else method, "--timeout", str(timeout_sec)]
            if method in ("manual", "static"):
                cmd_args += [
                    "--address", str(data.get("address") or "").strip(),
                    "--prefix", str(data.get("prefix") or "").strip(),
                    "--gateway", str(data.get("gateway") or "").strip(),
                    "--dns", str(data.get("dns") or "").strip(),
                ]
            _code, payload = _run_net_ipv4_helper(cmd_args, timeout_sec=150)
            with _network_status_cache_lock:
                _network_status_cache["payload"] = None
                _network_status_cache["ts"] = 0.0
            status_code = 200 if payload.get("success") else (403 if payload.get("error") == "Unauthorized" else 400)
            return jsonify(payload), status_code
        except subprocess.TimeoutExpired:
            return jsonify({"success": False, "error": "Timed out applying IPv4 settings"}), 504
        except Exception as e:
            current_app.logger.error(f"Error applying IPv4 settings: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/system/network/ipv4/confirm', methods=['POST'])
    @login_required
    def confirm_network_ipv4():
        if not _is_admin_user():
            return jsonify({"success": False, "error": "Unauthorized"}), 403
        try:
            code, payload = _run_net_ipv4_helper(["confirm"], timeout_sec=15)
            return jsonify(payload), 200 if payload.get("success") else 500
        except Exception as e:
            current_app.logger.error(f"Error confirming IPv4 settings: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/system/network/ipv4/rollback', methods=['POST'])
    @login_required
    def rollback_network_ipv4():
        if not _is_admin_user():
            return jsonify({"success": False, "error": "Unauthorized"}), 403
        try:
            _code, payload = _run_net_ipv4_helper(["rollback"], timeout_sec=120)
            with _network_status_cache_lock:
                _network_status_cache["payload"] = None
                _network_status_cache["ts"] = 0.0
            return jsonify(payload), 200 if payload.get("success") else 400
        except Exception as e:
            current_app.logger.error(f"Error rolling back IPv4 settings: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/system/audio', methods=['POST'])
    @login_required
    def set_system_audio():
        try:
            data = request.get_json(silent=True) or {}
            vol = data.get("volume_percent")
            muted = data.get("muted")
            vol_i = int(vol) if vol is not None else None
            muted_b = bool(muted) if muted is not None else None
            state = _audio_set(volume_percent=vol_i, muted=muted_b)
            _invalidate_system_status_cache()
            return jsonify({"success": True, "audio": state})
        except Exception as e:
            current_app.logger.error(f"Error setting system audio: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/media/idle_logo_rotation', methods=['GET'])
    @login_required
    def get_idle_logo_rotation():
        try:
            cur = settings_service.load_settings() if settings_service else {}
            display = cur.get("display") if isinstance(cur.get("display"), dict) else {}
            rotate = int(display.get("idle_logo_rotate", 0) or 0)
            if rotate not in (0, 90, 180, 270):
                rotate = 0
            return jsonify({"success": True, "rotate": rotate})
        except Exception as e:
            current_app.logger.error(f"Error getting idle logo rotation: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/media/idle_logo_rotation', methods=['POST'])
    @login_required
    def set_idle_logo_rotation():
        try:
            data = request.get_json(silent=True) or {}
            rotate = int(data.get("rotate", 0) or 0)
            if rotate not in (0, 90, 180, 270):
                return jsonify({"success": False, "error": "Invalid rotation"}), 400

            if settings_service:
                cur = settings_service.load_settings()
                display = cur.get("display") if isinstance(cur.get("display"), dict) else {}
                display["idle_logo_rotate"] = rotate
                cur["display"] = display
                settings_service.save_settings(cur)

            # Apply immediately (best-effort) by reloading idle logo and setting rotation.
            try:
                playback_service.restart_idle_logo(rotate=rotate)
            except Exception:
                pass

            return jsonify({"success": True, "rotate": rotate})
        except Exception as e:
            current_app.logger.error(f"Error setting idle logo rotation: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    # ======================
    # MPV Settings (/api/settings)
    # ======================
    @api_bp.route('/settings/schema', methods=['GET'])
    @login_required
    def get_settings_schema():
        try:
            return jsonify({
                'success': True,
                'schema': MPV_SETTINGS_SCHEMA
            })
        except Exception as e:
            current_app.logger.error(f"Error getting settings schema: {str(e)}")
            return jsonify({
                'success': False,
                'error': 'Failed to load settings schema'
            }), 500

    @api_bp.route('/settings/current', methods=['GET'])
    @login_required
    def get_current_settings():
        try:
            settings = settings_service.get_current_settings()
            profile = None
            
            # Get current profile if available
            if settings.get('profile_id'):
                profile = db.session.query(PlaybackProfile).get(settings['profile_id'])
            
            return jsonify({
                'success': True,
                'settings': settings,
                'profile': {
                    'id': profile.id if profile else None,
                    'name': profile.name if profile else None,
                    'type': profile.profile_type if profile else None
                }
            })
        except Exception as e:
            current_app.logger.error(f"Error getting current settings: {str(e)}")
            return jsonify({
                'success': False,
                'error': str(e)
            }), 500

    # ------------------------------------------------------------------
    # Primakov console bridge (external signage console integration)
    # ------------------------------------------------------------------
    _primakov_env_path = Path(os.environ.get("DSIGN_DATA_DIR", "/var/lib/dsign")) / "config" / "primakov.env"
    _primakov_device_path = Path(os.environ.get("DSIGN_DATA_DIR", "/var/lib/dsign")) / "config" / "primakov-device.json"

    def _read_primakov_env() -> dict:
        data = {}
        try:
            for line in _primakov_env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                data[k.strip()] = v.strip().strip('"').strip("'")
        except OSError:
            pass
        return data

    def _read_primakov_device() -> dict:
        try:
            return json.loads(_primakov_device_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    @api_bp.route('/primakov/status', methods=['GET'])
    @login_required
    def primakov_status():
        try:
            if not _is_admin_user():
                return jsonify({"success": False, "error": "Unauthorized"}), 403
            env = _read_primakov_env()
            device = _read_primakov_device()
            configured = bool((env.get("CONSOLE_URL") or "").strip() and (env.get("PLAYER_KEY") or "").strip())
            return jsonify({
                "success": True,
                "enabled": str(env.get("ENABLED", "0")).lower() in ("1", "true", "yes", "on"),
                "configured": configured,
                "console_url": env.get("CONSOLE_URL") or "",
                "has_key": bool(env.get("PLAYER_KEY")),
                "registered": bool(device.get("guid")),
                "guid": device.get("guid") or "",
                "playlist_id": device.get("playlist_id"),
                "playlist_name": device.get("playlist_name") or "",
                "override": bool(device.get("override")),
                "last_error": device.get("last_error") or "",
                "applied_revision": device.get("applied_revision"),
            })
        except Exception as e:
            current_app.logger.error(f"Primakov status error: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/primakov/apply', methods=['POST'])
    @login_required
    def primakov_apply():
        try:
            if not _is_admin_user():
                return jsonify({"success": False, "error": "Unauthorized"}), 403
            data = request.get_json(silent=True) or {}
            enabled = bool(data.get("enabled"))
            console_url = str(data.get("console_url") or "").strip().rstrip("/")
            player_key = str(data.get("player_key") or "").strip()
            if enabled:
                if not console_url.startswith(("http://", "https://")):
                    return jsonify({"success": False, "error": "Invalid console URL"}), 400
                if not player_key:
                    return jsonify({"success": False, "error": "PlayerKey is required"}), 400
            existing = _read_primakov_env()
            if not player_key:
                player_key = existing.get("PLAYER_KEY") or ""  # keep the stored key when the field is left blank
            text = (
                f"ENABLED={'1' if enabled else '0'}\n"
                f"CONSOLE_URL={console_url or (existing.get('CONSOLE_URL') or '')}\n"
                f"PLAYER_KEY={player_key}\n"
                f"POLL_SEC={existing.get('POLL_SEC') or '10'}\n"
            )
            _primakov_env_path.parent.mkdir(parents=True, exist_ok=True)
            _primakov_env_path.write_text(text, encoding="utf-8")
            try:
                os.chmod(_primakov_env_path, 0o600)
            except OSError:
                pass
            if not enabled:
                # Clean disconnect: release the screen if the managed
                # playlist is still on air, so the box returns to its
                # normal schedule/idle instead of frozen console content.
                try:
                    device = _read_primakov_device()
                    managed_pid = device.get("playlist_id")
                    if managed_pid and playback_service is not None:
                        status = playback_service.get_status() or {}
                        if str(status.get("playlist_id")) == str(managed_pid):
                            enqueue = getattr(playback_service, "enqueue_stop", None)
                            if callable(enqueue):
                                enqueue(source="manual")
                            else:
                                playback_service.stop(source="manual")
                except Exception:
                    pass
            return jsonify({"success": True, "saved": True})
        except Exception as e:
            current_app.logger.error(f"Primakov apply error: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/primakov/reset', methods=['POST'])
    @login_required
    def primakov_reset():
        try:
            if not _is_admin_user():
                return jsonify({"success": False, "error": "Unauthorized"}), 403
            try:
                _primakov_device_path.unlink(missing_ok=True)
            except OSError:
                pass
            return jsonify({"success": True, "reset": True})
        except Exception as e:
            current_app.logger.error(f"Primakov reset error: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/settings/update', methods=['POST'])
    @login_required
    def update_settings():
        try:
            data = request.get_json()
            if not data:
                return jsonify({
                    'success': False,
                    'error': 'No data provided'
                }), 400

            # Validate and update settings
            success = settings_service.update_mpv_settings(
                data,
                profile_type=data.get('profile_type'),
                playlist_id=data.get('playlist_id')
            )

            if success:
                return jsonify({'success': True})
            else:
                return jsonify({
                    'success': False,
                    'error': 'Failed to update settings'
                }), 500

        except Exception as e:
            current_app.logger.error(f"Error updating settings: {str(e)}")
            return jsonify({
                'success': False,
                'error': str(e)
            }), 500

    @api_bp.route('/settings/player_label', methods=['POST'])
    @login_required
    def save_player_label():
        if not _is_admin_user():
            return jsonify({'success': False, 'error': 'Unauthorized'}), 403
        try:
            data = request.get_json(silent=True) or {}
            updated = settings_service.set_player_label(data.get('player_label', ''))
            label = (updated.get('display') or {}).get('player_label', '')
            return jsonify({'success': True, 'player_label': label})
        except Exception as e:
            current_app.logger.error(f"Error saving player label: {str(e)}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @api_bp.route('/settings/mpv/global', methods=['POST'])
    @login_required
    def save_global_mpv():
        """
        Persist advanced MPV options in settings.json (mpv) and apply to the running player.
        """
        try:
            data = request.get_json(silent=True) or {}
            mpv_mgr = getattr(playback_service, '_mpv_manager', None) if playback_service else None
            ok = settings_service.save_global_mpv_and_apply(data, mpv_mgr)
            if ok:
                return jsonify({'success': True})
            return jsonify({'success': False, 'error': 'Failed to save MPV settings'}), 500
        except Exception as e:
            current_app.logger.error(f"Error saving global MPV settings: {str(e)}")
            return jsonify({'success': False, 'error': str(e)}), 500

    @api_bp.route('/settings/display/apply', methods=['POST'])
    @login_required
    def apply_display_mode():
        """
        Apply display output preset via /usr/local/bin/dsign-display-apply (sudo).
        On x86 applies EDID override and reloads the compositor without reboot;
        on Raspberry Pi updates boot config and reboots (unless reboot=false).
        """
        try:
            if not (getattr(current_user, "is_admin", False) or current_user.username == "admin"):
                return jsonify({"success": False, "error": "Unauthorized"}), 403

            data = request.get_json(silent=True) or {}
            preset = data.get("preset", "auto")
            reboot = bool(data.get("reboot", True))
            if preset not in {"auto", "1080p60", "4k30", "4k60"}:
                return jsonify({"success": False, "error": "Invalid preset"}), 400

            connector = data.get("connector")
            if connector is not None:
                connector = str(connector).strip()
                if connector and not re.fullmatch(r"(?:HDMI-A|DP)-\d+", connector):
                    return jsonify({"success": False, "error": "Invalid connector"}), 400

            # No-op when nothing changed: re-applying the same preset/connector
            # would only reload the compositor (a visible HDMI re-handshake on
            # the panel) for zero effect. State file is written by
            # dsign-display-apply on every real apply.
            try:
                state_path = Path(os.environ.get("DSIGN_DISPLAY_STATE", "/etc/dsign/display-mode.json"))
                cur = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
                cur_connector = cur.get("connector") or None
                if str(cur.get("preset") or "") == preset and cur_connector == (connector or None):
                    settings_service.set_display_mode_preset(preset)
                    settings_service.set_display_connector(connector or None)
                    return jsonify({
                        "success": True,
                        "unchanged": True,
                        "preset": preset,
                        "connector": connector or "",
                    })
            except Exception:
                pass

            # Persist selection in settings.json (so UI shows it even before reboot)
            settings_service.set_display_mode_preset(preset)
            settings_service.set_display_connector(connector or None)

            helper = "/usr/local/bin/dsign-display-apply"
            cmd = ["sudo", "-n", helper, preset]
            if connector:
                cmd += ["--connector", connector]
            if not reboot:
                cmd.append("--no-reboot")

            try:
                subprocess.run(
                    cmd,
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=DISPLAY_APPLY_TIMEOUT_SEC,
                )
            except FileNotFoundError:
                return jsonify({
                    "success": False,
                    "error": f"Helper script not found: {helper}"
                }), 500
            except subprocess.TimeoutExpired:
                return jsonify({
                    "success": False,
                    "error": "Timed out applying display preset",
                }), 504
            except subprocess.CalledProcessError as e:
                # sudo missing permissions / helper error
                msg = (e.stderr or e.stdout or "").strip() or f"Command failed: {e.returncode}"
                return jsonify({
                    "success": False,
                    "error": msg
                }), 403

            current_app.logger.info(
                "Display mode preset apply requested",
                extra={"operation": "DisplayModeApply", "preset": preset, "reboot": reboot}
            )

            return jsonify({"success": True, "preset": preset, "reboot": reboot})
        except Exception as e:
            current_app.logger.error(f"Error applying display mode: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/settings/preview/auto', methods=['POST'])
    @login_required
    def set_auto_preview_timer():
        """
        Configure screenshot.timer interval:
        - Off
        - 5 / 10 / 15 minutes
        Applies via helper script (sudo) and stores preference in settings.json.
        """
        try:
            if not (getattr(current_user, "is_admin", False) or current_user.username == "admin"):
                return jsonify({"success": False, "error": "Unauthorized"}), 403

            data = request.get_json(silent=True) or {}
            interval_sec = int(data.get("interval_sec", 0) or 0)
            if interval_sec not in {0, 300, 600, 900}:
                return jsonify({"success": False, "error": "Invalid interval"}), 400

            # Persist to settings.json so UI reflects desired state.
            settings_service.set_preview_auto_interval_sec(interval_sec)

            helper = "/usr/local/bin/dsign-preview-timer"
            cmd = (
                ["sudo", "-n", helper, "off"]
                if interval_sec == 0
                else ["sudo", "-n", helper, "set", str(interval_sec)]
            )
            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=30.0)
            except FileNotFoundError:
                return jsonify({"success": False, "error": f"Helper script not found: {helper}"}), 500
            except subprocess.TimeoutExpired:
                return jsonify({"success": False, "error": "Timed out applying preview timer"}), 504
            except subprocess.CalledProcessError as e:
                msg = (e.stderr or e.stdout or "").strip() or f"Command failed: {e.returncode}"
                msg_l = msg.lower()
                if (
                    "a terminal is required" in msg_l
                    or "password is required" in msg_l
                    or "interactive authentication is required" in msg_l
                    or "missing line terminator" in msg_l
                ):
                    msg = (
                        "sudoers not configured for preview timer "
                        "(deploy /etc/sudoers.d/dsign-preview-timer and fix /etc/sudoers.d/dsign-systemctl)"
                    )
                return jsonify({"success": False, "error": msg}), 403

            return jsonify({"success": True, "interval_sec": interval_sec})
        except Exception as e:
            current_app.logger.error(f"Error updating preview timer: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/settings/transcode/apply', methods=['POST'])
    @login_required
    def apply_transcode_settings():
        """Enable/disable upload-time transcoding and persist settings.json."""
        try:
            if not (getattr(current_user, "is_admin", False) or current_user.username == "admin"):
                return jsonify({"success": False, "error": "Unauthorized"}), 403

            data = request.get_json(silent=True) or {}
            enabled = bool(data.get("enabled", False))
            resolution = str(data.get("resolution", "1920x1080"))
            fps = int(data.get("fps", 25))
            settings_service.set_transcode_settings(enabled=enabled, resolution=resolution, fps=fps)
            return jsonify({"success": True, "enabled": enabled, "resolution": resolution, "fps": fps})
        except ValueError as e:
            return jsonify({"success": False, "error": str(e)}), 400
        except Exception as e:
            current_app.logger.error(f"Error applying transcode settings: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/settings/timezones', methods=['GET'])
    @login_required
    def list_schedule_timezones():
        try:
            from dsign.services.schedule_time import SCHEDULE_TIMEZONE_OPTIONS

            return jsonify({
                "success": True,
                "timezones": list(SCHEDULE_TIMEZONE_OPTIONS),
            })
        except Exception as e:
            current_app.logger.error(f"Error listing timezones: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/settings/schedule-time', methods=['POST'])
    @login_required
    def save_schedule_time_settings():
        """Save timezone + NTP server for schedule engine (D2.4)."""
        try:
            if not (getattr(current_user, "is_admin", False) or current_user.username == "admin"):
                return jsonify({"success": False, "error": "Unauthorized"}), 403

            data = request.get_json(silent=True) or {}
            timezone = data.get("timezone")
            ntp_server = data.get("ntp_server")
            if timezone is None and ntp_server is None:
                return jsonify({"success": False, "error": "timezone or ntp_server required"}), 400

            payload = settings_service.set_schedule_time_settings(
                timezone=timezone,
                ntp_server=ntp_server,
            )
            return jsonify({"success": True, **payload})
        except ValueError as e:
            return jsonify({"success": False, "error": str(e)}), 400
        except Exception as e:
            current_app.logger.error(f"Error saving schedule time settings: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/system/ntp/sync', methods=['POST'])
    @login_required
    def system_ntp_sync():
        """Best-effort one-shot NTP sync (D2.4 §9)."""
        try:
            if not (getattr(current_user, "is_admin", False) or current_user.username == "admin"):
                return jsonify({"success": False, "error": "Unauthorized"}), 403

            data = request.get_json(silent=True) or {}
            ntp_server = data.get("ntp_server")
            if not ntp_server:
                settings = settings_service.load_settings()
                ntp_server = settings.get("ntp_server", "pool.ntp.org")

            from dsign.services.ntp_sync import force_ntp_sync

            result = force_ntp_sync(ntp_server)
            status = 200 if result.get("success") else 503
            return jsonify({"success": bool(result.get("success")), **result}), status
        except Exception as e:
            current_app.logger.error(f"Error during NTP sync: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    # ======================
    # Playback Profiles (/api/profiles)
    # ======================
    @api_bp.route('/profiles', methods=['GET'])
    @login_required
    def get_profiles():
        try:
            profiles = db.session.query(PlaybackProfile).all()
            return jsonify({
                'success': True,
                'profiles': [{
                    'id': p.id,
                    'name': p.name,
                    'type': p.profile_type,
                    'settings': p.settings
                } for p in profiles]
            })
        except Exception as e:
            current_app.logger.error(f"Error getting profiles: {str(e)}")
            return jsonify({
                'success': False,
                'error': str(e)
            }), 500

    @api_bp.route('/profiles', methods=['POST'])
    @login_required
    def create_profile():
        try:
            data = request.get_json()
            if not data or 'name' not in data or 'type' not in data:
                return jsonify({
                    'success': False,
                    'error': 'Missing required fields'
                }), 400

            # Validate profile type
            if data['type'] not in ['idle', 'playlist']:
                return jsonify({
                    'success': False,
                    'error': 'Invalid profile type'
                }), 400

            # Create new profile
            profile = PlaybackProfile(
                name=data['name'],
                profile_type=data['type'],
                settings=data.get('settings', {})
            )
            db.session.add(profile)
            db.session.commit()

            return jsonify({
                'success': True,
                'profile_id': profile.id
            }), 201

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error creating profile: {str(e)}")
            return jsonify({
                'success': False,
                'error': str(e)
            }), 500

    @api_bp.route('/profiles/<int:profile_id>', methods=['DELETE'])
    @login_required
    def delete_profile(profile_id):
        try:
            profile = db.session.query(PlaybackProfile).get(profile_id)
            if not profile:
                return jsonify({
                    'success': False,
                    'error': 'Profile not found'
                }), 404

            # Remove any assignments first
            db.session.query(PlaylistProfileAssignment).filter_by(
                profile_id=profile_id
            ).delete()

            db.session.delete(profile)
            db.session.commit()

            return jsonify({'success': True})

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error deleting profile: {str(e)}")
            return jsonify({
                'success': False,
                'error': str(e)
            }), 500

    @api_bp.route('/profiles/assign', methods=['POST'])
    @login_required
    def assign_profile():
        try:
            data = request.get_json()
            if not data or 'playlist_id' not in data:
                return jsonify({
                    'success': False,
                    'error': 'Missing playlist_id'
                }), 400

            # Remove existing assignment if exists
            db.session.query(PlaylistProfileAssignment).filter_by(
                playlist_id=data['playlist_id']
            ).delete()

            # Add new assignment if profile_id provided
            if data.get('profile_id'):
                # Verify profile exists
                profile = db.session.query(PlaybackProfile).get(data['profile_id'])
                if not profile or profile.profile_type != 'playlist':
                    return jsonify({
                        'success': False,
                        'error': 'Invalid playlist profile'
                    }), 400

                assignment = PlaylistProfileAssignment(
                    playlist_id=data['playlist_id'],
                    profile_id=data['profile_id']
                )
                db.session.add(assignment)

            db.session.commit()

            # Notify clients of the change
            if socketio:
                socketio.emit('profile_assignment_changed', {
                    'playlist_id': data['playlist_id'],
                    'profile_id': data.get('profile_id')
                })

            return jsonify({'success': True})

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error assigning profile: {str(e)}")
            return jsonify({
                'success': False,
                'error': str(e)
            }), 500

    @api_bp.route('/profiles/apply/<int:profile_id>', methods=['POST'])
    @login_required
    def apply_profile(profile_id):
        try:
            profile = db.session.query(PlaybackProfile).get(profile_id)
            if not profile:
                return jsonify({
                    'success': False,
                    'error': 'Profile not found'
                }), 404

            # Apply profile settings
            settings_service.apply_profile(profile.settings)

            # Update current profile reference
            settings_service.update_current_profile(profile_id)

            return jsonify({
                'success': True,
                'profile_id': profile_id
            })

        except Exception as e:
            current_app.logger.error(f"Error applying profile: {str(e)}")
            return jsonify({
                'success': False,
                'error': str(e)
            }), 500

    @api_bp.route('/profiles/assignments', methods=['GET'])
    @login_required
    def get_profile_assignments():
        try:
            assignments = db.session.query(PlaylistProfileAssignment).all()
            return jsonify({
                "success": True,
                "assignments": {a.playlist_id: a.profile_id for a in assignments}
            })
        except Exception as e:
            current_app.logger.error(f"Error getting assignments: {str(e)}")
            return jsonify({
                "success": False,
                "error": "Failed to load assignments"
            }), 500

    # ======================
    # Schedule (D2.1 — CRUD + week/now peek; engine in D2.2)
    # ======================
    def _trigger_schedule_evaluate() -> None:
        """Apply schedule after rule mutations without blocking the HTTP response."""
        if not playback_service:
            return
        if hasattr(playback_service, "enqueue_schedule_evaluate"):
            playback_service.enqueue_schedule_evaluate(ignore_manual=False)
            return
        engine = getattr(playback_service, "_schedule_engine", None)
        if engine is None or not hasattr(engine, "evaluate_and_apply"):
            return
        app = current_app._get_current_object()

        def _run() -> None:
            try:
                with app.app_context():
                    engine.evaluate_and_apply()
            except Exception as exc:
                app.logger.error(
                    "Schedule evaluate after mutation failed: %s",
                    exc,
                    exc_info=True,
                )

        Thread(target=_run, name="schedule-evaluate", daemon=True).start()

    @api_bp.route('/schedule/rules', methods=['GET'])
    @api_session_or_token_required
    def list_schedule_rules():
        if not schedule_service:
            return jsonify({"success": False, "error": "Schedule service unavailable"}), 503
        try:
            rules = [schedule_service.rule_to_dict(r) for r in schedule_service.list_rules()]
            return jsonify({"success": True, "rules": rules})
        except Exception as e:
            current_app.logger.error(f"Error listing schedule rules: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/schedule/rules', methods=['POST'])
    @api_session_or_token_required
    def create_schedule_rule():
        if not schedule_service:
            return jsonify({"success": False, "error": "Schedule service unavailable"}), 503
        try:
            from dsign.services.schedule_service import ScheduleValidationError

            data = request.get_json(silent=True) or {}
            rule = schedule_service.create_rule(data)
            payload = schedule_service.rule_to_dict(rule)
            _trigger_schedule_evaluate()
            return jsonify({"success": True, "rule": payload}), 201
        except ScheduleValidationError as e:
            return jsonify({"success": False, "error": str(e)}), 400
        except Exception as e:
            current_app.logger.error(f"Error creating schedule rule: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/schedule/rules/batch', methods=['POST'])
    @api_session_or_token_required
    def batch_schedule_rules():
        if not schedule_service:
            return jsonify({"success": False, "error": "Schedule service unavailable"}), 503
        try:
            data = request.get_json(silent=True) or {}
            result = schedule_service.batch_mutate(
                create=data.get("create"),
                update=data.get("update"),
                archive=data.get("archive"),
            )
            if result.get("created") or result.get("updated") or result.get("archived"):
                _trigger_schedule_evaluate()
            status = 200 if result.get("success") else 207
            return jsonify({"success": bool(result.get("success")), **result}), status
        except Exception as e:
            current_app.logger.error(f"Error batch schedule mutate: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/schedule/rules/<int:rule_id>', methods=['PUT'])
    @api_session_or_token_required
    def update_schedule_rule(rule_id: int):
        if not schedule_service:
            return jsonify({"success": False, "error": "Schedule service unavailable"}), 503
        try:
            from dsign.services.schedule_service import ScheduleValidationError

            data = request.get_json(silent=True) or {}
            rule = schedule_service.update_rule(rule_id, data)
            payload = schedule_service.rule_to_dict(rule)
            _trigger_schedule_evaluate()
            return jsonify({"success": True, "rule": payload})
        except ScheduleValidationError as e:
            msg = str(e)
            status = 404 if msg == "rule not found" else 400
            return jsonify({"success": False, "error": msg}), status
        except Exception as e:
            current_app.logger.error(f"Error updating schedule rule {rule_id}: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/schedule/rules/<int:rule_id>/archive', methods=['PATCH'])
    @api_session_or_token_required
    def archive_schedule_rule(rule_id: int):
        if not schedule_service:
            return jsonify({"success": False, "error": "Schedule service unavailable"}), 503
        try:
            from dsign.services.schedule_service import ScheduleValidationError

            rule = schedule_service.archive_rule(rule_id)
            payload = schedule_service.rule_to_dict(rule)
            _trigger_schedule_evaluate()
            return jsonify({"success": True, "rule": payload})
        except ScheduleValidationError as e:
            return jsonify({"success": False, "error": str(e)}), 404
        except Exception as e:
            current_app.logger.error(f"Error archiving schedule rule {rule_id}: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/schedule/rules/<int:rule_id>/toggle', methods=['PATCH'])
    @api_session_or_token_required
    def toggle_schedule_rule(rule_id: int):
        if not schedule_service:
            return jsonify({"success": False, "error": "Schedule service unavailable"}), 503
        try:
            from dsign.models import PlaybackStatus
            from dsign.services.schedule_service import ScheduleValidationError

            rule = schedule_service.toggle_rule(rule_id)
            payload = schedule_service.rule_to_dict(rule)
            # Pausing the on-air rule must stop mpv even if source drifted to manual
            # (Stop race) — plain evaluate would no-op on source=manual.
            force_stop = False
            if not bool(getattr(rule, "enabled", True)):
                try:
                    row = db.session.query(PlaybackStatus).get(1)
                    if row is not None and row.rule_id is not None and int(row.rule_id) == int(rule_id):
                        force_stop = True
                    elif row is not None and str(row.source or "") == "schedule":
                        force_stop = True
                except Exception:
                    force_stop = False
            if force_stop and playback_service and hasattr(playback_service, "enqueue_stop"):
                playback_service.enqueue_stop(source="schedule")
            else:
                _trigger_schedule_evaluate()
            return jsonify({"success": True, "rule": payload})
        except ScheduleValidationError as e:
            return jsonify({"success": False, "error": str(e)}), 404
        except Exception as e:
            current_app.logger.error(f"Error toggling schedule rule {rule_id}: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/schedule/week', methods=['GET'])
    @api_session_or_token_required
    def schedule_week():
        if not schedule_service:
            return jsonify({"success": False, "error": "Schedule service unavailable"}), 503
        try:
            from dsign.services.schedule_service import ScheduleValidationError

            anchor = request.args.get('date')
            if not anchor:
                return jsonify({"success": False, "error": "date query parameter is required (YYYY-MM-DD)"}), 400
            payload = schedule_service.expand_week(anchor)
            return jsonify({"success": True, **payload})
        except ScheduleValidationError as e:
            return jsonify({"success": False, "error": str(e)}), 400
        except Exception as e:
            current_app.logger.error(f"Error expanding schedule week: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/schedule/month', methods=['GET'])
    @api_session_or_token_required
    def schedule_month():
        if not schedule_service:
            return jsonify({"success": False, "error": "Schedule service unavailable"}), 503
        try:
            from dsign.services.schedule_service import ScheduleValidationError

            anchor = request.args.get('date')
            if not anchor:
                return jsonify({"success": False, "error": "date query parameter is required (YYYY-MM-DD)"}), 400
            payload = schedule_service.expand_month(anchor)
            return jsonify({"success": True, **payload})
        except ScheduleValidationError as e:
            return jsonify({"success": False, "error": str(e)}), 400
        except Exception as e:
            current_app.logger.error(f"Error expanding schedule month: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/schedule/exceptions', methods=['POST'])
    @api_session_or_token_required
    def add_schedule_exception():
        if not schedule_service:
            return jsonify({"success": False, "error": "Schedule service unavailable"}), 503
        try:
            from dsign.services.schedule_service import ScheduleValidationError

            data = request.get_json(silent=True) or {}
            rule_id = data.get("rule_id")
            exc_date = data.get("date")
            if rule_id is None or not exc_date:
                return jsonify({"success": False, "error": "rule_id and date are required"}), 400
            row = schedule_service.add_exception(int(rule_id), str(exc_date))
            _trigger_schedule_evaluate()
            return jsonify({
                "success": True,
                "exception": {
                    "id": row.id,
                    "rule_id": row.rule_id,
                    "date": row.exception_date.isoformat(),
                },
            }), 201
        except ScheduleValidationError as e:
            msg = str(e)
            status = 404 if msg == "rule not found" else 400
            return jsonify({"success": False, "error": msg}), status
        except Exception as e:
            current_app.logger.error(f"Error adding schedule exception: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/schedule/exceptions', methods=['DELETE'])
    @api_session_or_token_required
    def remove_schedule_exception():
        if not schedule_service:
            return jsonify({"success": False, "error": "Schedule service unavailable"}), 503
        try:
            from dsign.services.schedule_service import ScheduleValidationError

            data = request.get_json(silent=True) or {}
            rule_id = data.get("rule_id")
            exc_date = data.get("date")
            if rule_id is None or not exc_date:
                return jsonify({"success": False, "error": "rule_id and date are required"}), 400
            removed = schedule_service.remove_exception(int(rule_id), str(exc_date))
            if not removed:
                return jsonify({"success": False, "error": "exception not found"}), 404
            _trigger_schedule_evaluate()
            return jsonify({"success": True})
        except ScheduleValidationError as e:
            return jsonify({"success": False, "error": str(e)}), 400
        except Exception as e:
            current_app.logger.error(f"Error removing schedule exception: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/schedule/now', methods=['GET'])
    @api_session_or_token_required
    def schedule_now():
        if not schedule_service:
            return jsonify({"success": False, "error": "Schedule service unavailable"}), 503
        try:
            payload = schedule_service.schedule_now()
            return jsonify({"success": True, **payload})
        except Exception as e:
            current_app.logger.error(f"Error reading schedule now: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    # ======================
    # Playlist overrides (simplified UI over existing profiles/assignments)
    # ======================
    @api_bp.route('/playlists/overrides', methods=['GET'])
    @login_required
    def get_playlist_overrides():
        try:
            from dsign.models import Playlist, PlaylistProfileAssignment, PlaybackProfile

            playlists = db.session.query(Playlist).all()
            assignments = {
                a.playlist_id: a.profile_id
                for a in db.session.query(PlaylistProfileAssignment).all()
                if a.playlist_id and a.profile_id
            }
            profiles = {
                p.id: p
                for p in db.session.query(PlaybackProfile).filter_by(profile_type="playlist").all()
            }

            rows = []
            for pl in playlists:
                pid = assignments.get(pl.id)
                prof = profiles.get(pid) if pid else None
                settings = (prof.settings or {}) if prof else {}
                rows.append(
                    {
                        "playlist_id": pl.id,
                        "playlist_name": pl.name,
                        "has_overrides": bool(prof),
                        "overrides": {
                            "video_rotate": settings.get("video-rotate", 0),
                            "panscan": settings.get("panscan", 0.0),
                            "mute": bool(settings.get("mute", False)),
                            "dwidth": settings.get("dwidth"),
                            "dheight": settings.get("dheight"),
                        },
                    }
                )

            return jsonify({"success": True, "playlists": rows})
        except Exception as e:
            current_app.logger.error(f"Error getting playlist overrides: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/playlists/overrides', methods=['POST'])
    @login_required
    def set_playlist_overrides():
        """
        Create/update a hidden playlist profile and assignment for a playlist.
        This keeps DB model stable while simplifying UI.
        """
        try:
            from dsign.models import PlaylistProfileAssignment, PlaybackProfile

            data = request.get_json(silent=True) or {}
            playlist_id = int(data.get("playlist_id"))
            enabled = bool(data.get("enabled", False))

            # If overrides disabled -> remove assignment (keep profile record for now)
            assignment = db.session.query(PlaylistProfileAssignment).filter_by(playlist_id=playlist_id).first()
            if not enabled:
                if assignment:
                    db.session.delete(assignment)
                    db.session.commit()
                return jsonify({"success": True, "disabled": True})

            rotate = int(data.get("video_rotate", 0))
            if rotate not in (0, 90, 180, 270):
                return jsonify({"success": False, "error": "Invalid rotation"}), 400

            panscan = float(data.get("panscan", 0.0))
            if panscan < 0.0 or panscan > 1.0:
                return jsonify({"success": False, "error": "Invalid panscan"}), 400

            mute = bool(data.get("mute", False))
            dwidth = data.get("dwidth")
            dheight = data.get("dheight")
            if dwidth is not None:
                dwidth = int(dwidth)
                if dwidth <= 0 or dwidth > 7680:
                    return jsonify({"success": False, "error": "Invalid dwidth"}), 400
            if dheight is not None:
                dheight = int(dheight)
                if dheight <= 0 or dheight > 4320:
                    return jsonify({"success": False, "error": "Invalid dheight"}), 400
            if (dwidth is None) != (dheight is None):
                return jsonify({"success": False, "error": "dwidth/dheight must be set together"}), 400

            # Use a deterministic hidden profile name so we can find/update it.
            prof_name = f"_dsign_playlist_{playlist_id}"
            profile = db.session.query(PlaybackProfile).filter_by(profile_type="playlist", name=prof_name).first()
            if not profile:
                profile = PlaybackProfile(name=prof_name, profile_type="playlist", settings={})
                db.session.add(profile)
                db.session.flush()

            profile.settings = {
                "video-rotate": rotate,
                "panscan": panscan,
                "mute": mute,
                **({"dwidth": dwidth, "dheight": dheight} if dwidth is not None and dheight is not None else {}),
            }
            db.session.add(profile)

            if not assignment:
                assignment = PlaylistProfileAssignment(playlist_id=playlist_id, profile_id=profile.id)
            assignment.profile_id = profile.id
            db.session.add(assignment)
            db.session.commit()

            # Live-apply: when this playlist is on air, push the display
            # overrides into mpv right away instead of waiting for a restart.
            try:
                psvc = playback_service
                pm = getattr(psvc, "_playlist_manager", None) if psvc else None
                mgr = getattr(psvc, "_mpv_manager", None) if psvc else None
                if (
                    pm is not None
                    and mgr is not None
                    and int(getattr(pm, "_active_playlist_id", -1) or -1) == playlist_id
                ):
                    mgr._send_command(
                        {"command": ["set_property", "panscan", float(panscan)]}, timeout=2.0
                    )
                    mgr._send_command(
                        {"command": ["set_property", "video-rotate", int(rotate)]}, timeout=2.0
                    )
                    mgr._send_command(
                        {"command": ["set_property", "mute", "yes" if mute else "no"]}, timeout=2.0
                    )
            except Exception:
                pass

            return jsonify({"success": True, "profile_id": profile.id})

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error setting playlist overrides: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    # ======================
    # Playback Control (/api/playback)
    # ======================
    @api_bp.route('/playback/override', methods=['POST'])
    @api_session_or_token_required
    def playback_override():
        """
        B3: emergency playlist — play one cycle, then resume previous playlist if requested.
        """
        try:
            data = request.get_json(silent=True) or {}
            if not data or 'playlist_id' not in data:
                return jsonify({
                    "success": False,
                    "error": "Missing playlist_id",
                }), 400

            playlist_id = int(data['playlist_id'])
            raw_return = data.get('return_to_previous', True)
            if isinstance(raw_return, bool):
                return_to_previous = raw_return
            else:
                return_to_previous = str(raw_return).strip().lower() in ("1", "true", "yes", "on")
            start_index = int(data.get('start_index') or 0)

            result = playback_service.play_override(
                playlist_id=playlist_id,
                return_to_previous=return_to_previous,
                start_index=start_index,
            )
            if not result.get("success"):
                return jsonify({
                    "success": False,
                    "error": result.get("error") or "Override failed",
                    "details": result,
                }), 500

            return jsonify({
                "success": True,
                "override": result,
            })
        except ValueError:
            return jsonify({
                "success": False,
                "error": "Invalid playlist_id or start_index",
            }), 400
        except Exception as e:
            current_app.logger.error(f"Error in playback override: {str(e)}", exc_info=True)
            return jsonify({
                "success": False,
                "error": str(e),
            }), 500

    @api_bp.route('/playback/pause', methods=['POST'])
    @api_session_or_token_required
    def playback_pause():
        """Pause active playback, remembering position per playlist.

        Legacy mode: with a ``paused`` boolean in the body toggles the MPV
        pause property directly (old B5 remote-control behaviour).
        """
        try:
            data = request.get_json(silent=True) or {}
            paused_raw = data.get('paused')
            if paused_raw is not None:
                if isinstance(paused_raw, bool):
                    paused = paused_raw
                else:
                    paused = str(paused_raw).strip().lower() in ("1", "true", "yes", "on")

                result = playback_service.remote_pause(paused=paused)
                if not result.get("success"):
                    code = 409 if result.get("error") == "not_playing" else 500
                    return jsonify({"success": False, **result}), code
                return jsonify({"success": True, **result})

            pm = getattr(playback_service, "_playlist_manager", None)
            if pm is None:
                return jsonify({"success": False, "error": "Playback manager unavailable"}), 500
            result = pm.pause_playback()
            if not result.get("success"):
                return jsonify(result), 409
            return jsonify(result)
        except Exception as e:
            current_app.logger.error(f"Error in playback pause: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/playback/seek', methods=['POST'])
    @api_session_or_token_required
    def playback_seek():
        """B5: seek to absolute position (seconds) in the current media."""
        try:
            data = request.get_json(silent=True) or {}
            position_raw = data.get('position', data.get('seconds'))
            if position_raw is None:
                return jsonify({
                    "success": False,
                    "error": "Missing position",
                }), 400
            position = float(position_raw)
            result = playback_service.remote_seek(position)
            if not result.get("success"):
                if result.get("error") == "not_playing":
                    return jsonify({"success": False, **result}), 409
                if result.get("error") == "invalid position":
                    return jsonify({"success": False, **result}), 400
                return jsonify({"success": False, **result}), 500
            return jsonify({"success": True, **result})
        except (TypeError, ValueError):
            return jsonify({
                "success": False,
                "error": "Invalid position",
            }), 400
        except Exception as e:
            current_app.logger.error(f"Error in playback seek: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/playback/skip', methods=['POST'])
    @api_session_or_token_required
    def playback_skip():
        """B5: skip to next/previous item in the active playlist loop."""
        try:
            data = request.get_json(silent=True) or {}
            direction = str(data.get('direction') or 'next').strip().lower()
            result = playback_service.remote_skip(direction=direction)
            if not result.get("success"):
                code = 409 if result.get("error") == "not_playing" else 400
                if result.get("error") not in ("not_playing", "invalid direction"):
                    code = 500
                return jsonify({"success": False, **result}), code
            return jsonify({"success": True, **result})
        except Exception as e:
            current_app.logger.error(f"Error in playback skip: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/playback/play', methods=['POST'])
    @api_rate_limit(*RATE_LIMIT_PLAYBACK_PLAY, bucket="playback_play")
    @api_session_or_token_required
    def playback_play():
        try:
            data = request.get_json(silent=True) or {}
            if not data or 'playlist_id' not in data:
                return jsonify({
                    "success": False,
                    "error": "Missing playlist_id"
                }), 400

            # Backward-compatible: older clients might send `settings`, but PlaybackService.play() doesn't take it.
            # Never block the HTTP worker on ytdl/loadfile — UI Play/Stop would freeze otherwise.
            playlist_id = int(data['playlist_id'])
            resume = bool(data.get('resume', False))
            pm = getattr(playback_service, "_playlist_manager", None) or getattr(playback_service, "playlist_manager", None) or getattr(playback_service, "_pm", None)
            start_index = 0
            if pm is not None:
                if resume:
                    try:
                        from dsign.models import PlaybackPause

                        row = db.session.get(PlaybackPause, int(playlist_id))
                        if row is not None:
                            start_index = max(0, int(row.item_index or 0))
                            # The saved row is consumed later — when the
                            # playback loop actually reaches the item and
                            # applies the seek (pop_pending_seek). If the load
                            # fails or is superseded, the bookmark survives.
                            pm.set_pending_seek(
                                row.media_key, row.position_sec, playlist_id=int(playlist_id)
                            )
                    except Exception:
                        pass
                else:
                    try:
                        pm.clear_pause(int(playlist_id))
                    except Exception:
                        pass
            enqueue = getattr(playback_service, "enqueue_play", None)
            if callable(enqueue):
                details = enqueue(playlist_id=playlist_id, source="manual", start_index=start_index)
            else:
                details = playback_service.play(
                    playlist_id=playlist_id, source="manual", start_index=start_index
                )
            # Keep response JSON-safe (tests may stub with MagicMock return values).
            if not isinstance(details, (dict, list, str, int, float, bool, type(None))):
                details = {"ok": bool(details)}

            return jsonify({
                "success": True,
                "accepted": True,
                "playlist_id": playlist_id,
                "details": details,
            })
        except Exception as e:
            current_app.logger.error(f"Error starting playback: {str(e)}")
            return jsonify({
                "success": False,
                "error": str(e)
            }), 500

    @api_bp.route('/playback/pdf_advance', methods=['GET'])
    def playback_pdf_advance():
        """Kiosk PDF viewer signals 'deck finished' to advance the playlist.

        Token-authenticated (the kiosk Chrome has no session); the token is
        generated per PDF item by the playback engine.
        """
        from dsign.services import pdf_presenter

        token = str(request.args.get("token") or "")
        if pdf_presenter.trigger_advance(token):
            return jsonify({"success": True, "advanced": True})
        return jsonify({"success": False, "error": "invalid token"}), 403

    @api_bp.route('/playback/pdf_ping', methods=['GET'])
    def playback_pdf_ping():
        """Viewer heartbeat (token-authenticated, like advance/retreat)."""
        from dsign.services import pdf_presenter

        pdf_presenter.note_ping(str(request.args.get("token") or ""))
        return jsonify({"success": True})

    @api_bp.route('/playback/pdf_retreat', methods=['GET'])
    def playback_pdf_retreat():
        """Kiosk PDF viewer signals 'stepped back from page 1' — the engine
        switches to the previous playlist item (opened at its last page)."""
        from dsign.services import pdf_presenter

        token = str(request.args.get("token") or "")
        if pdf_presenter.trigger_retreat(token):
            return jsonify({"success": True, "retreated": True})
        return jsonify({"success": False, "error": "invalid token"}), 403

    @api_bp.route('/playback/stop', methods=['POST'])
    @api_rate_limit(*RATE_LIMIT_PLAYBACK_STOP, bucket="playback_stop")
    @api_session_or_token_required
    def playback_stop():
        try:
            # Invalidate + daemon stop — never block the UI on ytdl/IPC join.
            enqueue = getattr(playback_service, "enqueue_stop", None)
            if callable(enqueue):
                ok = bool(enqueue(source="manual"))
                return jsonify({
                    "success": True,
                    "accepted": True,
                    "details": {"ok": ok, "async": True},
                })
            result = playback_service.stop(source='manual')
            return jsonify({
                "success": True,
                "details": result
            })
        except Exception as e:
            current_app.logger.error(f"Error stopping playback: {str(e)}")
            return jsonify({
                "success": False,
                "error": str(e)
            }), 500

    @api_bp.route('/playback/resume', methods=['POST'])
    @api_session_or_token_required
    def playback_resume():
        """Resume a paused playback in place (same playlist still active)."""
        try:
            pm = getattr(playback_service, "_playlist_manager", None)
            if pm is None:
                return jsonify({"success": False, "error": "Playback manager unavailable"}), 500
            return jsonify(pm.resume_playback())
        except Exception as e:
            current_app.logger.error(f"Error resuming playback: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/playback/pause_state', methods=['GET'])
    @api_session_or_token_required
    def playback_pause_state():
        """Saved pause positions per playlist (for the resume modal)."""
        try:
            pm = getattr(playback_service, "_playlist_manager", None)
            rows = pm.get_pause_state() if pm is not None else []
            return jsonify({"success": True, "items": rows})
        except Exception as e:
            current_app.logger.error(f"Error reading pause state: {str(e)}")
            return jsonify({"success": True, "items": []})

    @api_bp.route('/playback/return-to-schedule', methods=['POST'])
    @api_session_or_token_required
    def playback_return_to_schedule():
        if not playback_service:
            return jsonify({"success": False, "error": "Playback service unavailable"}), 503
        try:
            # Clears manual lock then enqueues evaluate (must not await play/loadfile).
            ok = playback_service.return_to_schedule()
            if not ok:
                return jsonify({"success": False, "error": "Schedule engine unavailable"}), 503
            return jsonify({"success": True, "accepted": True})
        except Exception as e:
            current_app.logger.error(f"Error returning to schedule: {e}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/playback/status', methods=['GET'])
    @api_session_or_token_required
    def playback_status():
        try:
            status = playback_service.get_status()
            status_dict = status if isinstance(status, dict) else vars(status)
            return jsonify({
                "success": True,
                "status": status_dict
            })
        except Exception as e:
            current_app.logger.error(f"Error getting playback status: {str(e)}")
            return jsonify({
                "success": False,
                "error": str(e)
            }), 500

    # ======================
    # Playlist Management (/api/playlists)
    # ======================
    @api_bp.route('/playlists', methods=['GET'])
    @login_required
    def get_playlists():
        try:
            playlists = (
                db.session.query(Playlist)
                .order_by(Playlist.sort_order.asc(), Playlist.id.asc())
                .all()
            )
            assignments = {a.playlist_id: a.profile_id
                          for a in db.session.query(PlaylistProfileAssignment).all()}
            from dsign.services.schedule_service import playlist_color

            return jsonify({
                "success": True,
                "playlists": [{
                    **p.to_dict(),
                    "profile_id": assignments.get(p.id),
                    "color": playlist_color(p.id),
                } for p in playlists]
            })
        except Exception as e:
            current_app.logger.error(f"Error getting playlists: {str(e)}")
            return jsonify({
                "success": False,
                 "error": "Failed to load playlists"
            }), 500

    @api_bp.route('/playlists', methods=['POST'])
    @login_required
    def create_playlist():
        try:
            data = request.get_json()
            if not data or 'name' not in data:
                return jsonify({
                    "success": False,
                    "error": "Missing required fields"
                }), 400

            result = playlist_service.create_playlist(data)
            if socketio:
                socketio.emit('playlist_created', {
                    'playlist_id': result['playlist_id'],
                    'name': data['name']
                })
            return jsonify({
                "success": True,
                "playlist_id": result["playlist_id"]
            }), 201
        except Exception as e:
            current_app.logger.error(f"Error creating playlist: {str(e)}")
            return jsonify({
                "success": False,
                "error": str(e)
            }), 500

    @api_bp.route('/playlists/<int:playlist_id>/airplay', methods=['GET', 'POST'])
    @login_required
    def playlist_airplay(playlist_id):
        try:
            from dsign.models import Playlist

            row = db.session.get(Playlist, int(playlist_id))
            if not row:
                return jsonify({"success": False, "error": "Playlist not found"}), 404

            if request.method == 'GET':
                label = ''
                try:
                    cur = settings_service.load_settings() if settings_service else {}
                    label = str((cur.get('display') or {}).get('player_label') or '')
                except Exception:
                    pass
                return jsonify({
                    "success": True,
                    "kind": str(row.kind or 'media'),
                    "airplay_name": row.airplay_name or '',
                    "airplay_pin": row.airplay_pin or '',
                    "player_label": label,
                })

            data = request.get_json(silent=True) or {}
            enabled = bool(data.get('enabled'))
            if enabled:
                pin = str(data.get('airplay_pin') or row.airplay_pin or '').strip()
                if not re.fullmatch(r"\d{4}", pin):
                    return jsonify({
                        "success": False,
                        "error": "PIN must be exactly 4 digits",
                    }), 400
                row.kind = 'airplay'
                row.airplay_pin = pin
                name = str(data.get('airplay_name') or '').strip()
                # uxplay 1.73 cannot advertise non-ASCII names over mDNS —
                # non-ASCII bytes become "________" on client devices.
                if name and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _\-]{0,119}", name):
                    return jsonify({
                        "success": False,
                        "error": "AirPlay name must use Latin letters, digits, spaces, '-' or '_'",
                    }), 400
                row.airplay_name = name[:120] or None
            else:
                row.kind = 'media'
            row.last_modified = int(time.time())
            db.session.commit()
            return jsonify({"success": True, "kind": row.kind})
        except Exception as e:
            current_app.logger.error(f"Error updating playlist airplay: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/playlists/<int:playlist_id>/wincast', methods=['POST'])
    @login_required
    def playlist_wincast(playlist_id):
        """Enable/disable the wireless-screen (WebRTC) mode of a playlist.

        Shares the receiver name/PIN fields with AirPlay (one cast identity
        per playlist); only the transport kind differs.
        """
        try:
            from dsign.models import Playlist

            row = db.session.get(Playlist, int(playlist_id))
            if not row:
                return jsonify({"success": False, "error": "Playlist not found"}), 404

            data = request.get_json(silent=True) or {}
            enabled = bool(data.get('enabled'))
            if enabled:
                pin = str(data.get('airplay_pin') or row.airplay_pin or '').strip()
                if not re.fullmatch(r"\d{4}", pin):
                    return jsonify({
                        "success": False,
                        "error": "PIN must be exactly 4 digits",
                    }), 400
                row.kind = 'wincast'
                row.airplay_pin = pin
                # The wincast name is only rendered on the on-screen stub —
                # any characters are fine (Jinja escapes on render).
                name = str(data.get('airplay_name') or '').strip()
                row.airplay_name = name[:120] or None
            else:
                row.kind = 'media'
            row.last_modified = int(time.time())
            db.session.commit()
            return jsonify({"success": True, "kind": row.kind})
        except Exception as e:
            current_app.logger.error(f"Error updating playlist wincast: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/playlists/<int:playlist_id>', methods=['GET'])
    @login_required
    def get_playlist(playlist_id):
        try:
            playlist = playlist_service.get_playlist(playlist_id)
            if not playlist:
                return jsonify({
                    "success": False,
                    "error": "Playlist not found"
                }), 404
            
            return jsonify({
                "success": True,
                "playlist": playlist
            })
        except Exception as e:
            current_app.logger.error(f"Error getting playlist: {str(e)}")
            return jsonify({
                "success": False,
                "error": str(e)
            }), 500

    @api_bp.route('/playlists/<int:playlist_id>', methods=['PUT'])
    @login_required
    def update_playlist(playlist_id):
        try:
            data = request.get_json()
            if not data:
                return jsonify({
                    "success": False,
                    "error": "No data provided"
                }), 400

            result = playlist_service.update_playlist(playlist_id, data)
            
            # Логирование успешного обновления
            if result.get('success'):
                current_app.logger.info(f"Playlist {playlist_id} metadata updated successfully")
                if 'name' in data:
                    current_app.logger.debug(f"M3U file regenerated for playlist {playlist_id}")
            
            return jsonify(result)
        except Exception as e:
            current_app.logger.error(f"Error updating playlist {playlist_id}: {str(e)}", exc_info=True)
            return jsonify({
                "success": False,
                "error": str(e)
            }), 500

    @api_bp.route('/playlists/<int:playlist_id>', methods=['DELETE'])
    @login_required
    def delete_playlist(playlist_id):
        try:
            # Удаляем привязки к профилям
            db.session.query(PlaylistProfileAssignment).filter_by(
                playlist_id=playlist_id
            ).delete()

            result = playlist_service.delete_playlist(playlist_id)

            if socketio:
                socketio.emit('playlist_deleted', {'playlist_id': playlist_id})
                
            return jsonify(result)
        except Exception as e:
            current_app.logger.error(f"Error deleting playlist {playlist_id}: {str(e)}", exc_info=True)
            return jsonify({
                "success": False,
                "error": str(e)
            }), 500

    @api_bp.route('/playlists/reorder', methods=['POST'])
    @login_required
    def reorder_playlists():
        try:
            data = request.get_json() or {}
            order = data.get('order') or data.get('playlist_ids')
            if not order or not isinstance(order, list):
                return jsonify({
                    "success": False,
                    "error": "Missing order array"
                }), 400

            result = playlist_service.reorder_playlists(order)
            return jsonify(result)
        except ValueError as e:
            return jsonify({
                "success": False,
                "error": str(e)
            }), 400
        except Exception as e:
            current_app.logger.error(f"Error reordering playlists: {str(e)}", exc_info=True)
            return jsonify({
                "success": False,
                "error": str(e)
            }), 500

    @api_bp.route('/playlists/active', methods=['GET'])
    @login_required
    def active_playlist():
        try:
            active_playlist = playlist_service.get_active_playlist()
            return jsonify({
                "success": True,
                "active": bool(active_playlist),
                "playlist": active_playlist
            })
        except Exception as e:
            current_app.logger.error(f"Error getting active playlist: {str(e)}")
            return jsonify({
                "success": False,
                "error": str(e)
            }), 500

    @api_bp.route('/playlists/<int:playlist_id>/reorder', methods=['POST'])
    @login_required
    def reorder_playlist_items(playlist_id):
        try:
            data = request.get_json()
            if not data or 'item_id' not in data or 'position' not in data:
                return jsonify({
                    "success": False,
                    "error": "Invalid data"
                }), 400

            success = playlist_service.reorder_single_item(
                playlist_id,
                data['item_id'],
                data['position']
            )
            return jsonify({"success": success})
        except Exception as e:
            current_app.logger.error(f"Error reordering playlist: {str(e)}")
            return jsonify({
                "success": False,
                "error": str(e)
            }), 500
    
    @api_bp.route('/playlists/<int:playlist_id>/files', methods=['POST'])
    @login_required
    def update_playlist_files(playlist_id):
        try:
            data = request.get_json()
            if not data or 'files' not in data:
                return jsonify({"success": False, "error": "Missing files data"}), 400

            files_payload = data.get('files', []) or []
            # High-signal debug: helps verify what UI actually sends (durations/orders) vs what ends up in DB.
            try:
                sample = [
                    {
                        "file_name": f.get("file_name"),
                        "duration": f.get("duration"),
                        "order": f.get("order"),
                        "muted": f.get("muted"),
                    }
                    for f in files_payload[:30]
                ]
            except Exception:
                sample = []

            current_app.logger.debug(
                f"Updating files for playlist {playlist_id} with {len(files_payload)} files",
                extra={"playlist_id": playlist_id, "files_sample": sample},
            )

            result = playlist_service.update_playlist_files(playlist_id, files_payload)
            
            if not result.get('success'):
                current_app.logger.error(f"Playlist files update failed: {result.get('error')}")
                return jsonify(result), 400

            current_app.logger.info(f"Playlist {playlist_id} files updated successfully")
            current_app.logger.debug(f"M3U file regenerated for playlist {playlist_id}")
            
            return jsonify(result)
        
        except Exception as e:
            # ServiceLogger may not support exc_info kwarg; keep logs simple and always return JSON.
            current_app.logger.error(f"API error updating playlist files {playlist_id}: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/playlists/<int:playlist_id>/items', methods=['GET'])
    @login_required
    def get_playlist_items(playlist_id):
        try:
            payload = playlist_service.get_playlist_items(playlist_id)
            return jsonify(payload)
        except ValueError as e:
            return jsonify({"success": False, "error": str(e)}), 404
        except Exception as e:
            current_app.logger.error(f"Error getting playlist items {playlist_id}: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/playlists/<int:playlist_id>/files/append', methods=['POST'])
    @login_required
    def append_playlist_files(playlist_id):
        try:
            data = request.get_json() or {}
            items = data.get("items")
            if not isinstance(items, list):
                return jsonify({"success": False, "error": "Expected JSON object with 'items' array"}), 400
            keys = [str(x).strip() for x in items if str(x).strip()]
            if not keys:
                return jsonify({"success": False, "error": "items must be a non-empty list of storage keys"}), 400
            result = playlist_service.append_playlist_items(playlist_id, keys)
            return jsonify(result)
        except ValueError as e:
            return jsonify({"success": False, "error": str(e)}), 404
        except Exception as e:
            current_app.logger.error(f"Error appending playlist files {playlist_id}: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    # ======================
    # Media File Handling (/api/media)
    # ======================
    @api_bp.route('/media/files', methods=['GET'])
    @login_required
    def get_media_files():
        try:
            view = (request.args.get("view") or "all").strip().lower()
            if view not in ("all", "by_folder"):
                return jsonify({"success": False, "error": "Invalid view (use all or by_folder)"}), 400

            raw_folder = request.args.get("folder_id")
            folder_id = None
            if raw_folder is not None and str(raw_folder).strip() != "":
                try:
                    folder_id = int(raw_folder)
                except (TypeError, ValueError):
                    return jsonify({"success": False, "error": "Invalid folder_id"}), 400

            search = request.args.get("search") or ""
            sort = request.args.get("sort") or "name-asc"

            files = file_service.list_media_for_gallery(
                db.session,
                view=view,
                folder_id=folder_id,
                search=search,
                sort=sort,
            )

            return jsonify({"success": True, "files": files, "count": len(files)})
        except Exception as e:
            current_app.logger.error(f"Error getting media files: {str(e)}")
            return jsonify({
                "success": False,
                "error": str(e)
            }), 500


    @api_bp.route('/media/files', methods=['POST'])
    @login_required
    def delete_media_files():
        try:
            from dsign.services.media_catalog_service import remove_storage_key_everywhere

            data = request.get_json()
            if not data or 'files' not in data or not isinstance(data['files'], list):
                return jsonify({
                    "success": False,
                    "error": "Invalid request format. Expected {'files': [...]}"
                }), 400

            raw_keys = [str(f) for f in data.get("files", []) if f]
            if not raw_keys:
                return jsonify({
                    "success": False,
                    "error": "No valid media keys provided"
                }), 400

            ext_svc = getattr(current_app, "external_media_service", None)
            deleted = []
            failed = []
            for k in raw_keys:
                res = remove_storage_key_everywhere(
                    db_session=db.session,
                    playlist_service=playlist_service,
                    file_service=file_service,
                    external_media_service=ext_svc,
                    storage_key=k,
                )
                if res.get("success"):
                    deleted.append(k)
                else:
                    failed.append({"key": k, "error": res.get("error")})

            return jsonify({
                "success": len(failed) == 0,
                "deleted": deleted,
                "failed": failed,
            })
        except Exception as e:
            current_app.logger.error(f"Error deleting media files: {str(e)}")
            return jsonify({
                "success": False,
                "error": str(e)
            }), 500

    @api_bp.route('/media/folders', methods=['GET'])
    @login_required
    def list_media_folders():
        rows = db.session.query(MediaFolder).order_by(MediaFolder.name.asc()).all()
        return jsonify({
            "success": True,
            "folders": [{"id": r.id, "name": r.name, "created_at": r.created_at} for r in rows],
        })

    @api_bp.route('/media/folders', methods=['POST'])
    @login_required
    def create_media_folder():
        data = request.get_json() or {}
        name = str(data.get("name") or "").strip()
        if not name:
            return jsonify({"success": False, "error": "name is required"}), 400
        row = MediaFolder(name=name[:255], created_at=int(time.time()))
        db.session.add(row)
        db.session.commit()
        return jsonify({
            "success": True,
            "folder": {"id": row.id, "name": row.name, "created_at": row.created_at},
        })

    @api_bp.route('/media/folders/<int:folder_id>', methods=['PATCH'])
    @login_required
    def rename_media_folder(folder_id):
        data = request.get_json() or {}
        name = str(data.get("name") or "").strip()
        if not name:
            return jsonify({"success": False, "error": "name is required"}), 400
        folder = db.session.get(MediaFolder, folder_id)
        if not folder:
            return jsonify({"success": False, "error": "Folder not found"}), 404
        folder.name = name[:255]
        db.session.commit()
        return jsonify({
            "success": True,
            "folder": {"id": folder.id, "name": folder.name, "created_at": folder.created_at},
        })

    @api_bp.route('/media/folders/<int:folder_id>', methods=['DELETE'])
    @login_required
    def delete_media_folder(folder_id):
        from dsign.services.media_catalog_service import remove_storage_key_everywhere

        folder = db.session.get(MediaFolder, folder_id)
        if not folder:
            return jsonify({"success": False, "error": "Folder not found"}), 404

        mode_raw = (request.args.get("mode") or "").strip().lower()
        if not mode_raw:
            body = request.get_json(silent=True) or {}
            mode_raw = str(body.get("mode") or "metadata").strip().lower()
        mode = "with_files" if mode_raw in ("with_files", "cascade", "delete_files") else "metadata"

        if mode == "metadata":
            db.session.delete(folder)
            db.session.commit()
            return jsonify({"success": True, "mode": "metadata"})

        keys = [
            m.storage_key
            for m in db.session.query(MediaItemMeta).filter_by(folder_id=folder_id).all()
        ]
        if len(keys) > 50:
            body = request.get_json(silent=True) or {}
            if not bool(body.get("confirm_bulk_delete")):
                return jsonify({
                    "success": False,
                    "error": "bulk_delete_confirmation_required",
                    "file_count": len(keys),
                }), 409

        ext_svc = getattr(current_app, "external_media_service", None)
        errors = []
        for k in keys:
            res = remove_storage_key_everywhere(
                db_session=db.session,
                playlist_service=playlist_service,
                file_service=file_service,
                external_media_service=ext_svc,
                storage_key=k,
            )
            if not res.get("success"):
                errors.append({"key": k, "error": res.get("error")})

        db.session.delete(folder)
        db.session.commit()
        return jsonify({
            "success": True,
            "mode": "with_files",
            "removed_keys": keys,
            "errors": errors,
        })

    @api_bp.route('/media/item-meta', methods=['POST'])
    @login_required
    def upsert_media_item_folder():
        data = request.get_json() or {}
        key = str(data.get("storage_key") or "").strip()
        if not key:
            return jsonify({"success": False, "error": "storage_key is required"}), 400

        if "folder_id" not in data:
            return jsonify({"success": False, "error": "folder_id is required (null for unsorted)"}), 400

        if data.get("folder_id") in (None, ""):
            db.session.query(MediaItemMeta).filter(MediaItemMeta.storage_key == key).delete(
                synchronize_session=False
            )
            db.session.commit()
            return jsonify({"success": True, "unsorted": True})

        try:
            fid = int(data.get("folder_id"))
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "Invalid folder_id"}), 400

        folder = db.session.get(MediaFolder, fid)
        if not folder:
            return jsonify({"success": False, "error": "Folder not found"}), 404

        row = db.session.get(MediaItemMeta, key)
        if row:
            row.folder_id = fid
        else:
            db.session.add(MediaItemMeta(storage_key=key, folder_id=fid))
        db.session.commit()
        return jsonify({"success": True, "storage_key": key, "folder_id": fid})

    @api_bp.route('/media/item-meta/batch', methods=['POST'])
    @login_required
    def batch_upsert_media_item_folder():
        """Массовое назначение папки для ключей склада (storage_key)."""
        data = request.get_json() or {}
        items = data.get("items")
        if not isinstance(items, list) or not items:
            return jsonify({"success": False, "error": "items (non-empty list) is required"}), 400

        updated = 0
        errors = []
        for raw in items:
            if not isinstance(raw, dict):
                errors.append({"error": "invalid_item"})
                continue
            key = str(raw.get("storage_key") or "").strip()
            if not key:
                errors.append({"error": "missing_storage_key"})
                continue

            if raw.get("folder_id") in (None, ""):
                db.session.query(MediaItemMeta).filter(MediaItemMeta.storage_key == key).delete(
                    synchronize_session=False
                )
                updated += 1
                continue

            try:
                fid = int(raw.get("folder_id"))
            except (TypeError, ValueError):
                errors.append({"storage_key": key, "error": "Invalid folder_id"})
                continue

            folder_row = db.session.get(MediaFolder, fid)
            if not folder_row:
                errors.append({"storage_key": key, "error": "Folder not found"})
                continue

            row = db.session.get(MediaItemMeta, key)
            if row:
                row.folder_id = fid
            else:
                db.session.add(MediaItemMeta(storage_key=key, folder_id=fid))
            updated += 1

        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            current_app.logger.error("batch item-meta commit failed: %s", e, exc_info=True)
            return jsonify({"success": False, "error": str(e)}), 500

        return jsonify({
            "success": True,
            "updated": updated,
            "errors": errors,
        })

    @api_bp.route('/media/external', methods=['POST'])
    @login_required
    def add_external_media():
        """
        Add an external media URL (Rutube / VK Video).
        Body: { url: "https://..." }
        """
        try:
            data = request.get_json() or {}
            url = (data.get("url") or "").strip()
            media_type = (data.get("type") or "").strip().lower() or None
            if not url:
                return jsonify({"success": False, "error": "Missing url"}), 400

            current_app.logger.info(
                "External media add requested",
                extra={"url": url, "type": media_type, "remote_addr": request.remote_addr},
            )
            svc = getattr(current_app, "external_media_service", None)
            if not svc:
                return jsonify({"success": False, "error": "external_media_service not available"}), 500

            row, created = svc.get_or_create(url, media_type=media_type)

            # Auto-folder by content type: Rutube / VK Видео / Киоск / Видео.
            try:
                provider = str(getattr(row, "provider", "") or "")
                folder_id = _external_auto_folder_id(provider)
                _auto_assign_storage_key(f"ext-{row.id}", folder_id, only_if_unset=True)
            except Exception as folder_err:
                current_app.logger.warning(
                    "Auto-folder assign failed for external media",
                    extra={"url": url, "error": str(folder_err)},
                )

            return jsonify(
                {
                    "success": True,
                    "created": bool(created),
                    "media": row.to_media_file_dict(),
                }
            )
        except Exception as e:
            current_app.logger.error(f"Error adding external media: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/media/upload', methods=['POST'])
    @login_required
    def upload_media():
        try:
            if 'files' not in request.files:
                return jsonify({
                    "success": False,
                    "error": "No files provided"
                }), 400

            raw_folder = request.form.get("folder_id")
            target_folder_id = None
            if raw_folder not in (None, ""):
                try:
                    target_folder_id = int(raw_folder)
                except (TypeError, ValueError):
                    return jsonify({"success": False, "error": "Invalid folder_id"}), 400
                folder_row = db.session.get(MediaFolder, target_folder_id)
                if not folder_row:
                    return jsonify({"success": False, "error": "Folder not found"}), 404

            # Use persisted settings.json toggle (default OFF) for transcoding.
            try:
                cur = settings_service.load_settings() if settings_service else {}
                display = cur.get("display") if isinstance(cur.get("display"), dict) else {}
                transcode_cfg = {
                    "enabled": bool(display.get("auto_transcode_videos", False)),
                    "resolution": str(display.get("transcode_target_resolution", "1920x1080")),
                    "fps": int(display.get("transcode_target_fps", 25) or 25),
                }
            except Exception:
                transcode_cfg = {"enabled": False, "resolution": "1920x1080", "fps": 25}

            files = request.files.getlist('files')
            # Backward-compatible call: older deployments may not accept `transcode=` yet.
            try:
                import inspect
                params = inspect.signature(getattr(file_service, "handle_upload")).parameters
                if "transcode" in params:
                    saved_files = file_service.handle_upload(files, transcode=transcode_cfg)
                else:
                    saved_files = file_service.handle_upload(files)
            except Exception:
                # Fall back to legacy call shape
                saved_files = file_service.handle_upload(files)
            # Return initial per-file transcode status so the UI can show "Queued…" immediately
            # without requiring a page refresh.
            try:
                # Only include non-empty statuses (videos that are queued/running/failed/completed).
                transcode_status = {}
                for fn in (saved_files or []):
                    st = file_service.get_transcode_status(filename=fn)
                    if st:
                        transcode_status[fn] = st
            except Exception:
                transcode_status = {}

            if saved_files:
                try:
                    auto_folder_cache = {}
                    for fn in saved_files:
                        if target_folder_id is not None:
                            _auto_assign_storage_key(fn, target_folder_id, only_if_unset=False)
                            continue
                        ext = os.path.splitext(str(fn))[1].lower()
                        if ext in AUTO_IMAGE_EXTS:
                            auto_name = AUTO_FOLDER_IMAGES
                        elif ext in AUTO_VIDEO_EXTS:
                            auto_name = AUTO_FOLDER_VIDEOS
                        elif ext == ".pdf":
                            auto_name = AUTO_FOLDER_PDF
                        else:
                            continue
                        if auto_name not in auto_folder_cache:
                            auto_folder_cache[auto_name] = _ensure_media_folder(auto_name)
                        _auto_assign_storage_key(fn, auto_folder_cache[auto_name], only_if_unset=True)
                except Exception as folder_err:
                    current_app.logger.warning(
                        "Auto-folder assign failed for upload",
                        extra={"error": str(folder_err)},
                    )

            # Warm thumbnails right after upload (background, single worker,
            # deduped) so the gallery never pays the PDF/ffmpeg render cost
            # on first view — big PDFs could freeze page loads for a minute.
            for fn in saved_files:
                try:
                    _schedule_thumbnail_generation(current_app, fn)
                except Exception:
                    pass

            return jsonify({
                "success": True,
                "files": saved_files,
                "transcode_status": transcode_status,
                "transcode_enabled": bool(transcode_cfg.get("enabled")),
            })
        except Exception as e:
            current_app.logger.error(f"Error uploading media: {str(e)}")
            return jsonify({
                "success": False,
                "error": str(e)
            }), 500

    @api_bp.route('/media/transcode/status', methods=['GET'])
    @login_required
    def get_transcode_status():
        """Return background transcode progress (percent + ETA)."""
        try:
            filename = request.args.get("filename")
            status = file_service.get_transcode_status(filename=filename)
            return jsonify({"success": True, "status": status})
        except Exception as e:
            current_app.logger.error(f"Error getting transcode status: {str(e)}")
            return jsonify({"success": False, "error": str(e)}), 500

    @api_bp.route('/media/pdf_page', methods=['GET'])
    @login_required
    def media_pdf_page():
        """One page of an uploaded PDF for the preview modal (cached PNG).

        Query: filename=<name>&page=<1-based>. Response carries the total
        page count in the X-Pdf-Pages header.
        """
        try:
            filename = str(request.args.get("filename") or "")
            page = int(request.args.get("page") or 1)
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "Invalid params"}), 400

        from dsign.services import pdf_presenter

        if not pdf_presenter.is_pdf(filename):
            return jsonify({"success": False, "error": "Not a PDF"}), 400
        name = filename.replace("\\", "/").rsplit("/", 1)[-1]
        if name in (".", ".."):
            return jsonify({"success": False, "error": "Invalid filename"}), 400
        media_root = current_app.config.get("MEDIA_ROOT", "")
        pdf_path = os.path.join(media_root, name)
        if not os.path.exists(pdf_path):
            return jsonify({"success": False, "error": "File not found"}), 404

        total = pdf_presenter.page_count(pdf_path)
        image = pdf_presenter.preview_page(pdf_path, page)
        if image is None or total < 1:
            return jsonify({"success": False, "error": "Page unavailable"}), 404

        resp = send_file(str(image), mimetype="image/png")
        resp.headers["X-Pdf-Pages"] = str(total)
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @api_bp.route('/media/upload_logo', methods=['POST'])
    @login_required
    def upload_logo():
        try:
            if 'logo' not in request.files:
                return jsonify({"success": False, "error": "No file provided"}), 400

            file = request.files['logo']
            if not file.filename:
                return jsonify({"success": False, "error": "Empty filename"}), 400

            # Проверка размера и формата файла
            file.seek(0, os.SEEK_END)
            file_size = file.tell()
            file.seek(0)
        
            if file_size > current_app.config['MAX_LOGO_SIZE']:
                return jsonify({
                    "success": False,
                    "error": f"File too large (max {current_app.config['MAX_LOGO_SIZE']//1024//1024}MB)"
                }), 400

            try:
                img = Image.open(file.stream)
                img.verify()
                file.stream.seek(0)
                if img.format.lower() not in ('jpeg', 'jpg', 'png'):
                    raise ValueError("Unsupported format")
            except Exception:
                return jsonify({
                    "success": False,
                    "error": "Invalid image file (only JPEG/PNG allowed)"
                }), 400

            # Сохранение файла
            filename = secure_filename(current_app.config['IDLE_LOGO'])
            upload_folder = current_app.config['UPLOAD_FOLDER']
            file_path = os.path.join(upload_folder, filename)
        
            # Создаем backup
            backup_path = None
            if os.path.exists(file_path):
                backup_path = f"{file_path}.bak"
                os.rename(file_path, backup_path)

            try:
                file.save(file_path)
                os.chmod(file_path, 0o644)

                # Обновляем логотип в плеере
                if not playback_service.restart_idle_logo(upload_folder, filename):
                    raise RuntimeError("Failed to update player")

                # Успешное завершение
                if backup_path and os.path.exists(backup_path):
                    os.unlink(backup_path)

                return jsonify({
                    "success": True,
                    "message": "Logo updated successfully",
                    "timestamp": int(time.time())
                })

            except Exception as e:
                # Восстановление из backup
                if backup_path and os.path.exists(backup_path):
                    if os.path.exists(file_path):
                        os.unlink(file_path)
                    os.rename(backup_path, file_path)
                    playback_service.restart_idle_logo(upload_folder, filename)

                current_app.logger.error(f"Logo upload failed: {str(e)}")
                return jsonify({
                    "success": False,
                    "error": str(e),
                    "recovered": backup_path is not None
                }), 500

        except Exception as e:
            current_app.logger.error(f"Unexpected error: {str(e)}")
            return jsonify({
                "success": False,
                "error": "Internal server error"
            }), 500

    @api_bp.route('/media/logo_status', methods=['GET'])
    @login_required
    def get_logo_status():
        try:
            logo_path = playback_service.get_current_logo_path()
            return jsonify({
                "success": True,
                "path": str(logo_path),
                "is_default": "placeholder.jpg" in str(logo_path),
                "exists": True,
                "filename": os.path.basename(logo_path)
            })
        except FileNotFoundError:
            return jsonify({
                "success": False,
                "error": "No logo files available",
                "exists": False
            }), 404
        except Exception as e:
            current_app.logger.error(f"Error getting logo status: {str(e)}")
            return jsonify({
                "success": False,
                "error": str(e)
            }), 500

    @api_bp.route('/media/<path:filename>', methods=['GET'])
    @login_required
    def serve_media(filename):
        try:
            upload_folder = current_app.config.get('UPLOAD_FOLDER', '/var/lib/dsign/media')
            file_path = os.path.join(upload_folder, filename)
        
            if not os.path.exists(file_path) or not os.path.isfile(file_path):
                abort(404)
            
            return send_from_directory(
                upload_folder,
                filename,
                mimetype=None,
                as_attachment=False,
                conditional=True
            )
        except Exception as e:
            current_app.logger.error(f"Error serving media file: {str(e)}")
            abort(404)
                
    @api_bp.route('/media/mpv_screenshot', methods=['GET'])
    @login_required
    def get_mpv_screenshot():
        try:
            screenshot_path = _on_air_screenshot_path(current_app.config['STATIC_FOLDER'])
            default_path = os.path.join(current_app.config['STATIC_FOLDER'], 'images', 'default-preview.jpg')
        
            # Hot path: this endpoint is polled by the UI.
            # Avoid expensive PIL open/verify here; do validation in the capture endpoint instead.
            if os.path.exists(screenshot_path) and os.path.getsize(screenshot_path) > 1024:
                return send_file(
                    screenshot_path,
                    mimetype='image/jpeg',
                    conditional=True,
                    max_age=0
                )
        
            return send_file(
                default_path,
                mimetype='image/jpeg',
                conditional=True,
                max_age=0
            )
        
        except Exception as e:
            current_app.logger.error(f"Screenshot error: {str(e)}")
            abort(500)
            
    @api_bp.route('/media/mpv_screenshot/capture', methods=['POST'])
    @api_rate_limit(*RATE_LIMIT_SCREENSHOT_CAPTURE, bucket="mpv_screenshot_capture")
    @login_required
    def force_screenshot_update():
        """Запуск systemd-сервиса для обновления скриншота"""
        try:
            # If Auto preview is Off, only allow explicit manual capture requests.
            # This prevents any background/implicit polling from starting screenshot.service.
            try:
                current_settings = settings_service.get_current_settings() if settings_service else {}
                display = current_settings.get("display") if isinstance(current_settings.get("display"), dict) else {}
                auto_interval = int(display.get("preview_auto_interval_sec") or 0)
            except Exception:
                auto_interval = 0

            intent = (request.headers.get("X-DSIGN-Preview-Intent") or "").strip().lower()
            is_manual = intent == "manual"
            if auto_interval <= 0 and not is_manual:
                return jsonify(
                    {
                        "success": True,
                        "skipped": True,
                        "reason": "auto_preview_off",
                        "retry_in_sec": 0,
                    }
                )

            # Audit: this endpoint is the only place that starts screenshot.service.
            # If the service triggers unexpectedly, this log helps identify the caller.
            try:
                current_app.logger.info(
                    "MPV screenshot capture requested",
                    extra={
                        "operation": "mpv_screenshot_capture",
                        "user": getattr(current_user, "username", None),
                        "remote_addr": request.headers.get("X-Forwarded-For") or request.remote_addr,
                        "user_agent": request.headers.get("User-Agent", ""),
                        "referer": request.headers.get("Referer", ""),
                    },
                )
            except Exception:
                # Never block capture due to logging issues
                pass

            # Check if CSRF token is present in form data or headers
            csrf_token = request.form.get('csrf_token') or request.headers.get('X-CSRFToken')
            if not csrf_token:
                current_app.logger.error("CSRF token missing")
                abort(403, description="CSRF token missing")
        
            try:
                validate_csrf(csrf_token)
            except Exception as e:
                current_app.logger.error(f"CSRF validation failed: {str(e)}")
                abort(403, description="Invalid CSRF token")

            nonlocal last_screenshot_capture_ts

            # Fast-path throttle: if we captured recently, don't start a new systemd job.
            now = time.time()
            with screenshot_capture_lock:
                if (now - last_screenshot_capture_ts) < screenshot_min_interval_sec:
                    wait_sec = round(screenshot_min_interval_sec - (now - last_screenshot_capture_ts), 2)
                    return jsonify({"success": True, "skipped": True, "retry_in_sec": wait_sec})
                # Reserve the slot; even if the systemd start fails, we keep a short cooldown to avoid storms.
                last_screenshot_capture_ts = now

            # Import subprocess here to avoid UnboundLocalError
            import subprocess
        
            # Start service
            result = subprocess.run(
                ['sudo', '-n', '/bin/systemctl', 'start', 'screenshot.service'],
                check=True,
                timeout=screenshot_systemctl_timeout_sec,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True
            )
    
            current_app.logger.info(f"Screenshot service started: {result.stdout}")

            # Best-effort validation (one-time cost, not on every GET poll).
            # systemctl "start" may return before the file is fully written, so we don't fail the request
            # if validation cannot be performed yet.
            try:
                screenshot_path = _on_air_screenshot_path(current_app.config['STATIC_FOLDER'])
                if os.path.exists(screenshot_path) and os.path.getsize(screenshot_path) > 1024:
                    with Image.open(screenshot_path) as img:
                        img.verify()
            except Exception as ve:
                current_app.logger.warning(f"Screenshot validation skipped/failed: {str(ve)}")

            return jsonify({"success": True, "skipped": False})

        except subprocess.TimeoutExpired as e:
            msg = (getattr(e, "stderr", None) or getattr(e, "stdout", None) or "").strip()
            if not msg:
                msg = str(e) or "timeout"
            current_app.logger.error(f"Service timeout: {msg}")
            return jsonify({"success": False, "error": "Service timeout"}), 500
    
        except subprocess.CalledProcessError as e:
            current_app.logger.error(f"Service failed: {e.stderr}")
            return jsonify({"success": False, "error": "Service failed"}), 500
    
        except Exception as e:
            current_app.logger.error(f"Unexpected error: {str(e)}", exc_info=True)
            return jsonify({"success": False, "error": "Internal error"}), 500
            
    @api_bp.route('/media/thumbnail/<filename>', methods=['GET'])
    @login_required
    def get_media_thumbnail(filename):
        try:
            # External media thumbnails: ext-<id>
            if str(filename).startswith("ext-"):
                svc = getattr(current_app, "external_media_service", None)
                if svc:
                    row = svc.get_by_key(str(filename))
                    if row is not None and str(getattr(row, "provider", "") or "").lower() == "webpage":
                        return send_from_directory(
                            str(Path(current_app.static_folder) / "images"),
                            "web-preview.svg",
                            mimetype="image/svg+xml",
                            max_age=86400,
                        )
                    p = svc.get_cached_thumbnail_path(str(filename))
                    if p and p.exists():
                        return send_from_directory(
                            str(p.parent),
                            p.name,
                            mimetype="image/jpeg",
                            max_age=86400,
                        )

            # Всегда используем .jpg в пути
            thumb_name = f"thumb_{Path(filename).stem}.jpg"
        
            # Пробуем отдать готовую миниатюру
            thumb_path = current_app.thumbnail_service.thumbnail_folder / thumb_name
            if thumb_path.exists():
                return send_from_directory(
                    current_app.thumbnail_service.thumbnail_folder,
                    thumb_name,
                    mimetype='image/jpeg',
                    max_age=86400
                )
        
            # Генерация новой миниатюры — в фоне, чтобы не блокировать открытие галереи/модалки на ffmpeg.
            _schedule_thumbnail_generation(current_app, filename)

        except Exception as e:
            current_app.logger.error(f"Thumbnail error: {str(e)}")

        # Fallback (short cache so a freshly generated thumbnail is picked up shortly).
        return send_from_directory(
            current_app.static_folder,
            'images/default-preview.jpg',
            max_age=3
        )
            
    @api_bp.route('/debug/thumbnails', methods=['GET'])
    @login_required
    def list_thumbnails():
        """Debug endpoint to list generated thumbnails"""
        thumb_dir = current_app.thumbnail_service.thumbnail_folder
        thumbs = []
        for f in thumb_dir.glob('thumb_*'):
            thumbs.append({
                'name': f.name,
                'size': f.stat().st_size,
                'modified': f.stat().st_mtime
            })
        return jsonify({'thumbnails': thumbs})

    @api_bp.route('/debug/thumbnail/<filename>', methods=['GET'])
    @login_required
    def get_thumbnail_debug(filename):
        """Debug endpoint to inspect a specific thumbnail"""
        thumb_path = current_app.thumbnail_service.thumbnail_folder / f"thumb_{filename}"
        if not thumb_path.exists():
            return jsonify({'error': 'Thumbnail not found'}), 404
        
        try:
            with Image.open(thumb_path) as img:
                return jsonify({
                    'filename': filename,
                    'size': thumb_path.stat().st_size,
                    'format': img.format,
                    'mode': img.mode,
                    'width': img.width,
                    'height': img.height
                })
        except Exception as e:
            return jsonify({'error': str(e)}), 500