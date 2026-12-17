"""HTTP tests for the on-display network setup backend (dsign.services.netsetup_server)."""

from __future__ import annotations

import json
import threading
from http.client import HTTPConnection

import pytest

from dsign.services import netsetup_server as srv


@pytest.fixture
def netsetup_http(monkeypatch, tmp_path):
    close_marker = tmp_path / "close"
    dismiss_marker = tmp_path / "dismissed"
    monkeypatch.setattr(srv, "CLOSE_MARKER", close_marker)
    monkeypatch.setattr(srv, "DISMISS_MARKER", dismiss_marker)

    httpd = srv.create_server(host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    try:
        yield port, close_marker, dismiss_marker
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


def _request(port: int, method: str, path: str, body: dict | None = None):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if payload else {}
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, raw


def test_index_serves_offline_webapp_modal(netsetup_http):
    port, _, _ = netsetup_http
    status, raw = _request(port, "GET", "/")
    text = raw.decode("utf-8")
    assert status == 200
    assert "Скрытая сеть" in text
    assert "LAN (Ethernet)" in text
    assert "Продолжить без сети" in text
    assert "wifi-hidden" in text
    assert "http://" not in text.replace("http://127.0.0.1", "")


def test_status_and_hidden_wifi_connect(netsetup_http, monkeypatch):
    port, _, _ = netsetup_http
    monkeypatch.setattr(
        srv.network_manager,
        "get_status",
        lambda: {"has_ip": False, "online": False, "primary_ip": None},
    )
    captured = {}

    def fake_connect(**kwargs):
        captured.update(kwargs)
        return True, "Connected"

    monkeypatch.setattr(srv.network_manager, "connect_wifi", fake_connect)

    status, raw = _request(port, "GET", "/api/status")
    assert status == 200
    assert json.loads(raw)["status"]["has_ip"] is False

    status, raw = _request(
        port,
        "POST",
        "/api/wifi/connect",
        {"ssid": "Hidden", "password": "secret123", "hidden": True, "ipv4": {"method": "auto"}},
    )
    assert status == 200
    assert json.loads(raw)["success"] is True
    assert captured["hidden"] is True
    assert captured["ssid"] == "Hidden"


def test_invalid_static_ip_returns_400(netsetup_http, monkeypatch):
    port, _, _ = netsetup_http
    monkeypatch.setattr(
        srv.network_manager,
        "connect_wifi",
        lambda **_: pytest.fail("connect_wifi must not run on invalid IP"),
    )
    status, raw = _request(
        port,
        "POST",
        "/api/wifi/connect",
        {
            "ssid": "Net",
            "ipv4": {"method": "manual", "address": "999.999.1.1", "prefix": "24"},
        },
    )
    assert status == 400
    assert "Invalid IPv4" in json.loads(raw)["error"]


def test_lan_configure_and_done_markers(netsetup_http, monkeypatch):
    port, close_marker, dismiss_marker = netsetup_http
    captured = {}

    def fake_lan(kind, **kwargs):
        captured["kind"] = kind
        captured.update(kwargs)
        return True, "OK"

    monkeypatch.setattr(srv.network_manager, "configure_interface_ipv4", fake_lan)
    monkeypatch.setattr(
        srv.network_manager,
        "get_status",
        lambda: {"has_ip": True, "online": True, "primary_ip": "10.0.2.60"},
    )

    status, _ = _request(
        port,
        "POST",
        "/api/lan/configure",
        {"method": "manual", "address": "10.0.2.60", "prefix": "24", "gateway": "10.0.2.1", "dns": "1.1.1.1"},
    )
    assert status == 200
    assert captured["kind"] == "ethernet"
    assert captured["address"] == "10.0.2.60"

    status, _ = _request(port, "POST", "/api/done", {})
    assert status == 200
    assert close_marker.is_file()
    assert dismiss_marker.is_file()


def test_launcher_and_ui_contract_for_4k_and_translate():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    ui = (root / "dsign" / "netsetup_ui" / "index.html").read_text(encoding="utf-8")
    launcher = (root / "scripts" / "dsign-netsetup-launch").read_text(encoding="utf-8")
    toggle = (root / "scripts" / "dsign-netsetup-toggle").read_text(encoding="utf-8")

    assert "renderStatus(data.status || data)" in ui
    assert "@media (min-width: 1800px)" in ui
    assert 'd.setdefault("translate", {})["enabled"] = False' in launcher
    assert "--class=dsign-netsetup" in launcher
    assert "--app=" not in launcher
    assert 'wlrctl toplevel focus "app_id:dsign-netsetup"' in launcher
    assert "stop dsign-cursor.service" in launcher
    assert "start dsign-cursor.service" in launcher
    assert "pkill -x chrome" not in launcher
    assert "setsid" in toggle

    import xml.etree.ElementTree as ET

    rc_root = ET.fromstring((root / "deploy" / "labwc" / "rc.xml").read_text(encoding="utf-8"))
    for rule in rc_root.findall("./windowRules/windowRule"):
        if rule.get("identifier") == "dsign-netsetup":
            assert rule.get("skipTaskbar") != "yes"
            assert rule.get("fullscreen") == "yes"
    rc_xml = (root / "deploy" / "labwc" / "rc.xml").read_text(encoding="utf-8")
    assert "C-A-Cyrillic_te" in rc_xml

    assert "if (!formDirty)" in ui
    assert "$('wifi-password').focus()" in ui

    settings_js = (root / "dsign" / "static" / "js" / "settings.js").read_text(encoding="utf-8")
    assert "/api/system/network/wifi/setup-on-display" in settings_js

    compositor_launch = (root / "scripts" / "dsign-compositor-launch").read_text(encoding="utf-8")
    assert "WLR_BACKENDS:-drm,libinput" in compositor_launch
    wayland_example = (root / "deploy" / "config" / "wayland.env.example").read_text(encoding="utf-8")
    assert "WLR_BACKENDS=drm,libinput" in wayland_example
    sync_drm = (root / "scripts" / "dsign-sync-wayland-drm").read_text(encoding="utf-8")
    assert "maybe_fix_backends" in sync_drm
