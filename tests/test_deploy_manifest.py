"""Integrity checks for deploy/manifest.yaml (x86_64 + Wayland layout)."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[1]
_MANIFEST = _REPO_ROOT / "deploy" / "manifest.yaml"


def _entries() -> list[dict]:
    data = yaml.safe_load(_MANIFEST.read_text(encoding="utf-8"))
    return data["entries"]


def test_manifest_sources_exist_and_unique_dests():
    entries = _entries()
    dests: set[str] = set()
    for entry in entries:
        src = _REPO_ROOT / entry["src"]
        assert src.is_file(), f"manifest src missing: {entry['src']}"
        assert entry["dest"] not in dests, f"duplicate dest in manifest: {entry['dest']}"
        dests.add(entry["dest"])


def test_lf_critical_files_have_lf_and_shebang():
    for entry in _entries():
        dest = entry["dest"]
        if entry.get("strip_crlf") or dest.startswith(("/etc/systemd/", "/etc/sudoers.d/")):
            raw = (_REPO_ROOT / entry["src"]).read_bytes()
            assert b"\r" not in raw, f"CRLF found in {entry['src']}"
        if dest.startswith("/usr/local/bin/"):
            first = (_REPO_ROOT / entry["src"]).read_bytes().split(b"\n", 1)[0]
            assert first.startswith(b"#!"), f"missing shebang in {entry['src']}"


def test_deployed_templates_are_valid():
    json.loads((_REPO_ROOT / "deploy/config/settings.json.example").read_text(encoding="utf-8"))
    ET.parse(_REPO_ROOT / "deploy/labwc/rc.xml")
    for unit in (_REPO_ROOT / "deploy/systemd").glob("*.service"):
        text = unit.read_text(encoding="utf-8")
        assert "[Unit]" in text and "[Service]" in text
        assert "/home/dsign" not in text
        assert "dsign-mpv-wayland" not in text
