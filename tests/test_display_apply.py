"""Unit tests for dsign-display-apply x86 EDID generation and connector selection."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import struct
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "dsign-display-apply"


@pytest.fixture(scope="module")
def display_apply():
    loader = importlib.machinery.SourceFileLoader("dsign_display_apply", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _make_conn(
    root: Path, card: str, name: str, edid_bytes: int = 0, status: str = "disconnected"
) -> tuple[Path, Path]:
    # Real sysfs layout is flat: /sys/class/drm/card1-HDMI-A-1/
    (root / "sys" / card).mkdir(parents=True, exist_ok=True)
    sys_conn = root / "sys" / f"{card}-{name}"
    dbg_conn = root / "dbg" / card.removeprefix("card") / name
    sys_conn.mkdir(parents=True, exist_ok=True)
    dbg_conn.mkdir(parents=True, exist_ok=True)
    (sys_conn / "edid").write_bytes(b"\x00" * edid_bytes)
    (sys_conn / "status").write_bytes(status.encode() + b"\n")
    (dbg_conn / "edid_override").write_bytes(b"")
    (dbg_conn / "force").write_bytes(b"unspecified\n")
    return sys_conn, dbg_conn


@pytest.mark.parametrize(
    "preset,expected_khz",
    [("1080p60", 148500), ("4k30", 297000), ("4k60", 594000)],
)
def test_build_edid_checksums_and_clock(display_apply, preset, expected_khz):
    edid = display_apply.build_edid(preset)
    assert len(edid) == 256
    assert sum(edid[:128]) % 256 == 0
    assert sum(edid[128:]) % 256 == 0
    assert struct.unpack_from("<H", edid, 54)[0] * 10 == expected_khz
    assert struct.unpack_from("<H", edid, 128 + 24)[0] * 10 == expected_khz
    assert edid[0:8] == bytes.fromhex("00FFFFFFFFFFFF00")
    # Basic-audio-supported bit must be set, otherwise HDMI audio is
    # disabled on connectors with a forced EDID.
    assert edid[20] & 0x40


def test_apply_x86_forces_only_primary_hdmi(display_apply, tmp_path, monkeypatch):
    monkeypatch.setenv("DSIGN_DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.setenv("DSIGN_DRM_DEBUGFS", str(tmp_path / "dbg"))

    _, dbg_dp = _make_conn(tmp_path, "card1", "DP-1", edid_bytes=384)
    sys_hdmi1, dbg_hdmi1 = _make_conn(tmp_path, "card1", "HDMI-A-1", edid_bytes=0)
    _, dbg_hdmi2 = _make_conn(tmp_path, "card1", "HDMI-A-2", edid_bytes=0)
    _, dbg_hdmi3 = _make_conn(tmp_path, "card1", "HDMI-A-3", edid_bytes=128)
    (sys_hdmi1 / "enabled").write_text("enabled\n")

    rc, lines = display_apply.apply_x86("4k60")
    assert rc == 0
    assert any("card1-HDMI-A-1 (forced)" in line for line in lines)

    assert (dbg_hdmi1 / "edid_override").stat().st_size == 256
    assert (dbg_hdmi1 / "force").read_bytes() == b"on"

    assert (dbg_hdmi2 / "edid_override").read_bytes() == b"reset"
    assert (dbg_hdmi2 / "force").read_bytes() == b"unspecified"
    assert any("card1-HDMI-A-2 (phantom released)" in line for line in lines)

    assert (dbg_hdmi3 / "edid_override").stat().st_size == 256
    assert (dbg_hdmi3 / "force").read_bytes() == b"unspecified\n"

    assert (dbg_dp / "force").read_bytes() == b"unspecified\n"


def test_apply_x86_auto_resets_overrides(display_apply, tmp_path, monkeypatch):
    monkeypatch.setenv("DSIGN_DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.setenv("DSIGN_DRM_DEBUGFS", str(tmp_path / "dbg"))

    _, dbg_hdmi1 = _make_conn(tmp_path, "card1", "HDMI-A-1")
    (dbg_hdmi1 / "force").write_bytes(b"on")
    (dbg_hdmi1 / "edid_override").write_bytes(b"\x01" * 256)

    rc, _ = display_apply.apply_x86("auto")
    assert rc == 0
    assert (dbg_hdmi1 / "edid_override").read_bytes() == b"reset"
    assert (dbg_hdmi1 / "force").read_bytes() == b"unspecified"


def test_apply_x86_auto_tolerates_lockdown_eperm(display_apply, tmp_path, monkeypatch):
    """Secure Boot lockdown blocks debugfs writes; 'auto' must still succeed."""
    monkeypatch.setenv("DSIGN_DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.setenv("DSIGN_DRM_DEBUGFS", str(tmp_path / "dbg"))

    _, dbg_hdmi1 = _make_conn(tmp_path, "card1", "HDMI-A-1")
    os.chmod(dbg_hdmi1 / "edid_override", 0o444)
    os.chmod(dbg_hdmi1 / "force", 0o444)
    monkeypatch.setattr(display_apply, "_lockdown_active", lambda: True)

    rc, lines = display_apply.apply_x86("auto")

    assert rc == 0
    assert any(line.startswith("WARNING:") for line in lines)
    assert not any(line.startswith("ERROR:") for line in lines)


def test_apply_x86_fixed_preset_fails_under_lockdown(display_apply, tmp_path, monkeypatch):
    monkeypatch.setenv("DSIGN_DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.setenv("DSIGN_DRM_DEBUGFS", str(tmp_path / "dbg"))

    _, dbg_hdmi1 = _make_conn(tmp_path, "card1", "HDMI-A-1")
    os.chmod(dbg_hdmi1 / "edid_override", 0o444)
    os.chmod(dbg_hdmi1 / "force", 0o444)
    monkeypatch.setattr(display_apply, "_lockdown_active", lambda: True)

    rc, lines = display_apply.apply_x86("1080p60")

    assert rc == 1
    assert any(line.startswith("ERROR:") for line in lines)
    assert any("Secure Boot lockdown" in line for line in lines)


def test_apply_x86_auto_forces_1080p60_when_connected_without_edid(
    display_apply, tmp_path, monkeypatch
):
    """Monitor with a dead DDC line: HPD works but EDID is empty — auto must not
    leave the screen black; it falls back to the built-in 1080p60 EDID."""
    monkeypatch.setenv("DSIGN_DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.setenv("DSIGN_DRM_DEBUGFS", str(tmp_path / "dbg"))

    _, dbg_hdmi1 = _make_conn(tmp_path, "card1", "HDMI-A-1", status="connected")

    rc, lines = display_apply.apply_x86("auto")

    assert rc == 0
    assert any("no EDID — forced 1080p60" in line for line in lines)
    assert (dbg_hdmi1 / "edid_override").stat().st_size == 256
    assert (dbg_hdmi1 / "force").read_bytes() == b"on"


def test_apply_x86_auto_includes_dp_connectors(display_apply, tmp_path, monkeypatch):
    """DP outputs get the same treatment as HDMI: connected without EDID → forced."""
    monkeypatch.setenv("DSIGN_DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.setenv("DSIGN_DRM_DEBUGFS", str(tmp_path / "dbg"))

    _, dbg_dp = _make_conn(tmp_path, "card1", "DP-1", status="connected")

    rc, lines = display_apply.apply_x86("auto")

    assert rc == 0
    assert any("card1-DP-1 (no EDID — forced 1080p60)" in line for line in lines)
    assert (dbg_dp / "edid_override").stat().st_size == 256
    assert (dbg_dp / "force").read_bytes() == b"on"


def test_display_state_roundtrip(display_apply, tmp_path, monkeypatch):
    state = tmp_path / "state" / "display-mode.json"
    monkeypatch.setenv("DSIGN_DISPLAY_STATE", str(state))
    assert display_apply._load_state() == ("auto", None)

    display_apply._save_state("4k30", "HDMI-A-2")
    assert display_apply._load_state() == ("4k30", "HDMI-A-2")


def _fake_detect_drop(sys_card: Path, conn_name: str, drop: set[str]) -> None:
    """Simulate hardware re-probe: connectors in `drop` lose HPD, others stay."""
    status = "disconnected" if conn_name in drop else "connected"
    conn = sys_card.parent / f"{sys_card.name}-{conn_name}"
    (conn / "status").write_text(status + "\n")


def test_apply_x86_auto_releases_phantom_second_output(
    display_apply, tmp_path, monkeypatch
):
    """Real panel on DP-1 (live HPD, dead DDC) + phantom HDMI kept alive by an
    earlier force=on: auto must force exactly one output (the live one) and
    release the phantom, otherwise the compositor extends the desktop onto a
    non-existent head and the player renders there instead of the panel."""
    monkeypatch.setenv("DSIGN_DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.setenv("DSIGN_DRM_DEBUGFS", str(tmp_path / "dbg"))

    _, dbg_dp = _make_conn(tmp_path, "card1", "DP-1", status="connected")
    _, dbg_hdmi = _make_conn(tmp_path, "card1", "HDMI-A-1", status="connected")
    (dbg_hdmi / "force").write_bytes(b"on")
    (dbg_hdmi / "edid_override").write_bytes(b"\x01" * 256)
    monkeypatch.setattr(
        display_apply, "_trigger_detect",
        lambda sc, name: _fake_detect_drop(sc, name, {"HDMI-A-1"}),
    )

    rc, lines = display_apply.apply_x86("auto")

    assert rc == 0
    assert (dbg_dp / "edid_override").stat().st_size == 256
    assert (dbg_dp / "force").read_bytes() == b"on"
    assert any("card1-DP-1 (no EDID — forced 1080p60)" in line for line in lines)
    assert (dbg_hdmi / "edid_override").read_bytes() == b"reset"
    assert (dbg_hdmi / "force").read_bytes() == b"unspecified"
    assert any("card1-HDMI-A-1 (phantom released)" in line for line in lines)
    # Exactly one output may be forced.
    assert sum("no EDID — forced" in line for line in lines) == 1


def test_apply_x86_auto_reprobe_prefers_saved_connector(
    display_apply, tmp_path, monkeypatch
):
    """Two live panels without EDID: the previously saved connector wins."""
    monkeypatch.setenv("DSIGN_DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.setenv("DSIGN_DRM_DEBUGFS", str(tmp_path / "dbg"))
    state = tmp_path / "state" / "display-mode.json"
    monkeypatch.setenv("DSIGN_DISPLAY_STATE", str(state))

    _, dbg_dp = _make_conn(tmp_path, "card1", "DP-1", status="connected")
    _, dbg_hdmi = _make_conn(tmp_path, "card1", "HDMI-A-1", status="connected")
    display_apply._save_state("auto", "HDMI-A-1")

    rc, lines = display_apply.apply_x86("auto")

    assert rc == 0
    assert (dbg_hdmi / "force").read_bytes() == b"on"
    assert (dbg_dp / "edid_override").read_bytes() == b"reset"
    assert (dbg_dp / "force").read_bytes() == b"unspecified"


def test_apply_x86_auto_reprobe_falls_back_when_all_drop(
    display_apply, tmp_path, monkeypatch
):
    """Nothing survives the re-probe (panel off or silent): still force one
    output as a last resort so a later hotplug has a mode list to pick from."""
    monkeypatch.setenv("DSIGN_DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.setenv("DSIGN_DRM_DEBUGFS", str(tmp_path / "dbg"))

    _, dbg_hdmi = _make_conn(tmp_path, "card1", "HDMI-A-1", status="connected")
    monkeypatch.setattr(
        display_apply, "_trigger_detect",
        lambda sc, name: _fake_detect_drop(sc, name, {"HDMI-A-1"}),
    )

    rc, lines = display_apply.apply_x86("auto")

    assert rc == 0
    assert (dbg_hdmi / "edid_override").stat().st_size == 256
    assert (dbg_hdmi / "force").read_bytes() == b"on"
    assert any("card1-HDMI-A-1 (no EDID — forced 1080p60)" in line for line in lines)


def test_apply_x86_fixed_preset_releases_stale_phantom(
    display_apply, tmp_path, monkeypatch
):
    """Switching to a fixed mode must not leave a previous auto fallback's
    force=on behind on non-primary outputs."""
    monkeypatch.setenv("DSIGN_DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.setenv("DSIGN_DRM_DEBUGFS", str(tmp_path / "dbg"))

    sys_hdmi1, dbg_hdmi1 = _make_conn(tmp_path, "card1", "HDMI-A-1")
    _, dbg_dp = _make_conn(tmp_path, "card1", "DP-1")
    (sys_hdmi1 / "enabled").write_text("enabled\n")
    (dbg_dp / "force").write_bytes(b"on")
    (dbg_dp / "edid_override").write_bytes(b"\x01" * 256)
    detected: list[str] = []
    monkeypatch.setattr(
        display_apply, "_trigger_detect", lambda sc, name: detected.append(name)
    )

    rc, lines = display_apply.apply_x86("1080p60")

    assert rc == 0
    assert (dbg_hdmi1 / "force").read_bytes() == b"on"
    assert any("card1-HDMI-A-1 (forced)" in line for line in lines)
    assert (dbg_dp / "edid_override").read_bytes() == b"reset"
    assert (dbg_dp / "force").read_bytes() == b"unspecified"
    assert any("card1-DP-1 (phantom released)" in line for line in lines)
    # Released outputs are re-probed so their status doesn't stay stale.
    assert detected == ["DP-1"]


def test_apply_x86_explicit_connector_disables_other_outputs(
    display_apply, tmp_path, monkeypatch
):
    """Picking a port explicitly must drive exactly that output — every other
    output is switched off so the desktop can never extend onto a second head
    (the panel's other input may share a cable with a live EDID)."""
    monkeypatch.setenv("DSIGN_DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.setenv("DSIGN_DRM_DEBUGFS", str(tmp_path / "dbg"))

    _, dbg_dp = _make_conn(tmp_path, "card1", "DP-1", edid_bytes=384, status="connected")
    _, dbg_hdmi = _make_conn(tmp_path, "card1", "HDMI-A-1", status="disconnected")

    rc, lines = display_apply.apply_x86("1080p60", "HDMI-A-1")

    assert rc == 0
    assert (dbg_hdmi / "edid_override").stat().st_size == 256
    assert (dbg_hdmi / "force").read_bytes() == b"on"
    assert any("card1-HDMI-A-1 (forced)" in line for line in lines)
    assert (dbg_dp / "edid_override").read_bytes() == b"reset"
    assert (dbg_dp / "force").read_bytes() == b"off"
    assert any("card1-DP-1 (output disabled)" in line for line in lines)


def test_apply_x86_explicit_connector_auto_without_edid_forces_1080p(
    display_apply, tmp_path, monkeypatch
):
    """Silent panel (no HPD/EDID) on the explicitly chosen port: auto falls
    back to the built-in 1080p60 EDID instead of leaving the port dark."""
    monkeypatch.setenv("DSIGN_DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.setenv("DSIGN_DRM_DEBUGFS", str(tmp_path / "dbg"))

    _, dbg_hdmi = _make_conn(tmp_path, "card1", "HDMI-A-1", status="disconnected")

    rc, lines = display_apply.apply_x86("auto", "HDMI-A-1")

    assert rc == 0
    assert (dbg_hdmi / "edid_override").stat().st_size == 256
    assert (dbg_hdmi / "force").read_bytes() == b"on"
    assert any("card1-HDMI-A-1 (no EDID — forced 1080p60)" in line for line in lines)


def test_apply_x86_explicit_connector_auto_with_edid_goes_native(
    display_apply, tmp_path, monkeypatch
):
    monkeypatch.setenv("DSIGN_DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.setenv("DSIGN_DRM_DEBUGFS", str(tmp_path / "dbg"))

    _, dbg_dp = _make_conn(tmp_path, "card1", "DP-1", edid_bytes=384, status="connected")

    rc, lines = display_apply.apply_x86("auto", "DP-1")

    assert rc == 0
    assert (dbg_dp / "edid_override").read_bytes() == b"reset"
    assert (dbg_dp / "force").read_bytes() == b"unspecified"
    assert any("card1-DP-1" in line for line in lines)


def test_apply_x86_unknown_connector_raises(display_apply, tmp_path, monkeypatch):
    monkeypatch.setenv("DSIGN_DRM_SYSFS", str(tmp_path / "sys"))
    monkeypatch.setenv("DSIGN_DRM_DEBUGFS", str(tmp_path / "dbg"))

    _make_conn(tmp_path, "card1", "HDMI-A-1")

    with pytest.raises(RuntimeError):
        display_apply.apply_x86("1080p60", "HDMI-A-9")
