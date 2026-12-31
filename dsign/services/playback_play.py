"""Playlist play() implementation extracted from PlaylistManager (H-REF PR4)."""

from __future__ import annotations

import os
import re
import subprocess
import time
import traceback
from pathlib import Path
from threading import Lock, Thread, current_thread
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from .playback_constants import PlaybackConstants
from . import pdf_presenter

if TYPE_CHECKING:
    from .playlist_management import PlaylistManager


_AIRPLAY_STUB_HTML = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>AirPlay</title>
<style>
  html, body {{ margin:0; height:100%; background:#000; color:#fff;
    font-family:'DejaVu Sans', system-ui, sans-serif;
    display:flex; flex-direction:column; align-items:center; justify-content:center;
    gap:26px; text-align:center; user-select:none; cursor:none; }}
  .glyph {{ width:230px; height:230px; }}
  .brand {{ font-size:54px; font-weight:600; }}
  .hint {{ font-size:30px; color:#9aa0a6; }}
  .name {{ font-size:78px; font-weight:700; margin-top:20px; }}
  .pin {{ font-size:50px; color:#e8eaed; }}
  .pin b {{ color:#fff; letter-spacing:16px; font-weight:700; }}
</style>
</head>
<body>
<svg class="glyph" viewBox="0 0 200 200" fill="none" stroke="#fff" stroke-width="9" stroke-linecap="round">
  <path d="M55 175 A 45 45 0 0 1 145 175"/>
  <path d="M32 175 A 68 68 0 0 1 168 175"/>
  <path d="M72 185 L128 185 L100 138 Z" fill="#fff" stroke="none"/>
</svg>
<div class="brand">AirPlay</div>
<div class="hint">Приёмник активен</div>
<div class="name">{name}</div>
<div class="pin">PIN для подключения: <b>{pin}</b></div>
</body>
</html>
"""


class PlaybackPlayRunner:
    """Resolves playlist items, picks playback mode, starts engine thread."""

    def __init__(self, pm: "PlaylistManager") -> None:
        self._pm = pm
        # Serializes cast sessions (airplay/wincast): two receivers on the
        # same screen fight each other; two uxplay instances with the same
        # DeviceID cause an mDNS NameConflict that kills the newcomer.
        self._cast_session_lock = Lock()
        self._cast_session_thread: Optional[Thread] = None

    def _run_airplay_mode(
        self,
        playlist_row,
        *,
        preserve_stall_tracking: bool,
        source: str,
        rule_id: Optional[int],
    ) -> bool:
        return self._run_cast_mode(
            playlist_row,
            mode="airplay",
            preserve_stall_tracking=preserve_stall_tracking,
            source=source,
            rule_id=rule_id,
        )

    def _run_wincast_mode(
        self,
        playlist_row,
        *,
        preserve_stall_tracking: bool,
        source: str,
        rule_id: Optional[int],
    ) -> bool:
        return self._run_cast_mode(
            playlist_row,
            mode="wincast",
            preserve_stall_tracking=preserve_stall_tracking,
            source=source,
            rule_id=rule_id,
        )

    def _run_cast_mode(
        self,
        playlist_row,
        *,
        mode: str,
        preserve_stall_tracking: bool,
        source: str,
        rule_id: Optional[int],
    ) -> bool:
        """Serialize cast sessions; a play of another mode takes the screen.

        The previous session is signalled to end BEFORE we wait on its lock:
        its loop notices the bumped play seq and releases within seconds.
        """
        pm = self._pm
        lock = self._cast_session_lock
        acquired = False
        try:
            acquired = lock.acquire(timeout=0.1)
        except Exception:
            acquired = False
        if not acquired:
            try:
                pm._signal_play_threads_stop()
            except Exception:
                pass
            try:
                acquired = lock.acquire(timeout=15.0)
            except Exception:
                acquired = False
        if not acquired:
            # A cast session is still running (that is why the lock is held)
            # — report success so the caller does not roll back the live
            # session's status.
            holder = self._cast_session_thread
            if holder is not None and holder.is_alive():
                pm.logger.info("Cast: session already running; play is a no-op")
                return True
            pm.logger.error("Cast: previous session did not release in time")
            return False
        self._cast_session_thread = current_thread()
        try:
            if mode == "wincast":
                return self._run_wincast_session(
                    playlist_row,
                    preserve_stall_tracking=preserve_stall_tracking,
                    source=source,
                    rule_id=rule_id,
                )
            return self._run_airplay_session(
                playlist_row,
                preserve_stall_tracking=preserve_stall_tracking,
                source=source,
                rule_id=rule_id,
            )
        finally:
            self._cast_session_thread = None
            try:
                lock.release()
            except Exception:
                pass

    def _cast_preamble(
        self,
        pid: int,
        *,
        preserve_stall_tracking: bool,
        source: str,
        rule_id: Optional[int],
    ) -> Optional[int]:
        """Claim the run exactly like media playback; returns the play seq.

        Stop bumps the seq and (unlike _stop_event) never clears it, so cast
        loops can always tell "this session was superseded" from "client
        disconnected".
        """
        pm = self._pm
        pm.mark_play_starting()
        pm._stop_play_thread(
            preserve_stall_tracking=preserve_stall_tracking,
            halt_mpv=False,
        )
        try:
            pm._cancel_content_cache_prefetches()
        except Exception:
            pass
        try:
            pm._prune_media_backoff()
        except Exception:
            pass
        if not pm._acquire_play_handoff(playlist_id=pid):
            return None
        try:
            play_seq = pm._begin_play_seq()
        finally:
            pm._release_play_handoff()
        # This Play owns the run — clear sticky stop left by a previous Stop.
        try:
            pm._stop_event.clear()
        except Exception:
            pass
        pm._set_playback_active_marker(True)
        pm._audio_route_applied_for_play = False
        try:
            pm._persist_playback_status(
                playlist_id=pid,
                status="playing",
                source=source,
                rule_id=int(rule_id) if source == "schedule" and rule_id is not None else None,
                clear_rule=(str(source) != "schedule"),
            )
        except Exception:
            try:
                pm.db_session.rollback()
            except Exception:
                pass

        with pm._app_context():
            try:
                from ..models import PlaybackStatus

                row = pm.db_session.get(PlaybackStatus, 1)
                if row is None:
                    row = PlaybackStatus(id=1)
                    pm.db_session.add(row)
                row.status = "playing"
                row.playlist_id = pid
                row.source = source
                row.rule_id = int(rule_id) if (source == "schedule" and rule_id is not None) else None
                pm.db_session.commit()
            except Exception:
                pm.db_session.rollback()
        return play_seq

    @staticmethod
    def _output_current_mode(env: Dict[str, str]):
        """(connector, "WxH@Hz") of the current video mode, via wlr-randr."""
        try:
            out = subprocess.run(
                ["wlr-randr"],
                env=env,
                timeout=5.0,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                universal_newlines=True,
            ).stdout
        except Exception:
            return None, None
        connector = None
        current = None
        for line in out.splitlines():
            if line and not line.startswith((" ", "\t")):
                connector = line.split()[0]
                continue
            m = re.search(r"(\d+x\d+) px, ([0-9.]+) Hz.*\bcurrent\b", line)
            if m and connector:
                current = f"{m.group(1)}@{float(m.group(2)):.0f}"
        return connector, current

    @staticmethod
    def _output_set_mode(env: Dict[str, str], connector: str, mode: str) -> bool:
        try:
            subprocess.run(
                ["wlr-randr", "--output", connector, "--mode", mode],
                env=env,
                timeout=10.0,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception:
            return False

    def _airplay_switch_to_1080p(self, env: Dict[str, str], pm) -> Optional[tuple]:
        connector, current = self._output_current_mode(env)
        if not connector or not current or current == "1920x1080@60":
            return None
        pm.logger.info(
            "AirPlay: switching output to 1920x1080@60 for the session",
            extra={"connector": connector, "from_mode": current},
        )
        if self._output_set_mode(env, connector, "1920x1080@60"):
            return (connector, current)
        return None

    def _run_airplay_session(
        self,
        playlist_row,
        *,
        preserve_stall_tracking: bool,
        source: str,
        rule_id: Optional[int],
    ) -> bool:
        """AirPlay receiver session: run uxplay until stopped/switched.

        The TV keeps the idle stub until a client connects; uxplay then
        opens a fullscreen window with the stream. When the client
        disconnects the receiver reopens and waits for the next one.
        """
        pm = self._pm
        pid = int(playlist_row.id)
        label = ""
        try:
            if pm._settings_service is not None:
                st = pm._settings_service.load_settings()
                label = str((st.get("display") or {}).get("player_label") or "")
        except Exception:
            pass
        name = (str(playlist_row.airplay_name or "") or "").strip() or label or "DSign AirPlay"
        pin = (str(playlist_row.airplay_pin or "") or "").strip()
        # uxplay mangles non-ASCII names into "________" on the network —
        # fall back to an ASCII-safe name if one slipped through.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _\-]{0,119}", name):
            ascii_name = label if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _\-]{0,119}", (label or "").strip() or "") else ""
            name = (ascii_name.strip() or "DSign AirPlay")

        play_seq = self._cast_preamble(
            pid,
            preserve_stall_tracking=preserve_stall_tracking,
            source=source,
            rule_id=rule_id,
        )
        if play_seq is None:
            return False

        def _superseded() -> bool:
            try:
                return not pm._is_play_seq_current(int(play_seq))
            except Exception:
                return True

        try:
            pm._set_current_media_label(f"AirPlay · {name}")
        except Exception:
            pass
        pm.logger.info(
            "AirPlay receiver session started",
            extra={"playlist_id": pid, "airplay_name": name},
        )

        # Free the screen: halt mpv content, then show a dedicated AirPlay
        # stub (black screen with receiver name + PIN) via the web viewer
        # kiosk; fall back to the plain idle logo if the kiosk cannot start.
        try:
            pm._mpv_manager._send_command({"command": ["stop"]}, timeout=3.0, max_attempts=1)
        except Exception:
            pass
        stub_shown = False
        viewer_proc = None
        try:
            import html as _html

            stub_path = Path("/run/dsign/airplay-stub.html")
            stub_path.write_text(
                _AIRPLAY_STUB_HTML.format(
                    name=_html.escape(name),
                    pin=_html.escape(pin or "----"),
                ),
                encoding="utf-8",
            )
            viewer = getattr(pm, "_web_viewer", None)
            if viewer is not None and viewer.start(f"file://{stub_path}"):
                stub_shown = True
                viewer_proc = getattr(viewer, "_proc", None)
        except Exception:
            stub_shown = False
        if not stub_shown:
            try:
                pm._logo_manager.display_idle_logo()
            except Exception:
                pass

        env = dict(os.environ)
        try:
            wayland_env = Path("/var/lib/dsign/config/wayland.env")
            if wayland_env.is_file():
                for line in wayland_env.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, _, v = line.partition("=")
                        env[k.strip()] = v.strip().strip('"').strip("'")
        except Exception:
            pass
        env.setdefault("WAYLAND_DISPLAY", "wayland-0")
        # UTF-8 locale: without it uxplay cannot encode a non-ASCII receiver
        # name and advertises "________ ..." instead of the real name.
        env["LC_ALL"] = "C.UTF-8"
        env["LANG"] = "C.UTF-8"

        # waylandsink (the uxplay video sink) does not render when the
        # compositor runs the panel at 4K on this stack; it works at 1080p.
        # Switch the output for the session and restore the previous mode
        # when the session ends — the rest of the time the panel keeps its
        # configured (e.g. 4K) mode.
        prev_mode = self._airplay_switch_to_1080p(env, pm)

        # -nh: advertise exactly the configured name (no "@hostname" suffix).
        # -vs: plain waylandsink dies with wl_shm "Invalid stride (1496)" on
        # portrait iPhone streams (NV12, odd width) — wlroots rejects the
        # shared-memory buffer and the window never appears. Forcing BGRx
        # through videoconvert makes the stride canonical and works for both
        # portrait and landscape; cost is ~2% CPU. glimagesink renders a
        # small centered island and is not an option on this stack.
        # -h265: let clients send HEVC — roughly half the bitrate of h264 for
        # the same quality; on a jittery Wi-Fi path the lighter stream keeps
        # flowing where h264 stalls and freezes.
        # -s: request 16:9 — otherwise macOS mirrors in the MacBook's native
        # 16:10 (1728x1080), which letterboxes/crops on a 16:9 TV.
        cmd = ["uxplay", "-n", name, "-nh", "-fs", "-vs", "videoconvert ! video/x-raw,format=BGRx ! waylandsink", "-h265", "-s", "1920x1080@60"]
        if pin:
            cmd += ["-pin", pin]
        # Route AirPlay audio to the same ALSA output the player is
        # configured for. autoaudiosink picks the analog jack (default
        # device) and the TV stays silent. The resolver returns mpv-style
        # "alsa/<device>" strings — strip the ao prefix for alsasink.
        try:
            adev = pm._resolved_audio_device_for_loadfile()
        except Exception:
            adev = None
        if adev:
            adev = str(adev).strip()
            if adev.startswith("alsa/"):
                adev = adev[len("alsa/"):]
            if adev and adev.lower() != "auto":
                cmd += ["-as", f"alsasink device={adev}"]

        def _ensure_fullscreen(proc_ref) -> None:
            # uxplay's own -fs request is not honored on this labwc/Wayland
            # stack — the video window opens tiny/floating over the AirPlay
            # stub, and the scaled-down picture looks like a "blurry frame".
            # Watch for the window to appear and fullscreen it once per
            # appearance, for as long as this uxplay instance lives.
            wlrctl_env = {
                "WAYLAND_DISPLAY": env.get("WAYLAND_DISPLAY", "wayland-0"),
                "XDG_RUNTIME_DIR": env.get("XDG_RUNTIME_DIR", ""),
                "PATH": env.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            }

            def _toplevel_list() -> str:
                try:
                    out = subprocess.run(
                        ["wlrctl", "toplevel", "list"],
                        env=wlrctl_env,
                        timeout=3.0,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        universal_newlines=True,
                    )
                    return out.stdout or ""
                except Exception:
                    return ""

            seen = False
            while proc_ref.poll() is None and not pm._stop_event.is_set():
                present = "uxplay" in _toplevel_list()
                if present and not seen:
                    try:
                        subprocess.run(
                            ["wlrctl", "toplevel", "fullscreen", "app_id:uxplay"],
                            env=wlrctl_env,
                            timeout=3.0,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    except Exception:
                        pass
                seen = present
                time.sleep(2.0)

        rc = 0
        try:
            while not _superseded():
                if pm._stop_event.is_set():
                    break
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                )
                Thread(target=_ensure_fullscreen, args=(proc,), daemon=True).start()
                pm._active_playlist_id = pid
                while proc.poll() is None:
                    if pm._stop_event.wait(1.0) or _superseded():
                        break
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        proc.kill()
                if _superseded() or pm._stop_event.is_set():
                    break
                # Client disconnected: reopen the receiver for the next one.
                pm.logger.info(
                    "AirPlay client disconnected; reopening receiver",
                    extra={"playlist_id": pid},
                )
                for _ in range(30):
                    if pm._stop_event.wait(0.1) or _superseded():
                        break
        except FileNotFoundError:
            pm.logger.error("uxplay binary not found — install the uxplay package")
            rc = 1
        except Exception as e:
            pm.logger.error(f"AirPlay session failed: {e}")
            rc = 1
        finally:
            pm._active_playlist_id = None
            if prev_mode:
                try:
                    pm.logger.info(
                        "AirPlay: restoring output mode",
                        extra={"mode": prev_mode[1]},
                    )
                    self._output_set_mode(env, prev_mode[0], prev_mode[1])
                except Exception:
                    pass
            try:
                # Stop the kiosk only if it is still THIS session's viewer —
                # a newer play may already have started its own stub, and a
                # blind stop() here would kill it (race: superseded session).
                viewer = getattr(pm, "_web_viewer", None)
                if (
                    viewer is not None
                    and viewer_proc is not None
                    and getattr(viewer, "_proc", None) is viewer_proc
                ):
                    viewer.stop()
            except Exception:
                pass
        if rc != 0:
            # Best-effort: fall back to idle so the UI doesn't show a dead session.
            try:
                pm._persist_playback_status(
                    playlist_id=None,
                    status="idle",
                    source="idle",
                    clear_rule=True,
                )
            except Exception:
                try:
                    pm.db_session.rollback()
                except Exception:
                    pass
            pm._set_playback_active_marker(False)
        return rc == 0

    def _run_wincast_session(
        self,
        playlist_row,
        *,
        preserve_stall_tracking: bool,
        source: str,
        rule_id: Optional[int],
    ) -> bool:
        """Wireless-screen session: kiosk shows the WebRTC receiver page.

        The actual cast lives in the on-box browser (receive page); this
        session only keeps the screen claimed, holds the status, and opens /
        closes the kiosk page. The receive page itself renders the idle stub
        (name + PIN) until a sender connects.
        """
        from urllib.parse import quote

        from .cast_registry import CAST_REGISTRY

        pm = self._pm
        pid = int(playlist_row.id)
        label = ""
        try:
            if pm._settings_service is not None:
                st = pm._settings_service.load_settings()
                label = str((st.get("display") or {}).get("player_label") or "")
        except Exception:
            pass
        name = (str(playlist_row.airplay_name or "") or "").strip() or label or "DSign Screen"
        pin = (str(playlist_row.airplay_pin or "") or "").strip()
        if not re.fullmatch(r"\d{4}", pin):
            pin = f"{(int(time.time()) % 9000) + 1000}"
            pm.logger.warning(
                "Wincast: playlist had no valid PIN; using a session PIN",
                extra={"playlist_id": pid},
            )

        play_seq = self._cast_preamble(
            pid,
            preserve_stall_tracking=preserve_stall_tracking,
            source=source,
            rule_id=rule_id,
        )
        if play_seq is None:
            return False

        def _superseded() -> bool:
            try:
                return not pm._is_play_seq_current(int(play_seq))
            except Exception:
                return True

        try:
            pm._set_current_media_label(f"Экран · {name}")
        except Exception:
            pass
        pm.logger.info(
            "Wireless screen session started",
            extra={"playlist_id": pid, "name": name},
        )

        # Halt mpv content; the kiosk page covers the screen (idle stub first).
        try:
            pm._mpv_manager._send_command({"command": ["stop"]}, timeout=3.0, max_attempts=1)
        except Exception:
            pass

        token = CAST_REGISTRY.open(pin, name)
        viewer_proc = None
        kiosk_ok = False
        try:
            url = (
                "http://127.0.0.1/cast/receive"
                f"?pin={quote(str(pin))}&token={quote(token)}&name={quote(name)}"
            )
            viewer = getattr(pm, "_web_viewer", None)
            if viewer is not None and viewer.start(url):
                kiosk_ok = True
                viewer_proc = getattr(viewer, "_proc", None)
        except Exception:
            kiosk_ok = False
        if not kiosk_ok:
            try:
                pm._logo_manager.display_idle_logo()
            except Exception:
                pass

        rc = 0
        try:
            # The cast runs in the browser; we just hold the session.
            while not _superseded():
                if pm._stop_event.wait(1.0):
                    break
        except Exception as e:
            pm.logger.error(f"Wincast session failed: {e}")
            rc = 1
        finally:
            CAST_REGISTRY.close(pin)
            pm._active_playlist_id = None
            try:
                # Stop the kiosk only if it is still THIS session's viewer.
                viewer = getattr(pm, "_web_viewer", None)
                if (
                    viewer is not None
                    and viewer_proc is not None
                    and getattr(viewer, "_proc", None) is viewer_proc
                ):
                    viewer.stop()
            except Exception:
                pass
        if rc != 0:
            try:
                pm._persist_playback_status(
                    playlist_id=None,
                    status="idle",
                    source="idle",
                    clear_rule=True,
                )
            except Exception:
                try:
                    pm.db_session.rollback()
                except Exception:
                    pass
            pm._set_playback_active_marker(False)
        return rc == 0


    def run(
        self,
        playlist_id: int,
        *,
        start_index: int = 0,
        preserve_stall_tracking: bool = False,
        single_pass: bool = False,
        source: str = "manual",
        rule_id: Optional[int] = None,
    ) -> bool:
        from ..models import PlaybackStatus, Playlist, PlaylistProfileAssignment, PlaybackProfile

        # AirPlay playlists run a receiver session instead of media playback.
        try:
            playlist_row = self._pm.db_session.get(Playlist, int(playlist_id))
        except Exception:
            playlist_row = None
        if playlist_row is not None and str(getattr(playlist_row, "kind", "") or "") == "airplay":
            return self._run_airplay_mode(
                playlist_row,
                preserve_stall_tracking=preserve_stall_tracking,
                source=source,
                rule_id=rule_id,
            )
        if playlist_row is not None and str(getattr(playlist_row, "kind", "") or "") == "wincast":
            return self._run_wincast_mode(
                playlist_row,
                preserve_stall_tracking=preserve_stall_tracking,
                source=source,
                rule_id=rule_id,
            )

        play_seq: Optional[int] = None
        play_run_id: Optional[int] = None
        try:
            # Cancel late idle-logo retries from a previous Stop before we touch mpv.
            self._pm.mark_play_starting()
            # Join previous slideshow + soft mpv prepare OUTSIDE handoff. Holding
            # handoff across join/halt blocked concurrent Stop→Play (play_lock_timeout).
            self._pm._stop_play_thread(
                preserve_stall_tracking=preserve_stall_tracking,
                halt_mpv=False,
            )
            try:
                self._pm._prepare_mpv_for_new_play(lock_wait=1.0)
            except Exception:
                pass
            try:
                self._pm._cancel_content_cache_prefetches()
            except Exception:
                pass
            try:
                self._pm._prune_media_backoff()
            except Exception:
                pass
            # Micro handoff — begin-seq only (never join/loadfile/IPC/DB/control_lock).
            if not self._pm._acquire_play_handoff(playlist_id=int(playlist_id)):
                return False
            try:
                play_run_id = int(getattr(self._pm, "_playback_run_id", 0) or 0)
                play_seq = self._pm._begin_play_seq()
            finally:
                self._pm._release_play_handoff()
            # This Play owns the run — clear sticky stop left for orphan slideshows
            # so loadfile / network ensure are not aborted immediately.
            try:
                self._pm._stop_event.clear()
            except Exception:
                pass
            # Mark playback starting before DB/profile IPC so Wi-Fi-on-display skips.
            self._pm._set_playback_active_marker(True)
            self._pm._audio_route_applied_for_play = False
            # Claim source immediately so a concurrent schedule tick cannot plan a
            # schedule play while we are still inside a long loadfile.
            try:
                self._pm._persist_playback_status(
                    playlist_id=int(playlist_id),
                    status="playing",
                    source=source,
                    rule_id=int(rule_id) if source == "schedule" and rule_id is not None else None,
                    clear_rule=(str(source) != "schedule"),
                )
            except Exception:
                try:
                    self._pm.db_session.rollback()
                except Exception:
                    pass

            # Get playlist and validate
            playlist = self._pm.db_session.query(Playlist).get(playlist_id)
            if not playlist:
                raise ValueError(f"Playlist {playlist_id} not found")

            # Get assigned profile if exists
            profile_settings = {}
            assignment = self._pm.db_session.query(PlaylistProfileAssignment).filter_by(
                playlist_id=playlist_id
            ).first()

            if assignment and assignment.profile_id:
                profile = self._pm.db_session.query(PlaybackProfile).get(assignment.profile_id)
                if profile:
                    # `settings` is stored as JSON in DB, so it is already a dict.
                    profile_settings = profile.settings or {}

            profile_muted = bool(profile_settings.get("mute", False))

            # Apply profile settings first
            if profile_settings:
                if not self._pm._mpv_manager.update_settings(profile_settings):
                    self._pm.logger.warning("Failed to apply some profile settings")

            # panscan>0 даёт «зум под размер экрана» и на части DRM/сборок ведёт к обрезке даже при 16:9.
            # По умолчанию вписываем кадр без обрезки; при необходимости убрать полосы — задать panscan в профиле MPV.
            if "panscan" not in profile_settings:
                self._pm._mpv_manager._send_command(
                    {"command": ["set_property", "panscan", 0.0]},
                    timeout=2.0,
                )

            # Manual playback loop is the most reliable way to enforce per-item durations on mpv builds
            # where ffconcat timing is inconsistent for images and mixed media.
            items = []
            missing = []
            # Enforce stable playback order (PlaylistFiles.order in DB).
            files = sorted((playlist.files or []), key=lambda x: int(getattr(x, "order", 0) or 0))
            for pf in files:
                resolved = self._pm._resolve_playlist_item_path(getattr(pf, "file_name", None))
                if not resolved or not resolved.get("path"):
                    missing.append(str(getattr(pf, "file_name", "")))
                    continue

                is_video = bool(resolved.get("is_video"))
                is_audio = bool(resolved.get("is_audio"))
                file_name = str(getattr(pf, "file_name", "") or "")
                items.append(
                    {
                        "key": resolved.get("key") or file_name,
                        "label": self._pm._media_label_for_file_name(file_name),
                        "path": resolved["path"],
                        "duration": int(getattr(pf, "duration", 0) or 0),
                        "is_video": is_video,
                        "is_audio": is_audio,
                        "muted": bool(getattr(pf, "muted", False))
                        if (is_video or is_audio)
                        else False,
                        "http_headers": resolved.get("http_headers") or {},
                        "page_url": resolved.get("page_url"),
                        "provider": resolved.get("provider"),
                    }
                )

            if not items:
                raise ValueError(
                    f"Playlist {playlist_id} has no existing media files"
                    + (f". Missing: {', '.join(missing[:10])}" if missing else "")
                    + (" ..." if len(missing) > 10 else "")
                )

            start_index = int(start_index or 0)
            if start_index < 0 or start_index >= len(items):
                start_index = 0

            # Detach ORM before long IPC — keep plain ids/settings for persist/emit later.
            playlist_name = str(getattr(playlist, "name", "") or "")
            playlist = None  # noqa: F841 — avoid accidental lazy-loads after session release

            playback_mode = self._pm._playlist_playback_mode(items)
            if not single_pass and playback_mode in ("local_single", "local_playlist"):
                # Local engine still needs a short DB context for persist; release after planning.
                self._pm._release_db_session()
                return self._pm._play_local_video_engine(
                    playlist_id=playlist_id,
                    items=items,
                    start_index=start_index,
                    profile_muted=profile_muted,
                    profile_settings=profile_settings,
                    playlist_name=playlist_name,
                    mode=playback_mode,
                    source=source,
                    rule_id=rule_id,
                    play_seq=play_seq,
                )

            self._pm._active_playlist_id = playlist_id
            self._pm._active_playback_mode = "manual"
            try:
                self._pm._mpv_manager.set_playback_session_active(True)
            except Exception:
                pass
            self._pm._set_loop_position(start_index, len(items))
            first = items[start_index]
            self._pm._set_current_media_label(self._pm._item_media_label(first))
            try:
                self._pm._logo_manager.ensure_mpv_video_output()
            except Exception:
                pass

            first_path = str(first.get("path") or "")
            first_is_web = bool(first.get("is_web")) or first_path.startswith("web://")
            first_is_network = first_path.startswith(("http://", "https://", "ytdl://"))
            # Drop the DB checkout before loadfile / ytdl (can block tens of seconds).
            self._pm._release_db_session()
            if first_is_network:
                try:
                    self._pm._mpv_manager.set_playback_stream_opening(True)
                except Exception:
                    pass
            if first_is_web:
                self._pm._preloaded_stream_ready = False
                self._pm._preloaded_load_cmd = None
                self._pm._preloaded_load_ipc_ok = True
            elif pdf_presenter.is_pdf(first_path):
                # PDF decks play in the Chrome kiosk viewer (pdf_presenter);
                # mpv must never touch the file — its ffmpeg build has no PDF
                # demuxer, misdetects the file as VC-1 and burns CPU in a
                # decoder-retry loop (hangs the IPC watchdog, overheats).
                # The slideshow loop opens the viewer for start_index itself.
                first_load_resp = None
            else:
                try:
                    # Show first item immediately for responsiveness
                    try:
                        # Do NOT loop the file at MPV level; the app controls looping.
                        self._pm._mpv_manager._send_command(
                            {"command": ["set_property", "loop-file", "no"]},
                            timeout=2.0,
                        )
                    except Exception:
                        pass
                    _, first_mpv_opts = self._pm._apply_mpv_http_headers(first, stream_url=first_path)
                    self._pm._apply_mpv_ytdl_options(first, stream_url=first_path)
                    first_load_cmd = self._pm._mpv_loadfile_command(
                        first_path,
                        "replace",
                        per_file_opts=first_mpv_opts,
                    )
                    first_load_timeout = (
                        self._pm._ytdl_loadfile_ipc_timeout_sec()
                        if first_path.startswith("ytdl://")
                        else (45.0 if first_is_network else 10.0)
                    )
                    first_media_key = str(first.get("key") or first_path)
                    # Network/ytdl opens in two phases (ytdl_hook resolve, then lavf reapply). Unpausing
                    # here made playback start before lavf headers merged — visible "double start".
                    if first_is_network:
                        # Conditional prepare: hard-stop only when ytdl/loops/content are on air.
                        # Unconditional stop on idle Wayland blanks imv and breaks VK/Rutube open.
                        try:
                            self._pm._prepare_mpv_for_new_play(lock_wait=2.0)
                        except Exception:
                            pass
                        try:
                            self._pm._mpv_manager._send_command(
                                {"command": ["set_property", "pause", "yes"]},
                                timeout=3.0,
                            )
                        except Exception:
                            pass
                        first_load_resp = self._pm._issue_loadfile(
                            first_load_cmd,
                            media_key=first_media_key,
                            timeout=first_load_timeout,
                            max_attempts=1,
                        )
                        first_load_ipc_ok = bool(
                            first_load_resp and first_load_resp.get("error") == "success"
                        )
                        # ytdl:// (and busy http) often omit IPC success until the hook finishes —
                        # same as the slideshow loop. Do not abort Play; ensure() re-issues.
                        if not first_load_ipc_ok:
                            self._pm.logger.info(
                                "Network loadfile IPC quiet at playlist start; deferring to stream ensure",
                                extra={
                                    "media_key": first_media_key,
                                    "path_preview": first_path[:120],
                                    "mpv_response": first_load_resp,
                                },
                            )
                            if first_path.startswith("ytdl://"):
                                self._pm._issue_ytdl_loadfile(
                                    first_load_cmd, media_key=first_media_key
                                )
                        self._pm._preloaded_load_cmd = first_load_cmd
                        self._pm._preloaded_load_ipc_ok = first_load_ipc_ok
                    else:
                        first_load_resp = None
                        loaded_local = False
                        for try_offset in range(len(items)):
                            try_index = (start_index + try_offset) % len(items)
                            candidate = items[try_index]
                            cand_path = str(candidate.get("path") or "")
                            if self._pm._is_network_stream_path(cand_path) or pdf_presenter.is_pdf(cand_path):
                                continue
                            _, cand_mpv_opts = self._pm._apply_mpv_http_headers(
                                candidate, stream_url=cand_path
                            )
                            cand_key = str(candidate.get("key") or cand_path)
                            cand_is_audio = bool(candidate.get("is_audio"))
                            if cand_is_audio:
                                self._pm._prepare_mpv_audio_before_loadfile()
                                try:
                                    audio_opts = self._pm._logo_manager.prepare_audio_playback()
                                except Exception:
                                    audio_opts = {"vid": "no", "keep-open": "no"}
                                merged_opts = dict(cand_mpv_opts or {})
                                merged_opts.update(audio_opts)
                                loaded_candidate = self._pm._safe_loadfile(
                                    cand_path,
                                    media_key=cand_key,
                                    is_video=False,
                                    is_audio=True,
                                    per_file_opts=merged_opts,
                                    timeout=10.0,
                                    wait_vo=False,
                                )
                            else:
                                self._pm._prepare_mpv_audio_before_loadfile()
                                loaded_candidate = self._pm._safe_loadfile(
                                    cand_path,
                                    media_key=cand_key,
                                    is_video=bool(candidate.get("is_video")),
                                    per_file_opts=cand_mpv_opts,
                                    timeout=10.0,
                                )
                            if loaded_candidate:
                                if try_index != start_index:
                                    start_index = try_index
                                    first = candidate
                                    first_path = cand_path
                                    first_media_key = cand_key
                                    self._pm._set_current_media_label(self._pm._item_media_label(first))
                                    self._pm._set_loop_position(start_index, len(items))
                                loaded_local = True
                                first_load_resp = {"error": "success"}
                                break
                        if not loaded_local:
                            raise RuntimeError("No playable local media at playlist start")
                        first_muted = self._pm._effective_playback_muted(
                            item_muted=bool(first.get("muted", False)),
                            profile_muted=profile_muted,
                        )
                        self._pm._apply_post_loadfile_playback_props(
                            muted=first_muted,
                            item_muted=bool(first.get("muted", False)),
                            profile_muted=profile_muted,
                        )
                except Exception:
                    if first_is_network:
                        try:
                            self._pm._mpv_manager.set_playback_stream_opening(False)
                        except Exception:
                            pass
                    raise

            self._pm._preloaded_stream_ready = False
            if not first_is_network:
                self._pm._preloaded_load_cmd = None
                self._pm._preloaded_load_ipc_ok = True
            if first_is_network and bool(first.get("is_video")):
                self._pm.logger.info(
                    "Playback play: network loadfile issued (unpause deferred until stream ready)",
                    extra={
                        "playlist_id": playlist_id,
                        "media_key": str(first.get("key") or first_path),
                        "load_ok": bool(
                            getattr(self._pm, "_preloaded_load_ipc_ok", True)
                        ),
                        "path_preview": first_path[:120],
                        "deferred_unpause": True,
                    },
                )

            def _abort_markers() -> None:
                try:
                    self._pm._mpv_manager.set_playback_stream_opening(False)
                except Exception:
                    pass
                self._pm._set_playback_active_marker(False)
                try:
                    self._pm._mpv_manager.set_playback_session_active(False)
                except Exception:
                    pass
                # First network loadfile may already be in mpv before commit — soft-prepare
                # so a superseded Play cannot leave VK/Rutube owning the screen.
                if first_is_network:
                    try:
                        self._pm._prepare_mpv_for_new_play(lock_wait=1.0)
                    except Exception:
                        pass

            def _start_thread() -> None:
                run_id = int(play_run_id or getattr(self._pm, "_playback_run_id", 0) or 0)
                self._pm._play_thread = Thread(
                    target=self._pm._run_manual_slideshow_loop,
                    args=(playlist_id, items, start_index),
                    kwargs={
                        "first_item_preloaded": not first_is_web
                        and not pdf_presenter.is_pdf(first_path),
                        "profile_muted": profile_muted,
                        "single_pass": single_pass,
                        "playback_run_id": run_id,
                    },
                    daemon=True,
                )
                self._pm._play_thread.start()

            def _persist() -> None:
                self._pm._persist_playback_status(
                    playlist_id=playlist_id,
                    status="playing",
                    source=source,
                    rule_id=int(rule_id) if source == "schedule" and rule_id is not None else None,
                    clear_rule=(str(source) != "schedule"),
                )

            if play_run_id is not None and not self._pm._is_playback_run_current(
                int(play_run_id)
            ):
                self._pm.logger.info(
                    "Playback play aborted: superseded during loadfile",
                    extra={
                        "playlist_id": playlist_id,
                        "play_seq": play_seq,
                        "play_run_id": int(play_run_id),
                    },
                )
                _abort_markers()
                return False

            if not self._pm._commit_play(
                play_seq,
                start_thread=_start_thread,
                persist=_persist,
                on_abort=_abort_markers,
            ):
                self._pm.logger.info(
                    "Playback play aborted: superseded by stop/newer play",
                    extra={"playlist_id": playlist_id, "play_seq": play_seq},
                )
                return False

            # Notify clients
            try:
                if self._pm.socketio:
                    self._pm.socketio.emit(
                        'playback_update',
                        {
                            'status': 'playing',
                            'playlist_id': playlist_id,
                            'source': source,
                            'rule_id': rule_id if source == "schedule" else None,
                            'current_media': self._pm._get_current_media_label(),
                            'playlist': {'id': playlist_id, 'name': playlist_name},
                            'settings': profile_settings,
                        },
                    )
            except Exception:
                # Best-effort: playback must continue even if sockets are unavailable.
                pass

            return True

        except Exception as e:
            # A concurrent Stop/newer play bumped seq — never wipe the winner to idle.
            if play_seq is not None and not self._pm._is_play_seq_current(int(play_seq)):
                self._pm.logger.info(
                    "Playback error ignored: superseded by stop/newer play",
                    extra={
                        "playlist_id": playlist_id,
                        "play_seq": play_seq,
                        "error": str(e),
                        "type": type(e).__name__,
                    },
                )
                return False

            self._pm.logger.error(
                "Playback error",
                extra={
                    'error': str(e),
                    'type': type(e).__name__,
                    'stack_trace': traceback.format_exc()
                }
            )
            try:
                self._pm.db_session.rollback()
            except Exception:
                pass

            # Best-effort: persist non-playing state so UI doesn't show green when we fell back to idle
            try:
                self._pm._persist_playback_status(
                    playlist_id=None,
                    status="idle",
                    source="idle",
                    clear_rule=True,
                )
            except Exception:
                try:
                    self._pm.db_session.rollback()
                except Exception:
                    pass

            self._pm._set_playback_active_marker(False)
            try:
                self._pm._mpv_manager.set_playback_session_active(False)
            except Exception:
                pass

            # Fall back to idle logo
            try:
                self._pm._logo_manager.ensure_mpv_video_output()
            except Exception:
                pass
            self._pm._logo_manager.display_idle_logo()
            raise RuntimeError(f"Failed to start playback: {str(e)}")