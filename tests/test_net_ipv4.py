"""Unit tests for dsign-net-ipv4 helper and /api/system/network/ipv4 endpoints."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from flask_wtf.csrf import generate_csrf

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "dsign-net-ipv4"


@pytest.fixture(scope="module")
def net_ipv4():
    loader = importlib.machinery.SourceFileLoader("dsign_net_ipv4", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _fake_nm() -> MagicMock:
    nm = MagicMock()
    nm.get_status.return_value = {
        "primary_interface": "wlp0s20f3",
        "devices": [{
            "device": "wlp0s20f3",
            "type": "wifi",
            "state": "connected",
            "connection": "Stream",
            "ssid": "Stream",
            "ip": "172.16.1.21",
            "prefix": 21,
            "ipv4": {"method": "auto", "addresses": [], "gateway": "", "dns": []},
        }],
    }
    nm.validate_ipv4_settings.side_effect = (
        lambda method, address=None, prefix=None, gateway=None, dns=None: (
            {"method": "auto"}
            if method == "auto"
            else {
                "method": "manual",
                "address": address,
                "prefix": int(prefix),
                "gateway": gateway or "",
                "dns": [x.strip() for x in str(dns or "").split(",") if x.strip()],
            }
        )
    )
    return nm


def _setup_helper(net_ipv4, monkeypatch, tmp_path, nm, ping_rc=1):
    monkeypatch.setenv("DSIGN_IPV4_ROLLBACK_STATE", str(tmp_path / "state.json"))
    monkeypatch.setattr(net_ipv4.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(net_ipv4, "_load_nm", lambda: nm)
    monkeypatch.setattr(net_ipv4.time, "sleep", lambda _s: None)
    monkeypatch.setattr(net_ipv4, "_timer_active", lambda: True)

    def fake_run(cmd, *args, **kwargs):
        if cmd and cmd[0] == "ping":
            return SimpleNamespace(returncode=ping_rc, stdout="", stderr="")
        if cmd and cmd[0] == "systemctl" and "is-active" in cmd:
            return SimpleNamespace(returncode=0, stdout="inactive\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(net_ipv4.subprocess, "run", fake_run)


def test_apply_rejects_occupied_ip_without_changes(net_ipv4, monkeypatch, tmp_path, capsys):
    nm = _fake_nm()
    _setup_helper(net_ipv4, monkeypatch, tmp_path, nm, ping_rc=0)

    rc = net_ipv4.main([
        "apply", "--method", "manual", "--address", "172.16.0.121",
        "--prefix", "21", "--gateway", "172.16.0.1", "--dns", "172.16.0.12",
    ])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["success"] is False
    assert "уже занят" in out["error"]
    nm.configure_interface_ipv4.assert_not_called()
    assert not (tmp_path / "state.json").exists()
    assert net_ipv4._pending_payload() is None


def test_apply_saves_rollback_state_and_confirm_clears_it(net_ipv4, monkeypatch, tmp_path, capsys):
    nm = _fake_nm()
    _setup_helper(net_ipv4, monkeypatch, tmp_path, nm, ping_rc=1)
    nm.configure_interface_ipv4.return_value = (True, "OK")
    nm.get_ipv4_addresses.return_value = [{"interface": "wlp0s20f3", "ip": "172.16.0.120"}]

    rc = net_ipv4.main([
        "apply", "--method", "manual", "--address", "172.16.0.120",
        "--prefix", "21", "--gateway", "172.16.0.1", "--dns", "172.16.0.12,172.16.0.100",
    ])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["success"] is True
    assert out["new_ip"] == "172.16.0.120"
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["previous"]["method"] == "auto"
    assert state["previous_ip"] == "172.16.1.21"

    nm.get_status.return_value["devices"][0]["ip"] = "172.16.0.120"
    nm.get_status.return_value["devices"][0]["ipv4"] = {
        "method": "manual",
        "addresses": ["172.16.0.120/21"],
        "gateway": "172.16.0.1",
        "dns": ["172.16.0.12", "172.16.0.100"],
    }
    assert net_ipv4.main(["status"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["pending_rollback"]["previous_ip"] == "172.16.1.21"
    assert st["pending_rollback"]["new_ip"] == "172.16.0.120"

    assert net_ipv4.main(["confirm"]) == 0
    capsys.readouterr()
    assert not (tmp_path / "state.json").exists()


def test_apply_failure_triggers_immediate_rollback(net_ipv4, monkeypatch, tmp_path, capsys):
    nm = _fake_nm()
    _setup_helper(net_ipv4, monkeypatch, tmp_path, nm, ping_rc=1)
    nm.configure_interface_ipv4.side_effect = [(False, "DHCP timeout"), (True, "OK")]
    nm.get_ipv4_addresses.return_value = []

    rc = net_ipv4.main(["apply", "--method", "auto"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert out["rolled_back"] is True
    assert not (tmp_path / "state.json").exists()
    calls = nm.configure_interface_ipv4.call_args_list
    assert len(calls) == 2
    assert calls[1].args[1] == "auto"


def _login_admin(client, user) -> dict:
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True
        with client.application.test_request_context():
            from flask import session

            session.update(dict(sess))
            token = generate_csrf()
            sess.update(dict(session))
    return {"X-CSRFToken": token}


def test_api_ipv4_endpoints(api_client, monkeypatch):
    client, _app, user, _playlist = api_client
    headers = _login_admin(client, user)

    def fake_run(cmd, *args, **kwargs):
        assert cmd[:2] == ["sudo", "-n"]
        assert cmd[2] == "/usr/local/bin/dsign-net-ipv4"
        sub = cmd[3]
        payload = {
            "status": {"success": True, "device": "wlp0s20f3", "ipv4": {"method": "auto"}, "pending_rollback": {}},
            "apply": {"success": True, "new_ip": "172.16.0.120", "previous_ip": "172.16.1.21", "timeout_sec": 45},
            "confirm": {"success": True},
            "rollback": {"success": True, "message": "OK"},
        }[sub]
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr("dsign.routes.api.api_routes.subprocess.run", fake_run)

    assert client.get("/api/system/network/ipv4").get_json()["success"] is True

    resp = client.post(
        "/api/system/network/ipv4",
        json={"method": "manual", "address": "172.16.0.120", "prefix": "21", "gateway": "172.16.0.1", "dns": "172.16.0.12"},
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.get_json()["new_ip"] == "172.16.0.120"

    assert client.post("/api/system/network/ipv4/confirm", json={}, headers=headers).get_json()["success"] is True
    assert client.post("/api/system/network/ipv4/rollback", json={}, headers=headers).get_json()["success"] is True

    bad = client.post("/api/system/network/ipv4", json={"method": "bogus"}, headers=headers)
    assert bad.status_code == 400
