"""Display apply no-op guard: re-applying the same preset/connector must not
reload the compositor (each reload causes a visible HDMI re-handshake)."""

import json
from unittest.mock import MagicMock

from flask_wtf.csrf import generate_csrf


def _login_session(client, user) -> None:
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True


def _csrf_headers(client) -> dict:
    with client.session_transaction() as sess:
        with client.application.test_request_context():
            from flask import session

            session.update(dict(sess))
            token = generate_csrf()
            sess.update(dict(session))
    return {"X-CSRFToken": token}


def test_display_apply_noop_when_unchanged(api_client, monkeypatch, tmp_path):
    client, _app, user, _playlist = api_client
    _login_session(client, user)
    headers = _csrf_headers(client)

    state = tmp_path / "display-mode.json"
    state.write_text(json.dumps({"preset": "1080p60", "connector": "HDMI-A-1"}))
    monkeypatch.setenv("DSIGN_DISPLAY_STATE", str(state))

    called: list = []

    def _run(cmd, **kwargs):
        called.append(cmd)
        return MagicMock(returncode=0, stdout="")

    monkeypatch.setattr("dsign.routes.api.api_routes.subprocess.run", _run)

    rv = client.post(
        "/api/settings/display/apply",
        json={"preset": "1080p60", "connector": "HDMI-A-1"},
        headers=headers,
    )

    assert rv.status_code == 200
    body = rv.get_json()
    assert body.get("success") is True
    assert body.get("unchanged") is True
    assert called == []


def test_display_apply_runs_helper_when_changed(api_client, monkeypatch, tmp_path):
    client, _app, user, _playlist = api_client
    _login_session(client, user)
    headers = _csrf_headers(client)

    state = tmp_path / "display-mode.json"
    state.write_text(json.dumps({"preset": "1080p60", "connector": "HDMI-A-1"}))
    monkeypatch.setenv("DSIGN_DISPLAY_STATE", str(state))

    called: list = []

    def _run(cmd, **kwargs):
        called.append(cmd)
        return MagicMock(returncode=0, stdout="ok")

    monkeypatch.setattr("dsign.routes.api.api_routes.subprocess.run", _run)

    rv = client.post(
        "/api/settings/display/apply",
        json={"preset": "auto", "connector": "HDMI-A-1"},
        headers=headers,
    )

    assert rv.status_code == 200
    body = rv.get_json()
    assert body.get("success") is True
    assert not body.get("unchanged")
    assert called and "dsign-display-apply" in " ".join(map(str, called[0]))
