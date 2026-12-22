# settings_service.py
import os
import re
import json
import logging
import traceback
import time
import zoneinfo
from typing import Optional, Dict, Any, Union, List
from pathlib import Path
from datetime import datetime
from flask import current_app
from dsign.extensions import db
from dsign.services.logger import ServiceLogger
from dsign.services.subprocess_limits import APLAY_LIST_TIMEOUT_SEC

class SettingsService:
    DEFAULT_SETTINGS = {
        "resolution": "1024x600",
        "aspect_ratio": "16:9",
        "rotation": 0,
        "overscan": False,
        "volume": 80,
        "mute": False,
        # Schedule clock (D2.4) — used by schedule_time.local_now()
        "timezone": "Europe/Moscow",
        "ntp_server": "pool.ntp.org",
        # Global MPV tweaks (flat keys mirrored at top level for UI / IPC).
        "mpv": {},
        "display": {
            "theme": "light",
            "refresh_rate": 30,
            "logo": "default.png",
            # HDMI output mode preset. "auto" relies on EDID; other values use EDID override
            # (compositor reload on x86, config.txt + reboot on Raspberry Pi).
            # Valid values: "auto" | "1080p60" | "4k30" | "4k60"
            "hdmi_mode_preset": "auto",
    "output_connector": "",
            # Auto preview capture interval (seconds). null/0 disables.
            "preview_auto_interval_sec": 0,
            # Video transcoding (upload-time normalization for smoother playback).
            # Default OFF because ffmpeg is slow on Pi 3B+ and uses significant CPU.
            "auto_transcode_videos": False,
            "transcode_target_resolution": "1920x1080",
            "transcode_target_fps": 25,
            "player_label": "",
        }
    }

    def __init__(self, settings_file: str, upload_folder: str, logger: Optional[Union[logging.Logger, ServiceLogger]] = None):
        """
        Инициализация сервиса настроек
        
        Args:
            settings_file: Путь к файлу настроек
            upload_folder: Папка для загрузки файлов
            logger: Логгер (ServiceLogger или стандартный logging.Logger)
        """
        self.settings_file = Path(settings_file)
        self.upload_folder = Path(upload_folder)
        self.logger = logger or ServiceLogger(self.__class__.__name__)
        self._ensure_directories()

        # Lightweight in-process cache to avoid repeated DB hits on frequent polling.
        # (Each process has its own cache; safe for correctness with short TTL.)
        self._cached_current_settings: Optional[Dict[str, Any]] = None
        self._cached_current_settings_ts: float = 0.0
        self._current_settings_cache_ttl_sec: float = 1.0

        # Avoid noisy logs on frequent polling: only log profile selection when it changes.
        self._last_logged_active_profile_key: Optional[str] = None

        # Cache for settings.json to avoid repeated disk I/O on frequent polling.
        self._cached_file_settings: Optional[Dict[str, Any]] = None
        self._cached_file_settings_mtime_ns: Optional[int] = None
        self._cached_file_settings_ts: float = 0.0
        self._file_settings_cache_ttl_sec: float = 0.5

    def _log_error(self, message: str, extra: Optional[Dict[str, Any]] = None):
        """Унифицированный метод для логирования ошибок"""
        extra_data = {'module': 'SettingsService'}
        if extra:
            extra_data.update(extra)
        # ServiceLogger.error does not accept exc_info; include stack trace as structured data.
        extra_data.setdefault('stack_trace', traceback.format_exc())
        self.logger.error(message, extra=extra_data)

    def _log_info(self, message: str, extra: Optional[Dict[str, Any]] = None):
        """Унифицированный метод для информационных логов"""
        extra_data = {'module': 'SettingsService'}
        if extra:
            extra_data.update(extra)
        self.logger.info(message, extra=extra_data)

    def _log_warning(self, message: str, extra: Optional[Dict[str, Any]] = None):
        """Унифицированный метод для предупреждений"""
        extra_data = {'module': 'SettingsService'}
        if extra:
            extra_data.update(extra)
        self.logger.warning(message, extra=extra_data)

    def _ensure_directories(self) -> None:
        """Создание необходимых директорий"""
        try:
            self.upload_folder.mkdir(exist_ok=True, parents=True)
            if not self.settings_file.parent.exists():
                self.settings_file.parent.mkdir(parents=True)
        except Exception as e:
            self._log_error(f"Failed to create directories: {str(e)}", 
                          extra={'action': 'create_directories'})
            raise RuntimeError("Failed to create settings directories")

    def load_settings(self) -> Dict[str, Any]:
        """Загрузка настроек из файла"""
        try:
            now = time.time()
            if (
                self._cached_file_settings is not None
                and (now - self._cached_file_settings_ts) < self._file_settings_cache_ttl_sec
            ):
                return self._cached_file_settings

            if self.settings_file.exists():
                try:
                    st = self.settings_file.stat()
                    mtime_ns = getattr(st, "st_mtime_ns", None) or int(st.st_mtime * 1_000_000_000)
                except Exception:
                    mtime_ns = None

                if (
                    self._cached_file_settings is not None
                    and mtime_ns is not None
                    and self._cached_file_settings_mtime_ns == mtime_ns
                ):
                    # File unchanged; refresh short TTL and avoid disk read.
                    self._cached_file_settings_ts = now
                    return self._cached_file_settings

                with open(self.settings_file, "r") as f:
                    settings = json.load(f)
                    # Only log when file content likely changed (mtime differs) to reduce noise.
                    self._log_info(
                        "Settings loaded from file",
                        extra={
                            "file_path": str(self.settings_file),
                            **({"mtime_ns": mtime_ns} if mtime_ns is not None else {}),
                        },
                    )
                    merged = {**self.DEFAULT_SETTINGS, **settings}
                    # Deep-merge display settings so new keys don't get lost.
                    file_display = settings.get("display") if isinstance(settings.get("display"), dict) else {}
                    merged["display"] = {**self.DEFAULT_SETTINGS.get("display", {}), **file_display}
                    self._cached_file_settings = merged
                    self._cached_file_settings_mtime_ns = mtime_ns
                    self._cached_file_settings_ts = now
                    return merged
            self._log_info("Using default settings (file not found)", 
                         extra={'file_path': str(self.settings_file)})
            merged = dict(self.DEFAULT_SETTINGS)
            self._cached_file_settings = merged
            self._cached_file_settings_mtime_ns = None
            self._cached_file_settings_ts = now
            return merged
        except json.JSONDecodeError as e:
            backup_path = self.settings_file.with_suffix(self.settings_file.suffix + ".corrupt")
            backup_created = False
            try:
                if self.settings_file.exists() and (
                    not backup_path.exists()
                    or backup_path.read_bytes() != self.settings_file.read_bytes()
                ):
                    backup_path.write_bytes(self.settings_file.read_bytes())
                    backup_created = True
            except OSError:
                pass
            self._log_error(f"Invalid settings file format: {str(e)}",
                          extra={'action': 'load_settings', 'corrupt_backup': str(backup_path) if backup_created else None})
            return dict(self.DEFAULT_SETTINGS)
        except Exception as e:
            self._log_error(f"Failed to load settings: {str(e)}", 
                          extra={'action': 'load_settings'})
            return self.DEFAULT_SETTINGS

    def set_master_audio(
        self,
        *,
        volume_percent: int | None = None,
        muted: bool | None = None,
    ) -> Dict[str, Any]:
        """Persist dashboard master volume (settings.json). Playback re-applies this to MPV."""
        settings = self.load_settings()
        if volume_percent is not None:
            settings["volume"] = int(max(0, min(100, int(volume_percent))))
        if muted is not None:
            settings["mute"] = bool(muted)
        self.save_settings(settings)
        return {
            "volume": int(settings.get("volume", self.DEFAULT_SETTINGS["volume"])),
            "mute": bool(settings.get("mute", False)),
        }

    def save_settings(self, settings: Dict[str, Any]) -> None:
        """Сохранение настроек в файл"""
        try:
            # Ensure display is deep-merged so defaults remain present on disk.
            to_save = {**self.DEFAULT_SETTINGS, **settings}
            base_display = self.DEFAULT_SETTINGS.get("display", {})
            cur_display = settings.get("display") if isinstance(settings.get("display"), dict) else {}
            to_save["display"] = {**base_display, **cur_display}
            with open(self.settings_file, "w") as f:
                json.dump(to_save, f, indent=4)
            self._log_info("Settings saved successfully", 
                         extra={'file_path': str(self.settings_file)})

            # Invalidate file cache (mtime will also change, but keep it explicit).
            self._cached_file_settings = None
            self._cached_file_settings_mtime_ns = None
            self._cached_file_settings_ts = 0.0
        except Exception as e:
            self._log_error(f"Failed to save settings: {str(e)}", 
                          extra={'action': 'save_settings'})
            raise RuntimeError("Failed to save settings")

    def get_settings(self) -> Dict[str, Any]:
        """Получение всех настроек (алиас для load_settings)"""
        return self.load_settings()

    def get_display_settings(self) -> Dict[str, Any]:
        """Получение настроек отображения"""
        settings = self.load_settings()
        return settings.get('display', self.DEFAULT_SETTINGS['display'])

    def get_logo_path(self) -> str:
        """Получение пути к логотипу"""
        logo_path = self.upload_folder / 'idle_logo.jpg'
        if logo_path.exists():
            self._log_debug("Logo path retrieved", 
                          extra={'logo_path': str(logo_path)})
            return str(logo_path)
        self._log_warning("Logo file not found", 
                        extra={'logo_path': str(logo_path)})
        return ""

    def get_settings_for_active_profile(self) -> Dict[str, Any]:
        """
        Получение настроек активного профиля (idle или плейлиста)
        
        Returns:
            dict: Настройки активного профиля
        """
        try:
            from dsign.models import PlaybackStatus, PlaylistProfileAssignment, PlaybackProfile
            
            if not current_app:
                self._log_error(
                    "Application context not available",
                    extra={'action': 'get_active_profile_settings'}
                )
                return self.DEFAULT_SETTINGS

            now_ts = datetime.now().timestamp()
            if (
                self._cached_current_settings is not None
                and (now_ts - self._cached_current_settings_ts) < self._current_settings_cache_ttl_sec
            ):
                return self._cached_current_settings

            # Base settings are stored in a JSON file (global settings like UI/display).
            # Profile settings are stored in DB and should override MPV-related keys when active.
            base_settings = self.load_settings()

            # Получаем текущий статус воспроизведения
            playback = db.session.query(PlaybackStatus).first()
            
            if playback and playback.status == 'playing' and playback.playlist_id:
                # Если есть активный плейлист, получаем его профиль
                assignment = db.session.query(PlaylistProfileAssignment).filter_by(
                    playlist_id=playback.playlist_id
                ).first()
                
                if assignment:
                    profile = db.session.query(PlaybackProfile).get(assignment.profile_id)
                    if profile:
                        active_key = f"playlist:{playback.playlist_id}:profile:{assignment.profile_id}"
                        if self._last_logged_active_profile_key != active_key:
                            self._log_info(
                                "Using playlist profile settings",
                                extra={'playlist_id': playback.playlist_id, 'profile_id': assignment.profile_id}
                            )
                            self._last_logged_active_profile_key = active_key
                        profile_settings = profile.settings or {}
                        base_no_mpv = {k: v for k, v in base_settings.items() if k != "mpv"}
                        mpv_layer = dict(base_settings.get("mpv") or {}) if isinstance(base_settings.get("mpv"), dict) else {}
                        settings = {**self.DEFAULT_SETTINGS, **base_no_mpv, **mpv_layer, **profile_settings}
                        # Preserve global display settings (logo, auto preview interval, etc.)
                        base_display = base_settings.get("display") if isinstance(base_settings.get("display"), dict) else {}
                        prof_display = profile_settings.get("display") if isinstance(profile_settings.get("display"), dict) else {}
                        settings["display"] = {**base_display, **prof_display}
                        self._cached_current_settings = settings
                        self._cached_current_settings_ts = now_ts
                        return settings
            
            # Если нет активного плейлиста, используем idle профиль
            idle_profile = db.session.query(PlaybackProfile).filter_by(
                profile_type='idle'
            ).order_by(PlaybackProfile.id.desc()).first()
            
            if idle_profile:
                active_key = f"idle:profile:{idle_profile.id}"
                if self._last_logged_active_profile_key != active_key:
                    self._log_info("Using idle profile settings", extra={'profile_id': idle_profile.id})
                    self._last_logged_active_profile_key = active_key
                profile_settings = idle_profile.settings or {}
                base_no_mpv = {k: v for k, v in base_settings.items() if k != "mpv"}
                mpv_layer = dict(base_settings.get("mpv") or {}) if isinstance(base_settings.get("mpv"), dict) else {}
                settings = {**self.DEFAULT_SETTINGS, **base_no_mpv, **mpv_layer, **profile_settings}
                base_display = base_settings.get("display") if isinstance(base_settings.get("display"), dict) else {}
                prof_display = profile_settings.get("display") if isinstance(profile_settings.get("display"), dict) else {}
                settings["display"] = {**base_display, **prof_display}
                self._cached_current_settings = settings
                self._cached_current_settings_ts = now_ts
                return settings

                # If there is no idle profile at all, auto-seed one to avoid repeated warnings
                # and to provide a stable "default" profile that can later be edited via UI/API.
                try:
                    seeded = PlaybackProfile(
                        name="Default idle",
                        profile_type='idle',
                        settings=dict(self.DEFAULT_SETTINGS),
                    )
                    db.session.add(seeded)
                    db.session.commit()
                    self._log_info("Seeded default idle profile", extra={'profile_id': seeded.id})
                    settings = {**self.DEFAULT_SETTINGS, **base_settings, **(seeded.settings or {})}
                    self._cached_current_settings = settings
                    self._cached_current_settings_ts = now_ts
                    return settings
                except Exception as e:
                    db.session.rollback()
                    self._log_warning("No active profile found, using default settings", extra={'seed_error': str(e)})
                    return {**self.DEFAULT_SETTINGS, **base_settings}
            base_no_mpv = {k: v for k, v in base_settings.items() if k != "mpv"}
            mpv_layer = dict(base_settings.get("mpv") or {}) if isinstance(base_settings.get("mpv"), dict) else {}
            return {**self.DEFAULT_SETTINGS, **base_no_mpv, **mpv_layer}

        except Exception as e:
            self._log_error(
                f"Failed to get active profile settings: {str(e)}",
                extra={'action': 'get_active_profile_settings'}
            )
            return self.DEFAULT_SETTINGS

    def get_current_settings(self) -> Dict[str, Any]:
        """Алиас для get_settings_for_active_profile (совместимость)"""
        return self.get_settings_for_active_profile()

    def set_display_mode_preset(self, preset: str) -> Dict[str, Any]:
        """
        Persist HDMI mode preset in settings.json.

        preset: "auto" | "1080p60" | "4k30" | "4k60"
        """
        if preset not in {"auto", "1080p60", "4k30", "4k60"}:
            raise ValueError("Invalid display preset")

        settings = self.load_settings()
        display = settings.get("display") if isinstance(settings.get("display"), dict) else {}
        display["hdmi_mode_preset"] = preset
        settings["display"] = display
        self.save_settings(settings)

        # Invalidate cache so UI immediately reflects the updated global setting.
        self._cached_current_settings = None
        self._cached_current_settings_ts = 0.0
        return settings

    def set_display_connector(self, connector: Optional[str]) -> Dict[str, Any]:
        """
        Persist the explicitly chosen display output port (x86), or None/empty
        for automatic selection. Stored at display.output_connector.
        """
        if connector is not None:
            connector = str(connector).strip()
            if connector and not re.fullmatch(r"(?:HDMI-A|DP)-\d+", connector):
                raise ValueError("Invalid display connector")

        settings = self.load_settings()
        display = settings.get("display") if isinstance(settings.get("display"), dict) else {}
        display["output_connector"] = connector or ""
        settings["display"] = display
        self.save_settings(settings)

        self._cached_current_settings = None
        self._cached_current_settings_ts = 0.0
        return settings

    def set_player_label(self, label: Any) -> Dict[str, Any]:
        """Persist operator-defined player name/location in settings.json → display.player_label."""
        clean = " ".join(str(label or "").split())[:120]
        settings = self.load_settings()
        display = settings.get("display") if isinstance(settings.get("display"), dict) else {}
        display["player_label"] = clean
        settings["display"] = display
        self.save_settings(settings)
        self._cached_current_settings = None
        self._cached_current_settings_ts = 0.0
        return settings

    def set_preview_auto_interval_sec(self, interval_sec: int) -> Dict[str, Any]:
        """
        Persist auto preview timer interval (seconds) in settings.json.
        0 disables.
        """
        if interval_sec not in {0, 300, 600, 900}:
            raise ValueError("Invalid preview interval")

        settings = self.load_settings()
        display = settings.get("display") if isinstance(settings.get("display"), dict) else {}
        display["preview_auto_interval_sec"] = interval_sec
        settings["display"] = display
        self.save_settings(settings)
        self._cached_current_settings = None
        self._cached_current_settings_ts = 0.0
        return settings

    def set_transcode_settings(self, enabled: bool, resolution: str, fps: int) -> Dict[str, Any]:
        """Persist upload-time transcode settings in settings.json."""
        enabled = bool(enabled)
        res = str(resolution or "").strip().lower()
        if not res or "x" not in res:
            raise ValueError("Invalid resolution")
        try:
            w_s, h_s = res.split("x", 1)
            w = int(w_s)
            h = int(h_s)
            if w < 320 or h < 240 or w > 7680 or h > 4320:
                raise ValueError("Invalid resolution")
        except Exception:
            raise ValueError("Invalid resolution")

        fps_i = int(fps)
        if fps_i not in {24, 25, 30}:
            raise ValueError("Invalid fps")

        settings = self.load_settings()
        display = settings.get("display") if isinstance(settings.get("display"), dict) else {}
        display["auto_transcode_videos"] = enabled
        display["transcode_target_resolution"] = f"{w}x{h}"
        display["transcode_target_fps"] = fps_i
        settings["display"] = display
        self.save_settings(settings)
        self._cached_current_settings = None
        self._cached_current_settings_ts = 0.0
        return settings

    _NTP_SERVER_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9.\-]{0,253}$")

    def validate_ntp_server(self, server: str) -> str:
        value = str(server or "").strip()
        if not value:
            raise ValueError("ntp_server is required")
        if len(value) > 255 or not self._NTP_SERVER_RE.match(value):
            raise ValueError("invalid ntp_server")
        return value

    def set_schedule_time_settings(
        self,
        *,
        timezone: Optional[str] = None,
        ntp_server: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Persist schedule timezone and NTP server (settings.json, D2.4)."""
        from dsign.services.schedule_time import validate_timezone

        settings = self.load_settings()
        if timezone is not None:
            settings["timezone"] = validate_timezone(timezone)
        if ntp_server is not None:
            settings["ntp_server"] = self.validate_ntp_server(ntp_server)
        self.save_settings(settings)
        self._cached_current_settings = None
        self._cached_current_settings_ts = 0.0
        return {
            "timezone": settings.get("timezone", self.DEFAULT_SETTINGS["timezone"]),
            "ntp_server": settings.get("ntp_server", self.DEFAULT_SETTINGS["ntp_server"]),
        }

    def update_mpv_settings(self, settings: Dict[str, Any], profile_type: str = None, playlist_id: int = None) -> bool:
        """
        Обновление настроек MPV и сохранение в профиль
        
        Args:
            settings: Словарь с настройками
            profile_type: Тип профиля ('idle' или 'playlist')
            playlist_id: ID плейлиста (если тип 'playlist')
            
        Returns:
            bool: Успешность операции
        """
        try:
            from dsign.models import PlaylistProfileAssignment, PlaybackProfile
            
            if not current_app:
                self._log_error("Application context not available", 
                              extra={'action': 'update_mpv_settings'})
                return False

            with current_app.app_context():
                if playlist_id:
                    # Обновляем профиль плейлиста
                    assignment = db.session.query(PlaylistProfileAssignment).filter_by(
                        playlist_id=playlist_id
                    ).first()
                    
                    if assignment:
                        profile = db.session.query(PlaybackProfile).get(assignment.profile_id)
                        if profile:
                            profile.settings = settings
                            db.session.commit()
                            self._log_info("Updated playlist profile settings", 
                                         extra={'playlist_id': playlist_id, 
                                               'profile_id': assignment.profile_id})
                            return True
                elif profile_type:
                    # Обновляем idle профиль
                    profile = db.session.query(PlaybackProfile).filter_by(
                        profile_type=profile_type
                    ).first()
                    
                    if profile:
                        profile.settings = settings
                        db.session.commit()
                        self._log_info("Updated idle profile settings", 
                                     extra={'profile_id': profile.id})
                        return True
                
                self._log_warning("No matching profile found for update", 
                                extra={'profile_type': profile_type, 
                                      'playlist_id': playlist_id})
                return False
                
        except Exception as e:
            self._log_error(f"Failed to update MPV settings: {str(e)}", 
                          extra={'action': 'update_mpv_settings'})
            if current_app:
                db.session.rollback()
            return False

    @staticmethod
    def _parse_aplay_hdmi_pch_devices() -> list[tuple[str, str]]:
        """Return [(dev_index, description), ...] for hdmi:CARD=PCH,DEV=N from aplay -L."""
        try:
            import subprocess

            out = subprocess.run(
                ["aplay", "-L"], capture_output=True, text=True, check=False, timeout=APLAY_LIST_TIMEOUT_SEC
            ).stdout or ""
        except Exception:
            return []
        devices: list[tuple[str, str]] = []
        lines = out.splitlines()
        for i, line in enumerate(lines):
            if not line.startswith("hdmi:CARD=PCH,DEV="):
                continue
            try:
                dev = line.split("DEV=", 1)[1].strip()
            except Exception:
                continue
            desc = lines[i + 1].strip() if i + 1 < len(lines) else ""
            devices.append((dev, desc))
        return devices

    def _read_drm_connected_connector(self) -> Optional[str]:
        """Active DRM connector name (e.g. card0-DP-1) from sysfs."""
        try:
            drm_root = Path("/sys/class/drm")
            if not drm_root.exists():
                return None
            connectors = [
                p for p in drm_root.glob("card*-*")
                if p.is_dir() and (p / "status").exists()
            ]
            for conn in sorted(connectors, key=lambda p: p.name):
                try:
                    status = (conn / "status").read_text(encoding="utf-8", errors="ignore").strip().lower()
                except Exception:
                    status = ""
                if status == "connected":
                    return conn.name
        except Exception:
            return None
        return None

    def _parse_pch_eld_endpoints(self) -> list[tuple[str, str, str]]:
        """Return [(eld_pin, monitor_name, conn_type), ...] for valid PCH ELD endpoints."""
        card = self._pch_card_index()
        if card is None:
            return []
        card_dir = Path(f"/proc/asound/card{card}")
        if not card_dir.is_dir():
            return []
        out: list[tuple[str, str, str]] = []
        for eld_path in sorted(card_dir.glob("eld#*")):
            try:
                text = eld_path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            valid_m = re.search(r"eld_valid\s*\|\s*(\d+)", text)
            if valid_m and valid_m.group(1).strip() != "1":
                continue
            monitor_m = re.search(r"monitor_name\s*\|\s*(.+)", text)
            monitor = (monitor_m.group(1).strip() if monitor_m else "") or ""
            conn_m = re.search(r"(?:conn_type|connection_type)\s*\|\s*(.+)", text, re.I)
            conn = (conn_m.group(1).strip() if conn_m else "") or ""
            eld_pin = eld_path.name.replace("eld#", "", 1)
            out.append((eld_pin, monitor, conn))
        return out

    @staticmethod
    def _aplay_desc_is_generic_hdmi(desc: str) -> bool:
        d = (desc or "").strip().upper()
        if not d:
            return True
        if re.search(r"HDMI\s*\d+\s*$", d):
            return True
        return d in ("HDA INTEL PCH", "DEFAULT")

    def _pch_active_display_audio_dev(self) -> Optional[str]:
        """
        ALSA DEV index for audio on the monitor behind the active DRM connector (DP or HDMI).

        ELD pin numbers (``eld#2.0``) are **not** ALSA ``DEV=N`` indices — match by monitor
        name from ELD to ``aplay -L`` descriptions (e.g. M2766UPB → DEV=0).
        """
        aplay = self._parse_aplay_hdmi_pch_devices()
        if not aplay:
            return None

        connector = self._read_drm_connected_connector() or ""
        upper_conn = connector.upper()
        want_dp = "-DP-" in upper_conn or upper_conn.endswith("-DP-1") or "-DP-" in upper_conn
        want_hdmi = "HDMI" in upper_conn and not want_dp

        elds = self._parse_pch_eld_endpoints()
        ranked_elds: list[tuple[str, str, str]] = []
        for eld_pin, monitor, conn in elds:
            cu = conn.upper()
            if want_dp and ("DP" in cu or "DISPLAYPORT" in cu):
                ranked_elds.insert(0, (eld_pin, monitor, conn))
            elif want_hdmi and "HDMI" in cu:
                ranked_elds.insert(0, (eld_pin, monitor, conn))
            else:
                ranked_elds.append((eld_pin, monitor, conn))

        for _eld_pin, monitor, _conn in ranked_elds:
            mon = monitor.strip()
            if not mon or mon.upper() in ("HDMI", "DP", "DISPLAYPORT"):
                continue
            for adev, desc in aplay:
                if mon.upper() in desc.upper():
                    return adev

        for adev, desc in aplay:
            if not self._aplay_desc_is_generic_hdmi(desc):
                return adev

        return aplay[0][0]

    def _pch_hdmi_mpv_device(self, *, hdmi_dev: Optional[str] = None) -> Optional[str]:
        """
        Intel HDA PCH digital endpoint for mpv (HDMI or DisplayPort — same ALSA namespace).

        Picks the ALSA DEV behind the connected DRM output. Override with
        settings.json → mpv.audio-hdmi-dev or env DSIGN_ALSA_HDMI_DEV.
        """
        for candidate in (hdmi_dev, os.getenv("DSIGN_ALSA_HDMI_DEV")):
            s = str(candidate or "").strip()
            if s.isdigit():
                return f"alsa/hdmi:CARD=PCH,DEV={s}"
        devices = self._parse_aplay_hdmi_pch_devices()
        if not devices:
            return None
        pick = self._pch_active_display_audio_dev()
        desc = ""
        if pick is not None:
            for dev, d in devices:
                if dev == pick:
                    desc = d
                    break
        else:
            pick, desc = devices[0]
        drm = self._read_drm_connected_connector()
        elds = self._parse_pch_eld_endpoints()
        eld_match = next(
            (
                {"eld_pin": p, "monitor": m, "conn": c}
                for p, m, c in elds
                if m and pick is not None
                and m.upper() in (desc or "").upper()
            ),
            None,
        )
        self._log_info(
            "PCH active display audio endpoint",
            extra={
                "dev": pick,
                "description": desc,
                "drm_connector": drm,
                "eld_match": eld_match,
            },
        )
        return f"alsa/hdmi:CARD=PCH,DEV={pick}"

    def _pch_card_index(self) -> Optional[int]:
        try:
            p = Path("/proc/asound/cards")
            if not p.exists():
                return None
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                m = re.match(r"^\s*(\d+)\s+\[([^\]]+)\]", line)
                if m and "PCH" in (m.group(2) or "").upper():
                    return int(m.group(1))
        except Exception:
            return None
        return None

    def unmute_pch_digital_outputs(self, *, dev: Optional[str] = None) -> None:
        """
        Intel HDA: mpv ``volume`` is software gain; IEC958/HDMI ALSA controls may stay muted.
        Best-effort unmute for signage PCs where ``_alsa_hdmi_has_simple_pcm`` is false.
        """
        import subprocess

        card = self._pch_card_index()
        if card is None:
            return
        dev_idx: Optional[int] = None
        if dev is not None and str(dev).strip().isdigit():
            dev_idx = int(str(dev).strip())

        touched: list[str] = []
        for idx in range(8):
            for ctl in (f"IEC958,{idx}", f"HDMI,{idx}"):
                for args in ("unmute", "100%"):
                    try:
                        subprocess.run(
                            ["amixer", "-c", str(card), "sset", ctl, args],
                            check=False,
                            timeout=2.0,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    except Exception:
                        pass
                touched.append(ctl)

        try:
            out = subprocess.check_output(
                ["amixer", "-c", str(card), "scontrols"],
                text=True,
                stderr=subprocess.STDOUT,
                timeout=3.0,
            )
            names = re.findall(r"Simple mixer control '([^']+)'", out)
        except Exception:
            names = []
        keywords = ("IEC958", "HDMI", "DP", "DIGITAL", "S/PDIF", "PCM")
        for name in names:
            upper = name.upper()
            if not any(k in upper for k in keywords):
                continue
            for args in ([name, "unmute"], [name, "100%"]):
                try:
                    subprocess.run(
                        ["amixer", "-c", str(card), "sset", *args],
                        check=False,
                        timeout=2.0,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    pass
            touched.append(name)

        # ALC897: Auto-Mute can silence digital outputs when the jack is empty.
        for ctl, val in (
            ("Auto-Mute Mode", "Disabled"),
            ("Master", "80%"),
            ("Headphone", "80%"),
            ("Speaker", "80%"),
        ):
            if ctl in names:
                try:
                    subprocess.run(
                        ["amixer", "-c", str(card), "sset", ctl, val],
                        check=False,
                        timeout=2.0,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    subprocess.run(
                        ["amixer", "-c", str(card), "sset", ctl, "unmute"],
                        check=False,
                        timeout=2.0,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    touched.append(ctl)
                except Exception:
                    pass

        try:
            contents = subprocess.check_output(
                ["amixer", "-c", str(card), "contents"],
                text=True,
                stderr=subprocess.STDOUT,
                timeout=4.0,
            )
            for m in re.finditer(r"numid=(\d+),iface=MIXER,name='([^']+)'", contents):
                numid, name = m.group(1), m.group(2)
                upper = name.upper()
                if "PLAYBACK SWITCH" not in upper and "IEC958" not in upper and "HDMI" not in upper:
                    continue
                if dev_idx is not None and f",{dev_idx}" not in name and f"={dev_idx}" not in name:
                    if "IEC958" in upper or "HDMI" in upper:
                        pass
                    else:
                        continue
                try:
                    subprocess.run(
                        ["amixer", "-c", str(card), "cset", f"numid={numid}", "on"],
                        check=False,
                        timeout=2.0,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    touched.append(f"numid={numid}")
                except Exception:
                    pass
        except Exception:
            pass

        if dev_idx is not None:
            for ctl in (f"IEC958,{dev_idx}", f"HDMI,{dev_idx}"):
                for args in ("unmute", "100%"):
                    try:
                        subprocess.run(
                            ["amixer", "-c", str(card), "sset", ctl, args],
                            check=False,
                            timeout=2.0,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    except Exception:
                        pass

        if touched:
            self._log_info(
                "ALSA PCH digital outputs unmuted",
                extra={"card": card, "dev": dev_idx, "controls": touched[:12]},
            )

    def expand_audio_route(self, route: str, *, settings: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
        """
        Map UI audio-route to mpv ao + audio-device.

        Notes:
        - Keep defaults conservative: `dsign-mpv.service` forces `--ao=alsa` for headless reliability.
        - On non-Pi (x86), users may set a working default via `/etc/asound.conf` or select a
          specific ALSA device from the MPV Advanced dialog.
        - ``settings["mpv"]["audio-device"]`` overrides route mapping; ``audio-hdmi-dev`` picks PCH DEV.
        """
        mpv_cfg: Dict[str, Any] = {}
        if isinstance(settings, dict) and isinstance(settings.get("mpv"), dict):
            mpv_cfg = settings["mpv"]
        explicit = str(mpv_cfg.get("audio-device") or "").strip()
        if explicit and explicit.lower() not in ("", "auto"):
            return {"ao": "alsa", "audio-device": explicit}
        hdmi_dev = mpv_cfg.get("audio-hdmi-dev")
        hdmi_dev_s = str(hdmi_dev).strip() if hdmi_dev is not None else None
        r = (route or "auto").strip().lower()
        pch_hdmi = self._pch_hdmi_mpv_device(
            hdmi_dev=hdmi_dev_s if hdmi_dev_s and hdmi_dev_s.isdigit() else None
        )
        if r == "hdmi":
            if pch_hdmi:
                return {"ao": "alsa", "audio-device": pch_hdmi}
            # Pi 4 exposes vc4hdmi0 / vc4hdmi1 (not "vc4hdmi").
            return {"ao": "alsa", "audio-device": "alsa/hdmi:CARD=vc4hdmi0,DEV=0"}
        if r in ("dp", "displayport"):
            if pch_hdmi:
                return {"ao": "alsa", "audio-device": pch_hdmi}
            return {"ao": "alsa", "audio-device": "auto"}
        if r in ("headphones", "jack", "analog"):
            try:
                import subprocess

                out = subprocess.run(
                    ["aplay", "-L"], capture_output=True, text=True, check=False, timeout=APLAY_LIST_TIMEOUT_SEC
                ).stdout or ""
                has_pch = "CARD=PCH" in out
            except Exception:
                has_pch = False
            if has_pch:
                return {"ao": "alsa", "audio-device": "alsa/hw:CARD=PCH,DEV=0"}
            return {"ao": "alsa", "audio-device": "alsa/plughw:CARD=Headphones,DEV=0"}
        if r in ("auto", ""):
            if pch_hdmi:
                return {"ao": "alsa", "audio-device": pch_hdmi}
        return {"ao": "alsa", "audio-device": "auto"}

    @staticmethod
    def _alsa_dev_index_from_mpv_device(adev: str) -> Optional[str]:
        s = str(adev or "")
        if "DEV=" not in s:
            return None
        dev = s.rsplit("DEV=", 1)[-1].strip()
        return dev if dev.isdigit() else None

    def build_mpv_audio_updates(self, *, settings: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
        """Unmute Intel PCH ALSA mixers and resolve mpv ao/audio-device from settings."""
        if settings is None:
            settings = self.load_settings()
        mpv_cfg = settings.get("mpv") if isinstance(settings.get("mpv"), dict) else {}
        route = mpv_cfg.get("audio-route")
        route_s = (
            str(route).strip().lower()
            if route is not None and str(route).strip()
            else "auto"
        )
        updates = self.expand_audio_route(route_s, settings=settings)
        self.unmute_pch_digital_outputs(
            dev=self._alsa_dev_index_from_mpv_device(str(updates.get("audio-device") or ""))
        )
        return updates

    def save_global_mpv_and_apply(self, raw: Dict[str, Any], mpv_manager=None) -> bool:
        """
        Persist advanced MPV options under settings.json → \"mpv\" and optionally apply live via IPC.
        """
        try:
            from dsign.config.mpv_settings_schema import MPV_SETTINGS_SCHEMA

            out: Dict[str, Any] = {}
            for key, meta in MPV_SETTINGS_SCHEMA.items():
                if key not in raw:
                    continue
                val = raw.get(key)
                stype = (meta or {}).get("type")
                if stype == "boolean":
                    out[key] = bool(val) if not isinstance(val, str) else val.lower() in ("1", "true", "yes", "on")
                elif stype == "range":
                    try:
                        out[key] = float(val)
                    except (TypeError, ValueError):
                        continue
                elif stype == "number":
                    s = str(val).strip() if val is not None else ""
                    if s == "":
                        continue
                    try:
                        out[key] = int(float(s))
                    except (TypeError, ValueError):
                        continue
                elif stype == "select":
                    opts = (meta or {}).get("options") or []
                    if val not in opts:
                        continue
                    out[key] = val
                else:
                    if val is not None and str(val).strip() != "":
                        out[key] = val

            settings = self.load_settings()
            merged_mpv = dict(settings.get("mpv") or {})
            merged_mpv.update(out)
            settings["mpv"] = merged_mpv
            self.save_settings(settings)
            self._cached_current_settings = None
            self._cached_current_settings_ts = 0.0

            if mpv_manager is not None and hasattr(mpv_manager, "update_settings"):
                apply_map: Dict[str, Any] = dict(out)
                route = apply_map.pop("audio-route", None)
                if route is not None:
                    self.unmute_pch_digital_outputs()
                    apply_map.update(self.build_mpv_audio_updates(settings=settings))
                mpv_manager.update_settings(apply_map)

            return True
        except Exception as e:
            self._log_error(f"save_global_mpv_and_apply failed: {str(e)}", extra={"action": "save_global_mpv"})
            return False