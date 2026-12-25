"""Live web-page playback via Chrome/Epiphany (Wayland kiosk) with RAM-only profile."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional, List


class WebViewer:
    PID_FILE = Path("/run/dsign/web-viewer.pid")
    LAUNCH_BIN = "/usr/local/bin/dsign-web-launch"

    def __init__(self, logger=None, mpv_manager=None) -> None:
        self.logger = logger
        self._mpv_manager = mpv_manager
        self._proc: Optional[subprocess.Popen] = None
        self._current_url: Optional[str] = None

    @staticmethod
    def is_web_item(item: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(item, dict):
            return False
        if item.get("is_web") or str(item.get("provider") or "").lower() == "webpage":
            return True
        return str(item.get("path") or "").startswith("web://")

    @staticmethod
    def extract_url(item: Dict[str, Any]) -> str:
        raw = str(item.get("page_url") or item.get("path") or "").strip()
        if raw.startswith("web://"):
            raw = raw[len("web://"):]
        return raw

    def _log(self, level: str, msg: str, extra: Optional[Dict[str, Any]] = None) -> None:
        if self.logger and hasattr(self.logger, level):
            getattr(self.logger, level)(msg, extra=extra or {})

    def is_active(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        try:
            if self.PID_FILE.is_file():
                pid = int(self.PID_FILE.read_text(encoding="utf-8").strip() or "0")
                if pid > 1:
                    os.kill(pid, 0)
                    return True
        except (OSError, ValueError):
            pass
        return False

    def _set_mpv_paused(self, paused: bool) -> None:
        if self._mpv_manager is None:
            return
        try:
            self._mpv_manager._send_command(
                {"command": ["set_property", "pause", bool(paused)]},
                timeout=2.0,
                max_attempts=1,
            )
        except Exception:
            pass

    def start(self, url: str, *, swap: bool = False) -> bool:
        # http(s) for web pages; file:// only for locally generated viewers
        # (e.g. the PDF presenter) — remote file URLs must never be allowed.
        if url.startswith(("http://", "https://")):
            pass
        elif url.startswith("file:///run/dsign/"):
            pass
        else:
            self._log("warning", "WebViewer rejected URL", {"url": url[:120]})
            return False

        if self._current_url == url and self.is_active():
            self._set_mpv_paused(True)
            return True

        # swap=True: keep the previous viewer alive while the new one opens
        # on top, then kill it after a grace period — otherwise the gap
        # between two kiosk windows flashes the idle logo on the panel.
        old_pids: List[int] = []
        if swap:
            old_pids = self._collect_pids()
        else:
            self.stop()
        self._set_mpv_paused(True)

        env = dict(os.environ)
        try:
            from .playback_constants import PlaybackConstants

            env.update(PlaybackConstants.wayland_env())
        except Exception:
            pass

        try:
            self._proc = subprocess.Popen(
                [self.LAUNCH_BIN, url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=env,
            )
            self._current_url = url
            try:
                self.PID_FILE.parent.mkdir(parents=True, exist_ok=True)
                self.PID_FILE.write_text(str(self._proc.pid), encoding="utf-8")
            except OSError:
                pass
            self._log("info", "WebViewer started", {"url": url[:200], "pid": self._proc.pid})
            if old_pids:
                import threading
                threading.Timer(3.0, lambda: self._kill_pids(old_pids)).start()
            return True
        except Exception as exc:
            self._log("error", "WebViewer start failed", {"url": url[:200], "error": str(exc)})
            self._proc = None
            self._current_url = None
            self._set_mpv_paused(False)
            return False

    def _collect_pids(self) -> List[int]:
        pids: List[int] = []
        if self._proc is not None and self._proc.poll() is None:
            pids.append(int(self._proc.pid))
        try:
            if self.PID_FILE.is_file():
                raw = int(self.PID_FILE.read_text(encoding="utf-8").strip() or "0")
                if raw > 1 and raw not in pids:
                    pids.append(raw)
        except (OSError, ValueError):
            pass
        return pids

    PROFILE_MARKER = "user-data-dir=/run/dsign/web-profile"

    def _sweep_stray_viewers(self) -> None:
        """Kill kiosk browsers this instance does not track.

        Chrome can escape into a user systemd scope (see dsign-web-launch),
        surviving service restarts; after a restart this object no longer
        knows those PIDs and stop() would leave them on screen forever.
        """
        tracked: set = set()
        if self._proc is not None and self._proc.poll() is None:
            tracked.add(int(self._proc.pid))
        try:
            if self.PID_FILE.is_file():
                tracked.add(int(self.PID_FILE.read_text(encoding="utf-8").strip() or "0"))
        except (OSError, ValueError):
            pass

        marker = self.PROFILE_MARKER.encode()
        victims: List[int] = []
        try:
            entries = list(os.listdir("/proc"))
        except OSError:
            return
        for name in entries:
            if not name.isdigit():
                continue
            pid = int(name)
            if pid <= 1 or pid in tracked:
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    cmdline = fh.read()
            except OSError:
                continue
            if b"chrome" not in cmdline or marker not in cmdline:
                continue
            victims.append(pid)

        for pid in victims:
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
        if victims:
            time.sleep(0.6)
            for pid in victims:
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except OSError:
                    pass
            self._log("warning", "Killed stray web viewer processes", {"pids": victims})

    def _kill_pids(self, pids: List[int]) -> None:
        for pid in pids:
            try:
                os.killpg(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
        time.sleep(0.5)
        for pid in pids:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass

    def stop(self) -> None:
        self._current_url = None
        pids = set()
        if self._proc is not None and self._proc.poll() is None:
            pids.add(int(self._proc.pid))
        try:
            if self.PID_FILE.is_file():
                raw = int(self.PID_FILE.read_text(encoding="utf-8").strip() or "0")
                if raw > 1:
                    pids.add(raw)
        except (OSError, ValueError):
            pass

        for pid in pids:
            try:
                os.killpg(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass

        if self._proc is not None:
            try:
                self._proc.wait(timeout=3.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

        for pid in pids:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass

        # Orphaned kiosks (user-scope escape, lost pidfile) must not linger.
        self._sweep_stray_viewers()

        try:
            self.PID_FILE.unlink(missing_ok=True)
        except OSError:
            pass
