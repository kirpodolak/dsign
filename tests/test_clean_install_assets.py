"""Regression tests for clean-install fallback images and idle-logo self-healing."""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from dsign.services.thumbnail_service import ensure_valid_idle_logo, is_valid_image

_IMAGES = Path(__file__).resolve().parents[1] / "dsign" / "static" / "images"


def test_bundled_fallback_images_are_not_empty_and_valid():
    for name in ("placeholder.jpg", "default-preview.jpg", "default-file-icon.png"):
        p = _IMAGES / name
        assert p.is_file(), f"missing {name}"
        assert p.stat().st_size > 512, f"{name} must not be a 0-byte placeholder"
        assert is_valid_image(p), f"{name} must be a readable image"


def test_ensure_valid_idle_logo_repairs_zero_byte_file(tmp_path):
    logo = tmp_path / "media" / "idle_logo.jpg"
    logo.parent.mkdir(parents=True)
    logo.write_bytes(b"")

    ensure_valid_idle_logo(logo, _IMAGES / "placeholder.jpg")

    assert is_valid_image(logo)
    with Image.open(logo) as img:
        assert img.size == (1920, 1080)


def test_install_sh_validates_existing_idle_logo():
    script = (Path(__file__).resolve().parents[1] / "install.sh").read_text(encoding="utf-8")
    assert "im.verify()" in script
    assert "placeholder.jpg" in script
