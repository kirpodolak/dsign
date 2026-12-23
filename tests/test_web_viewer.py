"""Tests for live web-page playback (WebViewer) and SSD-friendly defaults."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from dsign.services.content_cache import ContentCache
from dsign.services.external_media_service import ExternalMediaService
from dsign.services.playback_slideshow import PlaybackSlideshowLoop
from dsign.services.playlist_management import PlaylistManager
from dsign.services.web_viewer import WebViewer

_REPO_ROOT = Path(__file__).resolve().parents[1]


def test_web_viewer_logs_and_tracks_active_process(tmp_path, monkeypatch):
    monkeypatch.setattr(WebViewer, "PID_FILE", tmp_path / "web.pid")
    logger = MagicMock()
    viewer = WebViewer(logger=logger, mpv_manager=MagicMock())
    viewer._log("info", "hello", {"a": 1})
    logger.info.assert_called_once_with("hello", extra={"a": 1})
    assert viewer.is_active() is False

    proc = MagicMock()
    proc.poll.return_value = None
    proc.pid = 4242
    viewer._proc = proc
    assert viewer.is_active() is True

    proc.poll.return_value = 0
    assert viewer.is_active() is False


def test_web_item_detection_and_url_extraction():
    assert WebViewer.is_web_item({"is_web": True, "path": "https://example.com"})
    assert WebViewer.is_web_item({"provider": "webpage", "path": "https://example.com"})
    assert WebViewer.is_web_item({"path": "web://https://example.com"})
    assert not WebViewer.is_web_item({"path": "https://rutube.ru/video/abc/"})
    assert not WebViewer.is_web_item(None)
    assert WebViewer.extract_url({"path": "web://https://example.com/a?b=1"}) == "https://example.com/a?b=1"


def test_resolve_webpage_external_item(null_logger, tmp_path):
    pm = PlaylistManager(null_logger, None, str(tmp_path), MagicMock(), MagicMock(), MagicMock())
    row = MagicMock()
    row.url = "https://screens.example/school/"
    row.provider = "webpage"
    svc = MagicMock()
    svc.get_by_key.return_value = row
    pm.set_external_media_service(svc)

    item = pm._resolve_playlist_item_path("ext-3")
    assert item is not None
    assert item["is_web"] is True
    assert item["is_video"] is False
    assert item["path"] == "web://https://screens.example/school/"
    svc.ensure_fresh_playback.assert_not_called()


def test_slideshow_plays_web_item_via_web_viewer(null_logger, tmp_path):
    pm = PlaylistManager(null_logger, None, str(tmp_path), MagicMock(), MagicMock(), MagicMock())
    pm._app = Flask(__name__)
    pm._active_playlist_id = 1
    pm._playback_run_id = 1
    pm._stop_event.clear()
    pm._web_viewer = MagicMock()
    pm._web_viewer.extract_url.return_value = "https://screens.example/school/"
    pm._web_viewer.start.return_value = True
    pm._safe_loadfile = MagicMock()
    pm._issue_loadfile = MagicMock()
    pm._set_loop_position = MagicMock()
    pm._on_playlist_item_start = MagicMock()
    pm._set_last_good_playback = MagicMock()
    pm._refresh_item_playback_path = MagicMock(return_value=True)
    pm._apply_remote_skip_after_item = MagicMock(return_value=None)

    def stop_after_start(url, **kwargs):
        pm._stop_event.set()
        return True

    pm._web_viewer.start.side_effect = stop_after_start

    items = [{
        "key": "ext-3",
        "path": "web://https://screens.example/school/",
        "page_url": "https://screens.example/school/",
        "provider": "webpage",
        "is_web": True,
        "is_video": False,
        "duration": 15,
    }]
    PlaybackSlideshowLoop(pm).run(1, items, 0, playback_run_id=1)

    pm._web_viewer.start.assert_called_once_with("https://screens.example/school/", swap=False)
    pm._web_viewer.stop.assert_called()
    pm._safe_loadfile.assert_not_called()
    pm._issue_loadfile.assert_not_called()


def test_web_viewer_reuses_active_browser_for_same_url(tmp_path, monkeypatch):
    monkeypatch.setattr(WebViewer, "PID_FILE", tmp_path / "web.pid")
    monkeypatch.setattr("os.killpg", MagicMock(), raising=False)
    monkeypatch.setattr("os.kill", MagicMock(), raising=False)
    import signal

    monkeypatch.setattr(signal, "SIGKILL", signal.SIGTERM, raising=False)
    viewer = WebViewer(logger=MagicMock(), mpv_manager=MagicMock())
    proc = MagicMock()
    proc.poll.return_value = None
    proc.pid = 4242

    with patch("dsign.services.web_viewer.subprocess.Popen", return_value=proc) as popen:
        assert viewer.start("https://screens.example/school/") is True
        assert viewer.start("https://screens.example/school/") is True
        assert popen.call_count == 1
        proc.kill.assert_not_called()
        import os

        os.killpg.assert_not_called()

        assert viewer.start("https://screens.example/other/") is True
        assert popen.call_count == 2
        assert os.killpg.called
        viewer.stop()
        assert viewer.is_active() is False


def test_slideshow_keeps_single_web_item_open_across_cycles(null_logger, tmp_path):
    pm = PlaylistManager(null_logger, None, str(tmp_path), MagicMock(), MagicMock(), MagicMock())
    pm._app = Flask(__name__)
    pm._active_playlist_id = 1
    pm._playback_run_id = 1
    pm._stop_event.clear()
    pm._web_viewer = MagicMock()
    pm._web_viewer.extract_url.return_value = "https://screens.example/school/"
    pm._web_viewer.start.return_value = True
    pm._set_loop_position = MagicMock()
    pm._on_playlist_item_start = MagicMock()
    pm._set_last_good_playback = MagicMock()
    pm._refresh_item_playback_path = MagicMock(return_value=True)
    pm._apply_remote_skip_after_item = MagicMock(return_value=None)

    cycles = {"n": 0, "stop_calls_during_loop": None}

    def two_cycles_then_stop(_deadline, step=0.5):
        cycles["n"] += 1
        if cycles["n"] >= 2:
            pm._stop_event.set()
            cycles["stop_calls_during_loop"] = pm._web_viewer.stop.call_count

    pm._sleep_until = two_cycles_then_stop

    items = [{
        "key": "ext-3",
        "path": "web://https://screens.example/school/",
        "page_url": "https://screens.example/school/",
        "provider": "webpage",
        "is_web": True,
        "is_video": False,
        "duration": 30,
    }]
    PlaybackSlideshowLoop(pm).run(1, items, 0, playback_run_id=1)

    assert cycles["n"] == 2
    assert pm._web_viewer.start.call_count == 2
    assert cycles["stop_calls_during_loop"] == 0
    assert pm._web_viewer.stop.called


def test_fetch_page_title_decodes_utf8_without_charset(tmp_path):
    svc = ExternalMediaService(MagicMock(), str(tmp_path), MagicMock())
    resp = MagicMock()
    resp.status_code = 200
    resp.encoding = "ISO-8859-1"
    resp.headers = {"Content-Type": "text/html"}
    html_bytes = "<html><head><title>Реверс · Экраны гимназии</title></head><body></body></html>".encode("utf-8")
    resp.iter_content.return_value = iter([html_bytes])

    with patch("dsign.services.external_media_service.requests.get", return_value=resp):
        title = svc._fetch_page_title("https://screens.example/school/")
    assert title == "Реверс · Экраны гимназии"


def test_external_media_get_or_create_webpage_skips_ytdlp(tmp_path):
    from dsign.extensions import db
    import dsign.models as models

    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI="sqlite:///:memory:", SQLALCHEMY_TRACK_MODIFICATIONS=False)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        svc = ExternalMediaService(db.session, str(tmp_path), MagicMock())
        svc.resolve_info = MagicMock(side_effect=AssertionError("yt-dlp must not run for webpage"))
        svc._fetch_page_title = MagicMock(return_value="Реверс · Экраны гимназии")

        row, created = svc.get_or_create("https://screens.example/school/", media_type="webpage")
        assert created is True
        assert row.provider == "webpage"
        assert row.title == "Реверс · Экраны гимназии"
        d = row.to_media_file_dict()
        assert d["is_web"] is True
        assert d["is_video"] is False
        assert d["mimetype"] == "text/html"


def test_generic_url_auto_detected_as_webpage_and_upgrades_unknown(tmp_path):
    from dsign.extensions import db
    import dsign.models as models

    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI="sqlite:///:memory:", SQLALCHEMY_TRACK_MODIFICATIONS=False)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        svc = ExternalMediaService(db.session, str(tmp_path), MagicMock())
        svc.resolve_info = MagicMock(side_effect=AssertionError("yt-dlp must not run for web pages"))
        svc._fetch_page_title = MagicMock(return_value="Реверс · Экраны гимназии")

        url = "https://screens.primakov.school/vpk-2026/school/"
        row, created = svc.get_or_create(url, media_type="video")
        assert created is True
        assert row.provider == "webpage"

        row2, created2 = svc.get_or_create(url)
        assert created2 is False
        assert row2.id == row.id

        legacy = models.ExternalMedia(url="https://legacy.example/screen/", provider="unknown")
        db.session.add(legacy)
        db.session.commit()
        healed, _ = svc.get_or_create("https://legacy.example/screen/", media_type="video")
        assert healed.provider == "webpage"

        for video_url in (
            "https://rutube.ru/video/abc/",
            "https://vkvideo.ru/video-123_456",
            "https://www.youtube.com/watch?v=abc",
            "https://example.com/files/clip.mp4",
            "https://example.com/live/stream.m3u8",
        ):
            assert svc.should_treat_as_webpage(video_url) is False, video_url


def test_content_cache_disabled_by_default(monkeypatch, tmp_path):
    monkeypatch.delenv("DSIGN_CONTENT_CACHE_ENABLED", raising=False)
    cache = ContentCache(cache_dir=str(tmp_path / "cache"), logger=MagicMock())
    assert cache.enabled() is False
    monkeypatch.setenv("DSIGN_CONTENT_CACHE_ENABLED", "1")
    assert cache.enabled() is True


def test_web_launch_uses_chrome_kiosk_with_ram_only_profile():
    text = (_REPO_ROOT / "scripts" / "dsign-web-launch").read_text(encoding="utf-8")
    assert "--kiosk" in text
    assert "--user-data-dir=" in text
    assert '--disk-cache-dir="$WEB_ROOT/chrome-cache"' in text
    assert '"enabled"] = False' in text
    assert "/var/lib/dsign" not in text


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="bash required")
def test_web_launch_rejects_non_http_url():
    proc = subprocess.run(
        ["/bin/bash", str(_REPO_ROOT / "scripts" / "dsign-web-launch"), "ftp://example.com"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode == 2


def test_get_status_skips_mpv_ipc_while_web_viewer_active(null_logger, tmp_path):
    pm = PlaylistManager(null_logger, None, str(tmp_path), MagicMock(), MagicMock(), MagicMock())
    row = MagicMock()
    row.status = "playing"
    row.playlist_id = 4
    row.source = "manual"
    row.rule_id = None
    row.previous_source = None
    row.previous_rule_id = None
    row.previous_playlist_id = None
    pm.db_session.query.return_value.get.return_value = row
    pm._web_viewer = MagicMock()
    pm._web_viewer.is_active.return_value = True
    pm._get_mpv_playback_snapshot = MagicMock(side_effect=AssertionError("IPC must not be called"))
    pm._mpv_get_light = MagicMock(side_effect=AssertionError("IPC must not be called"))
    pm._mpv_has_active_media = MagicMock(side_effect=AssertionError("IPC must not be called"))
    pm._get_loop_position_snapshot = MagicMock(return_value=(0, 1))
    pm._get_current_media_label = MagicMock(return_value="Реверс · Экраны гимназии")

    st = pm.get_status()
    assert st["status"] == "playing"
    assert st["playlist_id"] == 4
    assert st["web_viewer_active"] is True
    assert st["idle_logo"] is False
    assert st["stale_playing"] is False


def test_playlist_items_include_external_titles(tmp_path):
    from dsign.extensions import db
    from dsign.models import ExternalMedia, Playlist, PlaylistFiles
    from dsign.services.playlist_service import PlaylistService

    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI="sqlite:///:memory:", SQLALCHEMY_TRACK_MODIFICATIONS=False)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        pl = Playlist(name="Web PL")
        db.session.add(pl)
        db.session.commit()
        ext = ExternalMedia(url="https://screens.example/", provider="webpage", title="Реверс · Экраны гимназии")
        db.session.add(ext)
        db.session.commit()
        db.session.add(PlaylistFiles(playlist_id=pl.id, file_name=f"ext-{ext.id}", order=1, duration=30))
        db.session.commit()

        app.external_media_service = ExternalMediaService(db.session, str(tmp_path), MagicMock())
        svc = PlaylistService(db.session)
        out = svc.get_playlist_items(pl.id)
        item = out["items"][0]
        assert item["title"] == "Реверс · Экраны гимназии"
        assert item["is_web"] is True
        assert item["is_video"] is False


def test_thumbnail_endpoint_does_not_block_on_ffmpeg(tmp_path):
    import importlib
    from dsign.extensions import db, login_manager
    from dsign.models import User
    from dsign.routes import create_blueprints
    from dsign.routes.api.api_routes import init_api_routes
    from dsign.services.thumbnail_service import ThumbnailService

    api_mod = importlib.import_module("dsign.routes.api.api_routes")

    app = Flask(__name__, static_folder=str(_REPO_ROOT / "dsign" / "static"))
    app.config.update(
        TESTING=True,
        SECRET_KEY="t",
        SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        UPLOAD_FOLDER=str(tmp_path),
        THUMBNAIL_FOLDER=str(tmp_path / "thumbs"),
    )
    db.init_app(app)
    login_manager.init_app(app)

    @login_manager.user_loader
    def _load_user(user_id):
        return User(id=int(user_id), username="admin", is_admin=True)
    (tmp_path / "clip.mp4").write_bytes(b"\x00" * 100)
    ts = ThumbnailService(
        upload_folder=str(tmp_path),
        thumbnail_folder=str(tmp_path / "thumbs"),
        logger=MagicMock(),
    )
    ts.generate_thumbnail = MagicMock(side_effect=lambda fn: time.sleep(2.0))
    app.thumbnail_service = ts
    app.external_media_service = MagicMock()
    app.external_media_service.get_by_key.return_value = None
    app.external_media_service.get_cached_thumbnail_path.return_value = None

    _main_bp, api_bp = create_blueprints()
    init_api_routes(api_bp, {"file_service": MagicMock(), "playback_service": MagicMock()})
    app.register_blueprint(api_bp)

    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess["_user_id"] = "1"
            sess["_fresh"] = True
        t0 = time.monotonic()
        resp = c.get("/api/media/thumbnail/clip.mp4")
        elapsed = time.monotonic() - t0
    assert resp.status_code == 200
    assert elapsed < 0.5, f"thumbnail endpoint blocked for {elapsed:.2f}s"
