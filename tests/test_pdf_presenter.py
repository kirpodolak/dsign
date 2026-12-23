"""PDF presenter: viewer HTML, extension detection, playlist persistence."""

from dsign.services import pdf_presenter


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
