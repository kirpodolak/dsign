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


def _load_deploy_module():
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(
        "dsign_deploy_manifest", _REPO_ROOT / "scripts" / "dsign-deploy-manifest.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(spec.name, None)
    return mod


def test_cli_accepts_project_root_before_and_after_subcommand(capsys):
    mod = _load_deploy_module()
    root = str(_REPO_ROOT)
    assert mod.main(["apply", "--dry-run", "--project-root", root, "--json"]) == 0
    assert mod.main(["--project-root", root, "apply", "--dry-run", "--json"]) == 0
    assert mod.main(["verify", "--project-root", root, "--json"]) == 1
    capsys.readouterr()


def test_if_missing_present_is_skipped_not_drift(tmp_path):
    mod = _load_deploy_module()
    src = tmp_path / "repo" / "wayland.env.example"
    dst = tmp_path / "wayland.env"
    src.parent.mkdir(parents=True)
    src.write_text("WLR_RENDERER=vulkan\n", encoding="utf-8")
    dst.write_text("WLR_RENDERER=gles2\n", encoding="utf-8")

    entry = mod.Entry(
        src="wayland.env.example",
        dest=str(dst),
        mode="if-missing",
    )
    result = mod._check_entry(tmp_path / "repo", entry)
    assert result.status == "SKIP"
