"""Auto folders by content type (gallery): creation, mapping, assign rules."""

import pytest

from dsign.models import MediaFolder, MediaItemMeta
from dsign.routes.api import api_routes as api_mod


def test_ensure_media_folder_idempotent(schedule_db):
    _app, session, *_ = schedule_db
    id1 = api_mod._ensure_media_folder("Видео")
    id2 = api_mod._ensure_media_folder("Видео")
    assert id1 == id2
    assert session.query(MediaFolder).filter_by(name="Видео").count() == 1


@pytest.mark.parametrize(
    "provider,expected_name",
    [
        ("rutube", api_mod.AUTO_FOLDER_RUTUBE),
        ("RUTUBE", api_mod.AUTO_FOLDER_RUTUBE),
        ("vkvideo", api_mod.AUTO_FOLDER_VKVIDEO),
        ("webpage", api_mod.AUTO_FOLDER_KIOSK),
        ("unknown", api_mod.AUTO_FOLDER_VIDEOS),
        ("", api_mod.AUTO_FOLDER_VIDEOS),
    ],
)
def test_external_auto_folder_mapping(schedule_db, provider, expected_name):
    _app, session, *_ = schedule_db
    fid = api_mod._external_auto_folder_id(provider)
    row = session.get(MediaFolder, fid)
    assert row is not None
    assert row.name == expected_name


def test_auto_assign_respects_existing_folder(schedule_db):
    _app, session, *_ = schedule_db
    custom = api_mod._ensure_media_folder("Моё")
    auto = api_mod._ensure_media_folder(api_mod.AUTO_FOLDER_IMAGES)

    api_mod._auto_assign_storage_key("pic.jpg", custom, only_if_unset=False)
    api_mod._auto_assign_storage_key("pic.jpg", auto, only_if_unset=True)
    assert session.get(MediaItemMeta, "pic.jpg").folder_id == custom

    api_mod._auto_assign_storage_key("new.mp4", auto, only_if_unset=True)
    assert session.get(MediaItemMeta, "new.mp4").folder_id == auto
