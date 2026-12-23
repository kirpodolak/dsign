"""PDF presenter: viewer HTML, extension detection, playlist persistence."""

from pathlib import Path

from flask_wtf.csrf import generate_csrf

from dsign.services import pdf_presenter


def _login_session(client, user) -> None:
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True


def test_is_pdf():
    assert pdf_presenter.is_pdf("slides.pdf")
    assert pdf_presenter.is_pdf("/media/Deck.PDF")
    assert not pdf_presenter.is_pdf("video.mp4")
    assert not pdf_presenter.is_pdf("")
    assert not pdf_presenter.is_pdf("pdf-ish.png")


def test_build_viewer_html_embeds_config():
    html = pdf_presenter.build_viewer_html(
        ["pages/page-0001.png", "pages/page-0002.png"], "auto", 12
    )
    assert '"mode": "auto"' in html
    assert '"interval": 12' in html
    assert "page-0001.png" in html and "page-0002.png" in html
    assert "setInterval" in html


def test_build_viewer_html_defaults_and_clamps():
    # unknown mode falls back to click
    assert '"mode": "click"' in pdf_presenter.build_viewer_html(["p.png"], "weird", 5)
    # interval is clamped to a sane minimum
    assert '"interval": 2' in pdf_presenter.build_viewer_html(["p.png"], "auto", 1)


def test_playlist_service_persists_pdf_settings(schedule_db, tmp_path):
    app, session, user, playlist = schedule_db
    media = tmp_path / "media"
    media.mkdir(parents=True, exist_ok=True)
    (media / "slides.pdf").write_bytes(b"%PDF-1.4\n%fake\n")
    app.config["MEDIA_ROOT"] = str(media)

    from dsign.services.playlist_service import PlaylistService

    with app.app_context():
        svc = PlaylistService(session)
        result = svc.update_playlist_files(
            playlist.id,
            [
                {
                    "file_name": "slides.pdf",
                    "duration": 90,
                    "pdf_mode": "auto",
                    "pdf_interval": 20,
                    "order": 1,
                }
            ],
        )
        assert result.get("success") is True

        items = svc.get_playlist_items(playlist.id)["items"]
        row = next(i for i in items if i["file_name"] == "slides.pdf")
        assert row["is_pdf"] is True
        assert row["pdf_mode"] == "auto"
        assert row["pdf_interval"] == 20


def test_playlist_service_nulls_pdf_settings_for_non_pdf(schedule_db, tmp_path):
    app, session, user, playlist = schedule_db
    media = tmp_path / "media"
    media.mkdir(parents=True, exist_ok=True)
    (media / "pic.png").write_bytes(b"\x89PNG fake")
    app.config["MEDIA_ROOT"] = str(media)

    from dsign.services.playlist_service import PlaylistService

    with app.app_context():
        svc = PlaylistService(session)
        result = svc.update_playlist_files(
            playlist.id,
            [{"file_name": "pic.png", "duration": 10, "order": 1}],
        )
        assert result.get("success") is True

        items = svc.get_playlist_items(playlist.id)["items"]
        row = next(i for i in items if i["file_name"] == "pic.png")
        assert row["is_pdf"] is False
        assert row["pdf_mode"] is None


def _make_pdf(path: Path, pages: int = 3) -> None:
    import fitz

    doc = fitz.open()
    for i in range(pages):
        page = doc.new_page()
        page.insert_text((72, 72), f"Slide {i + 1}", fontsize=24)
    doc.save(str(path))
    doc.close()


def test_pdf_page_endpoint(api_client, tmp_path):
    client, app, user, _playlist = api_client
    _login_session(client, user)

    media = tmp_path / "media"
    media.mkdir(parents=True, exist_ok=True)
    app.config["MEDIA_ROOT"] = str(media)
    _make_pdf(media / "deck.pdf", pages=3)

    rv = client.get("/api/media/pdf_page?filename=deck.pdf&page=2")
    assert rv.status_code == 200
    assert rv.headers.get("X-Pdf-Pages") == "3"
    assert rv.mimetype == "image/png"
    assert rv.data[:8] == b"\x89PNG\r\n\x1a\n"

    rv2 = client.get("/api/media/pdf_page?filename=deck.pdf&page=99")
    assert rv2.status_code == 404


def test_pdf_thumbnail_first_page(tmp_path):
    import fitz  # noqa: F401 -- ensure pymupdf is available for the service

    from dsign.services.thumbnail_service import ThumbnailService

    upload = tmp_path / "media"
    thumbs = tmp_path / "thumbs"
    upload.mkdir()
    thumbs.mkdir()
    _make_pdf(upload / "deck.pdf", pages=2)

    class _L:
        def debug(self, *a, **k): pass
        def info(self, *a, **k): pass
        def warning(self, *a, **k): pass
        def error(self, *a, **k): pass

    svc = ThumbnailService(str(upload), str(thumbs), logger=_L())
    out = svc.generate_thumbnail("deck.pdf")
    assert out is not None
    from PIL import Image

    with Image.open(out) as im:
        assert im.size[0] <= 300 and im.size[1] <= 300


def test_viewer_html_advance_url():
    html = pdf_presenter.build_viewer_html(
        ["pages/page-0001.png", "pages/page-0002.png"],
        "click",
        10,
        advance_url="http://127.0.0.1/api/playback/pdf_advance?token=abc",
    )
    assert "http://127.0.0.1/api/playback/pdf_advance?token=abc" in html
    assert "finish()" in html
    # Without an advance URL the deck keeps looping as before
    loop_html = pdf_presenter.build_viewer_html(["p.png"], "click", 10)
    assert '"advance_url": ""' in loop_html


def test_advance_token_roundtrip():
    import threading

    adv, ret = pdf_presenter.arm_signals("tok-1")
    assert isinstance(adv, threading.Event)
    assert isinstance(ret, threading.Event)
    assert not adv.is_set()
    assert not ret.is_set()

    assert pdf_presenter.trigger_advance("wrong") is False
    assert pdf_presenter.trigger_retreat("wrong") is False
    assert not adv.is_set()
    assert not ret.is_set()

    assert pdf_presenter.trigger_advance("tok-1") is True
    assert adv.is_set()
    assert not ret.is_set()

    assert pdf_presenter.trigger_retreat("tok-1") is True
    assert ret.is_set()

    # A new item replaces the token; stale viewers can't signal it
    adv2, ret2 = pdf_presenter.arm_signals("tok-2")
    assert pdf_presenter.trigger_advance("tok-1") is False
    assert pdf_presenter.trigger_retreat("tok-1") is False
    assert not adv2.is_set()
    assert not ret2.is_set()
    assert pdf_presenter.trigger_retreat("tok-2") is True
    assert ret2.is_set()


def test_playback_pause_model_roundtrip(schedule_db):
    from dsign.models import PlaybackPause

    _app, session, user, playlist = schedule_db
    row = PlaybackPause(
        playlist_id=playlist.id,
        item_index=2,
        media_key="ext-2",
        position_sec=12.5,
    )
    session.add(row)
    session.commit()

    got = session.get(PlaybackPause, playlist.id)
    assert got is not None
    assert got.item_index == 2
    assert got.media_key == "ext-2"
    assert abs(got.position_sec - 12.5) < 1e-6
    d = got.to_dict()
    assert d["playlist_id"] == playlist.id and d["item_index"] == 2
