"""Socket.IO namespace for wireless-screen (WebRTC) signaling.

PIN-scoped instead of login-scoped: the kiosk receiver on the box connects
with a per-session token, senders connect with the 4-digit PIN from the TV
screen. Events relay offer/answer/ICE only between rooms of the same pin
while a wincast session is registered in CAST_REGISTRY.
"""

from __future__ import annotations

from typing import Dict

from flask import request
from flask_socketio import Namespace, emit, join_room, leave_room

from ...cast_registry import CAST_REGISTRY


class CastNamespace(Namespace):
    def __init__(self, namespace: str = "/cast") -> None:
        super().__init__(namespace)
        self._rx_by_sid: Dict[str, str] = {}
        self._tx_by_sid: Dict[str, str] = {}

    # ------------------------------------------------------------------ utils
    def _room(self, role: str, pin: str) -> str:
        return f"{role}:{pin}"

    # -------------------------------------------------------------- lifecycle
    def on_connect(self):
        emit("cast_ready", {"ok": True})

    def on_disconnect(self):
        sid = request.sid
        pin = self._rx_by_sid.pop(sid, None)
        if pin:
            leave_room(self._room("rx", pin))
            emit("cast_receiver_left", {"pin": pin}, room=self._room("tx", pin))
        pin = self._tx_by_sid.pop(sid, None)
        if pin:
            leave_room(self._room("tx", pin))
            emit("cast_sender_left", {"pin": pin}, room=self._room("rx", pin))

    def on_cast_join(self, data):
        role = str((data or {}).get("role") or "").strip()
        pin = str((data or {}).get("pin") or "").strip()
        token = str((data or {}).get("token") or "").strip()
        if role not in ("rx", "tx") or not pin.isdigit() or len(pin) != 4:
            emit("cast_error", {"error": "invalid_join"})
            return
        if role == "rx":
            if not CAST_REGISTRY.valid_receiver(pin, token):
                emit("cast_error", {"error": "no_session"})
                return
            self._rx_by_sid[request.sid] = pin
            join_room(self._room("rx", pin))
            session = CAST_REGISTRY.get(pin) or {}
            emit("cast_joined", {"role": "rx", "pin": pin, "name": session.get("name", "")})
            return
        # sender
        if not CAST_REGISTRY.active_pin(pin):
            emit("cast_error", {"error": "no_session"})
            return
        self._tx_by_sid[request.sid] = pin
        join_room(self._room("tx", pin))
        emit("cast_joined", {"role": "tx", "pin": pin})

    # ------------------------------------------------------------------ relay
    def on_cast_offer(self, data):
        pin = self._tx_by_sid.get(request.sid)
        try:
            from flask import current_app
            current_app.logger.warning(f"cast relay: offer from {request.sid} pin={pin}")
        except Exception:
            pass
        if not pin:
            return
        emit(
            "cast_offer",
            {"sdp": (data or {}).get("sdp"), "pin": pin},
            room=self._room("rx", pin),
        )

    def on_cast_answer(self, data):
        pin = self._rx_by_sid.get(request.sid)
        try:
            from flask import current_app
            current_app.logger.warning(f"cast relay: answer from {request.sid} pin={pin}")
        except Exception:
            pass
        if not pin:
            return
        emit(
            "cast_answer",
            {"sdp": (data or {}).get("sdp"), "pin": pin},
            room=self._room("tx", pin),
        )

    def on_cast_ice(self, data):
        # ICE flows both ways; decide the target room by sender role.
        try:
            from flask import current_app
            cand = (data or {}).get("candidate")
            preview = str(cand)[:120] if cand else repr(cand)
            current_app.logger.warning(
                f"cast relay: ice from {request.sid} role={'rx' if request.sid in self._rx_by_sid else 'tx'} cand={preview}"
            )
        except Exception:
            pass
        if self._rx_by_sid.get(request.sid):
            pin = self._rx_by_sid[request.sid]
            emit(
                "cast_ice",
                {"candidate": (data or {}).get("candidate"), "pin": pin},
                room=self._room("tx", pin),
            )
        elif self._tx_by_sid.get(request.sid):
            pin = self._tx_by_sid[request.sid]
            emit(
                "cast_ice",
                {"candidate": (data or {}).get("candidate"), "pin": pin},
                room=self._room("rx", pin),
            )
