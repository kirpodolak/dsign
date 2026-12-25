"""Active wireless-screen (wincast) sessions.

A session is registered by the playback runner while a wincast playlist is
playing. The receiver page (kiosk on the box) joins the /cast namespace with
a per-session token; senders join with the PIN only. Relay happens only
between matching pins while a session is live.
"""

from __future__ import annotations

import secrets
import threading
from typing import Dict, Optional


class CastRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: Dict[str, Dict[str, str]] = {}

    def open(self, pin: str, name: str) -> str:
        """Register a session for pin; returns the receiver token."""
        token = secrets.token_urlsafe(12)
        with self._lock:
            self._sessions[str(pin)] = {"token": token, "name": str(name)[:120]}
        return token

    def close(self, pin: str) -> None:
        with self._lock:
            self._sessions.pop(str(pin), None)

    def get(self, pin: str) -> Optional[Dict[str, str]]:
        with self._lock:
            s = self._sessions.get(str(pin))
            return dict(s) if s else None

    def valid_receiver(self, pin: str, token: str) -> bool:
        s = self.get(pin)
        return bool(s and s.get("token") and s["token"] == str(token))

    def active_pin(self, pin: str) -> bool:
        return self.get(pin) is not None


# Module-level singleton: the socket namespace and the playback runner share it.
CAST_REGISTRY = CastRegistry()

# Latest debug beacon per role:pin (set by the cast pages, read via /cast/debug).
CAST_DEBUG: Dict[str, dict] = {}

