"""Localhost-only HTTP backend for the on-display network setup modal (dsign-netsetupd)."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

from . import network_manager

logger = logging.getLogger(__name__)

CLOSE_MARKER = Path(os.getenv("DSIGN_NETSETUP_CLOSE_MARKER", "/run/dsign/netsetup-close"))
DISMISS_MARKER = Path(os.getenv("DSIGN_NETSETUP_DISMISS_MARKER", "/run/dsign/netsetup-dismissed"))
MIGRATE_BIN = os.getenv("DSIGN_NETPLAN_TO_NM_BIN", "/usr/local/bin/dsign-netplan-to-nm")
MAX_BODY_BYTES = 16 * 1024


def _ui_index_path() -> Path:
    override = os.getenv("DSIGN_NETSETUP_UI", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent / "netsetup_ui" / "index.html"


class NetsetupHandler(BaseHTTPRequestHandler):
    server_version = "DSignNetsetup/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("netsetup http: " + fmt, *args)

    def _send_json(self, payload: Dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, path: Path) -> None:
        try:
            body = path.read_bytes()
        except OSError:
            self._send_json({"success": False, "error": "UI asset missing"}, status=500)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        try:
            if path in ("/", "/index.html"):
                self._send_html(_ui_index_path())
            elif path == "/api/health":
                self._send_json({"success": True})
            elif path == "/api/status":
                self._send_json({"success": True, "status": network_manager.get_status()})
            elif path == "/api/wifi/scan":
                networks = network_manager.scan_wifi()
                self._send_json({"success": True, "networks": networks})
            else:
                self._send_json({"success": False, "error": "Not found"}, status=404)
        except Exception as exc:
            self._send_json({"success": False, "error": str(exc)}, status=500)

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        data = self._read_json()
        try:
            if path == "/api/wifi/connect":
                ipv4 = data.get("ipv4") if isinstance(data.get("ipv4"), dict) else None
                if ipv4 and ipv4.get("method") == "manual":
                    network_manager.validate_ipv4_settings(
                        "manual",
                        ipv4.get("address"),
                        ipv4.get("prefix"),
                        ipv4.get("gateway"),
                        ipv4.get("dns"),
                    )
                ok, message = network_manager.connect_wifi(
                    ssid=str(data.get("ssid") or ""),
                    password=data.get("password"),
                    hidden=bool(data.get("hidden", False)),
                    ipv4=ipv4,
                )
                if not ok:
                    self._send_json({"success": False, "error": message}, status=400)
                    return
                self._send_json(
                    {"success": True, "message": message, "network": network_manager.get_status()}
                )
            elif path == "/api/lan/configure":
                ok, message = network_manager.configure_interface_ipv4(
                    kind="ethernet",
                    method=str(data.get("method") or "auto"),
                    address=data.get("address"),
                    prefix=data.get("prefix"),
                    gateway=data.get("gateway"),
                    dns=data.get("dns"),
                )
                if not ok:
                    self._send_json({"success": False, "error": message}, status=400)
                    return
                self._send_json(
                    {"success": True, "message": message, "network": network_manager.get_status()}
                )
            elif path == "/api/migrate":
                if not os.path.isfile(MIGRATE_BIN):
                    self._send_json({"success": False, "error": "Migration helper not installed"}, status=500)
                    return
                proc = subprocess.run(
                    [MIGRATE_BIN, "--apply"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                if proc.returncode != 0:
                    self._send_json(
                        {"success": False, "error": (proc.stderr or proc.stdout or "Migration failed").strip()},
                        status=500,
                    )
                    return
                self._send_json({"success": True, "status": network_manager.get_status()})
            elif path == "/api/done":
                for marker in (CLOSE_MARKER, DISMISS_MARKER):
                    try:
                        marker.parent.mkdir(parents=True, exist_ok=True)
                        marker.touch()
                    except OSError:
                        pass
                self._send_json({"success": True})
            else:
                self._send_json({"success": False, "error": "Not found"}, status=404)
        except ValueError as exc:
            self._send_json({"success": False, "error": str(exc)}, status=400)
        except subprocess.TimeoutExpired:
            self._send_json({"success": False, "error": "Операция превысила время ожидания"}, status=504)
        except Exception as exc:
            logger.exception("netsetup POST %s failed", path)
            self._send_json({"success": False, "error": str(exc)}, status=500)


def create_server(host: str = "127.0.0.1", port: int = 5099) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), NetsetupHandler)
