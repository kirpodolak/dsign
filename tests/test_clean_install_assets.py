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


def test_netplan_helper_loads_standalone_without_package_import():
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    script = (root / "scripts" / "dsign-netplan-to-nm").read_text(encoding="utf-8")
    assert "spec_from_file_location" in script
    assert "from dsign.services" not in script

    code = (
        "import importlib.util, sys;"
        f"p = r'{root / 'dsign' / 'services' / 'network_manager.py'}';"
        "s = importlib.util.spec_from_file_location('nm_standalone', p);"
        "m = importlib.util.module_from_spec(s); sys.modules[s.name] = m; s.loader.exec_module(m);"
        "print(m.set_netplan_renderer_networkmanager('network:\\n  version: 2\\n'))"
    )
    proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    assert "renderer: NetworkManager" in proc.stdout
