"""Upload naming: unicode names are preserved and collisions uniquified.

Regression: werkzeug's secure_filename is ASCII-only, so «Отчёт.pdf»
became «pdf» and several Cyrillic-named uploads overwrote each other —
only the last file survived.
"""

import io

from werkzeug.datastructures import FileStorage

from dsign.services.file_service import FileService

_PDF = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\ntrailer\ntrailer\n%%EOF"


def _svc(tmp_path):
    class _L:
        def info(self, *a, **k): pass
        def warning(self, *a, **k): pass
        def error(self, *a, **k): pass

    return FileService(str(tmp_path), logger=_L())


def _upload(svc, name: str) -> str:
    storage = FileStorage(stream=io.BytesIO(_PDF), filename=name)
    return svc.handle_upload([storage])[0]


def test_cyrillic_filename_is_preserved(tmp_path):
    svc = _svc(tmp_path)
    saved = _upload(svc, "Отчёт для экранов.pdf")
    assert saved == "Отчёт для экранов.pdf"
    assert (tmp_path / saved).exists()


def test_colliding_names_get_unique_suffix(tmp_path):
    svc = _svc(tmp_path)
    first = _upload(svc, "Отчёт.pdf")
    second = _upload(svc, "Отчёт.pdf")
    assert first == "Отчёт.pdf"
    assert second == "Отчёт_1.pdf"
    assert (tmp_path / first).exists()
    assert (tmp_path / second).exists()


def test_path_traversal_is_neutralized(tmp_path):
    svc = _svc(tmp_path)
    saved = _upload(svc, "../../evil.png")
    assert saved == "evil.png"
    assert (tmp_path / "evil.png").exists()
    assert not (tmp_path.parent / "evil.png").exists()


def test_delete_resolves_unicode_name(tmp_path):
    svc = _svc(tmp_path)
    saved = _upload(svc, "Презентация.pdf")
    result = svc.delete_files([saved])
    assert result["deleted"] == [saved]
    assert not (tmp_path / saved).exists()


def test_catalog_delete_resolves_unicode_name(tmp_path):
    from unittest.mock import MagicMock

    from dsign.services.file_service import FileService
    from dsign.services.media_catalog_service import remove_storage_key_everywhere

    svc = _svc(tmp_path)
    saved = _upload(svc, "Презентация для родителей.pdf")

    result = remove_storage_key_everywhere(
        db_session=MagicMock(),
        playlist_service=MagicMock(),
        file_service=svc,
        external_media_service=None,
        storage_key=saved,
    )
    assert result.get("success") is True
    assert not (tmp_path / saved).exists()
