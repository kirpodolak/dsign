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

    def stop_after_start(url):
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

    pm._web_viewer.start.assert_called_once_with("https://screens.example/school/")
    pm._web_viewer.stop.assert_called()
    pm._safe_loadfile.assert_not_called()
    pm._issue_loadfile.assert_not_called()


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


def test_content_cache_disabled_by_default(monkeypatch, tmp_path):
    monkeypatch.delenv("DSIGN_CONTENT_CACHE_ENABLED", raising=False)
    cache = ContentCache(cache_dir=str(tmp_path / "cache"), logger=MagicMock())
    assert cache.enabled() is False
    monkeypatch.setenv("DSIGN_CONTENT_CACHE_ENABLED", "1")
    assert cache.enabled() is True


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="bash required")
def test_web_launch_rejects_non_http_url():
    proc = subprocess.run(
        ["/bin/bash", str(_REPO_ROOT / "scripts" / "dsign-web-launch"), "ftp://example.com"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert proc.returncode == 2
