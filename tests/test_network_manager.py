"""Unit tests for NetworkManager helpers (dsign.services.network_manager)."""

from __future__ import annotations

import pytest

from dsign.services import network_manager as nm


def test_split_terse_line_unescapes_colons_and_backslashes():
    assert nm.split_terse_line(r"yes:My\:WiFi:85:WPA2") == ["yes", "My:WiFi", "85", "WPA2"]
    assert nm.split_terse_line(r"no:C\\orp:40:open") == ["no", r"C\orp", "40", "open"]


def test_validate_ipv4_dhcp_and_manual_netmask():
    assert nm.validate_ipv4_settings("dhcp") == {"method": "auto"}
    cfg = nm.validate_ipv4_settings(
        "manual",
        address="192.168.10.50",
        prefix="255.255.255.0",
        gateway="192.168.10.1",
        dns="1.1.1.1, 8.8.8.8",
    )
    assert cfg == {
        "method": "manual",
        "address": "192.168.10.50",
        "prefix": 24,
        "gateway": "192.168.10.1",
        "dns": ["1.1.1.1", "8.8.8.8"],
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"address": "999.1.1.1", "prefix": "24"},
        {"address": "10.0.0.5", "prefix": "33"},
        {"address": "10.0.0.5", "prefix": "24", "gateway": "bad-gw"},
        {"address": "10.0.0.5", "prefix": "24", "dns": "1.1.1.1,not-an-ip"},
    ],
)
def test_validate_ipv4_rejects_invalid_values(kwargs):
    with pytest.raises(ValueError):
        nm.validate_ipv4_settings("manual", **kwargs)


def test_connect_hidden_wifi_with_static_ip(monkeypatch):
    calls = []

    def fake_run(args, timeout_sec=20):
        calls.append(args)
        if args[:2] == ["device", "wifi"]:
            return True, "Device activated", ""
        if args[:3] == ["-t", "-f", "GENERAL.CONNECTION"]:
            return True, "GENERAL.CONNECTION:HiddenNet", ""
        return True, "", ""

    monkeypatch.setattr(nm, "run_nmcli", fake_run)
    monkeypatch.setattr(nm, "get_wifi_device", lambda: {"device": "wlp0s20f3"})

    ok, _msg = nm.connect_wifi(
        ssid="HiddenNet",
        password="secret123",
        hidden=True,
        ipv4={"method": "manual", "address": "10.0.2.60", "prefix": 24, "gateway": "10.0.2.1", "dns": ["1.1.1.1"]},
    )
    assert ok is True
    connect_cmd = calls[0]
    assert connect_cmd[:3] == ["device", "wifi", "connect"]
    assert "hidden" in connect_cmd and connect_cmd[connect_cmd.index("hidden") + 1] == "yes"
    assert "ifname" in connect_cmd and "wlp0s20f3" in connect_cmd
    mod_cmd = next(c for c in calls if c[:2] == ["connection", "modify"])
    assert "ipv4.method" in mod_cmd and "manual" in mod_cmd
    assert "10.0.2.60/24" in mod_cmd
    assert calls[-1][:2] == ["connection", "up"]


def test_connect_wifi_rejects_short_password_without_nmcli(monkeypatch):
    monkeypatch.setattr(nm, "run_nmcli", lambda *a, **k: pytest.fail("nmcli must not be called"))
    ok, msg = nm.connect_wifi(ssid="Net", password="123")
    assert ok is False
    assert "8" in msg


def test_find_connection_prefers_active_profile_over_ssid(monkeypatch):
    def fake_run(args, timeout_sec=20):
        if args[:3] == ["-t", "-f", "GENERAL.CONNECTION"]:
            return True, "GENERAL.CONNECTION:netplan-wlp0s20f3-Guest WiFi", ""
        return True, "", ""

    monkeypatch.setattr(nm, "run_nmcli", fake_run)
    assert nm._find_connection_for_device("wlp0s20f3", "Guest WiFi") == "netplan-wlp0s20f3-Guest WiFi"


def test_connection_wifi_ssid_unescapes_colon(monkeypatch):
    monkeypatch.setattr(
        nm,
        "run_nmcli",
        lambda args, timeout_sec=20: (True, r"802-11-wireless.ssid:Guest\:WiFi", ""),
    )
    assert nm._connection_wifi_ssid("netplan-profile") == "Guest:WiFi"


def test_set_netplan_renderer_networkmanager_subiquity_yaml():
    import yaml

    subiquity_yaml = """# This is the network config written by 'subiquity'
network:
  ethernets:
    enp0s31f6:
      match:
        macaddress: 98:ee:cb:eb:57:14
      set-name: enp0s31f6
  version: 2
  wifis:
    wlp0s20f3:
      access-points:
        Guest WiFi: {}
      dhcp4: true
"""
    updated = nm.set_netplan_renderer_networkmanager(subiquity_yaml)
    parsed = yaml.safe_load(updated)
    assert parsed["network"]["renderer"] == "NetworkManager"
    assert parsed["network"]["wifis"]["wlp0s20f3"]["dhcp4"] is True
    assert "optional" not in parsed["network"]["wifis"]["wlp0s20f3"]
    assert parsed["network"]["ethernets"]["enp0s31f6"]["optional"] is True
    assert "# This is the network config written by 'subiquity'" in updated
    # Idempotent
    assert nm.set_netplan_renderer_networkmanager(updated) == updated

    networkd_yaml = subiquity_yaml.replace("network:\n", "network:\n  renderer: networkd\n", 1)
    switched = nm.set_netplan_renderer_networkmanager(networkd_yaml)
    assert switched.count("renderer:") == 1
    assert yaml.safe_load(switched)["network"]["renderer"] == "NetworkManager"


def test_configure_ethernet_creates_profile_when_missing(monkeypatch):
    calls = []

    def fake_run(args, timeout_sec=20):
        calls.append(args)
        if args[:3] == ["-t", "-f", "GENERAL.CONNECTION"]:
            return True, "GENERAL.CONNECTION:--", ""
        return True, "", ""

    monkeypatch.setattr(nm, "run_nmcli", fake_run)
    monkeypatch.setattr(nm, "get_ethernet_device", lambda: {"device": "enp0s31f6"})

    ok, _ = nm.configure_interface_ipv4("ethernet", "manual", "10.0.2.70", "24", "10.0.2.1", "9.9.9.9")
    assert ok is True
    assert any(c[:2] == ["connection", "add"] and "DSign LAN" in c for c in calls)


def test_connect_wifi_active_network_without_password_only_updates_ipv4(monkeypatch):
    calls = []

    def fake_run(args, timeout_sec=20):
        calls.append(args)
        if args[:3] == ["-t", "-f", "GENERAL.CONNECTION"]:
            return True, "GENERAL.CONNECTION:Stream", ""
        return True, "", ""

    monkeypatch.setattr(nm, "run_nmcli", fake_run)
    ok, _ = nm.connect_wifi(
        "Stream",
        password="",
        device="wlp0s20f3",
        ipv4={
            "method": "manual",
            "address": "172.16.0.120",
            "prefix": "21",
            "gateway": "172.16.0.1",
            "dns": "172.16.0.12, 172.16.0.100",
        },
    )
    assert ok is True
    assert not any(c[:3] == ["device", "wifi", "connect"] for c in calls)
    modify = next(c for c in calls if c[:3] == ["connection", "modify", "Stream"])
    assert "manual" in modify
    assert "172.16.0.120/21" in modify
    assert ["connection", "up", "Stream"] in calls


def test_connect_wifi_saved_profile_without_password_uses_connection_up(monkeypatch):
    calls = []

    def fake_run(args, timeout_sec=20):
        calls.append(args)
        if args[:3] == ["-t", "-f", "GENERAL.CONNECTION"]:
            return True, "GENERAL.CONNECTION:--", ""
        if args[:3] == ["-t", "-f", "NAME,TYPE"]:
            return True, "Stream:802-11-wireless", ""
        return True, "", ""

    monkeypatch.setattr(nm, "run_nmcli", fake_run)
    ok, _ = nm.connect_wifi("Stream", password=None, device="wlp0s20f3")
    assert ok is True
    assert not any(c[:3] == ["device", "wifi", "connect"] for c in calls)
    assert ["connection", "up", "Stream", "ifname", "wlp0s20f3"] in calls


def test_connect_wifi_new_secured_network_without_password_prompts_for_password(monkeypatch):
    def fake_run(args, timeout_sec=20):
        if args[:3] == ["-t", "-f", "GENERAL.CONNECTION"]:
            return True, "GENERAL.CONNECTION:--", ""
        if args[:3] == ["-t", "-f", "NAME,TYPE"]:
            return True, "", ""
        if args[:3] == ["device", "wifi", "connect"]:
            return False, "", "802-11-wireless-security.key-mgmt: property is missing"
        return True, "", ""

    monkeypatch.setattr(nm, "run_nmcli", fake_run)
    ok, msg = nm.connect_wifi("NewSecured", password="", device="wlp0s20f3")
    assert ok is False
    assert "введите пароль" in msg.lower()


def test_apply_ipv4_retries_when_netplan_restores_stale_config(monkeypatch):
    monkeypatch.setattr(nm.time, "sleep", lambda _s: None)
    calls = []
    reads = {"n": 0}

    def fake_run(args, timeout_sec=20):
        calls.append(args)
        if args[:3] == ["-t", "-f", "ipv4.method,ipv4.addresses,ipv4.gateway,ipv4.dns"]:
            reads["n"] += 1
            if reads["n"] == 1:
                return True, "ipv4.method:manual\nipv4.addresses:172.16.0.12/21", ""
            return True, "ipv4.method:auto\nipv4.addresses:--", ""
        return True, "", ""

    monkeypatch.setattr(nm, "run_nmcli", fake_run)
    ok, msg = nm._apply_ipv4_to_connection("Stream", {"method": "auto"})
    assert ok is True, msg
    modifies = [c for c in calls if c[:3] == ["connection", "modify", "Stream"]]
    assert len(modifies) == 2
    assert calls[-1] == ["connection", "up", "Stream"]


def _write_netplan_keyfile(run_dir, uuid_str: str, name: str = "netplan-wlp0s20f3-Stream", ssid: str = "Stream"):
    run_dir.mkdir(exist_ok=True)
    (run_dir / f"netplan-{name}.nmconnection").write_text(
        f"[connection]\nid={name}\ntype=wifi\nuuid={uuid_str}\ninterface-name=wlp0s20f3\n\n[wifi]\nssid={ssid}\n",
        encoding="utf-8",
    )


def test_netplan_dedup_removes_installer_duplicate_and_keeps_nm_owner(monkeypatch, tmp_path):
    import yaml

    run_dir = tmp_path / "run"
    netplan_dir = tmp_path / "netplan"
    netplan_dir.mkdir()
    old_uuid = "cd81ee54-e316-3c82-9542-89b60bdb3a99"
    _write_netplan_keyfile(run_dir, old_uuid)

    (netplan_dir / "00-installer-config.yaml").write_text(
        "# This is the network config written by 'subiquity'\n"
        "network:\n"
        "  renderer: NetworkManager\n"
        "  ethernets:\n"
        "    enp0s31f6:\n"
        "      dhcp4: true\n"
        "  version: 2\n"
        "  wifis:\n"
        "    wlp0s20f3:\n"
        "      dhcp4: true\n"
        "      access-points:\n"
        "        Stream:\n"
        "          password: '123456789'\n",
        encoding="utf-8",
    )
    nm_yaml = (
        "network:\n"
        "  version: 2\n"
        "  wifis:\n"
        f"    NM-{old_uuid}:\n"
        "      renderer: NetworkManager\n"
        "      match:\n"
        "        name: wlp0s20f3\n"
        "      access-points:\n"
        "        Stream:\n"
        "          networkmanager:\n"
        f"            uuid: {old_uuid}\n"
        "            name: netplan-wlp0s20f3-Stream\n"
    )
    (netplan_dir / f"90-NM-{old_uuid}.yaml").write_text(nm_yaml, encoding="utf-8")

    monkeypatch.setenv("DSIGN_NM_RUN_DIR", str(run_dir))
    monkeypatch.setenv("DSIGN_NETPLAN_DIR", str(netplan_dir))
    monkeypatch.setattr(
        nm,
        "run_nmcli",
        lambda args, timeout_sec=20: (True, f"connection.uuid:{old_uuid}", "")
        if args[:4] == ["-t", "-f", "connection.uuid", "connection"]
        else (True, "", ""),
    )

    backups = nm._netplan_dedup_connection("netplan-wlp0s20f3-Stream")
    assert [p.name for p, _ in backups] == ["00-installer-config.yaml"]
    installer_path = netplan_dir / "00-installer-config.yaml"
    assert (netplan_dir / "00-installer-config.yaml.dsign-bak").exists()
    installer = yaml.safe_load(installer_path.read_text(encoding="utf-8"))
    assert "wifis" not in installer["network"]
    assert installer["network"]["ethernets"]["enp0s31f6"]["dhcp4"] is True
    assert "# This is the network config written by 'subiquity'" in installer_path.read_text(encoding="utf-8")
    assert (netplan_dir / f"90-NM-{old_uuid}.yaml").read_text(encoding="utf-8") == nm_yaml


def test_netplan_dedup_single_nm_owner_is_noop(monkeypatch, tmp_path):
    run_dir = tmp_path / "run"
    netplan_dir = tmp_path / "netplan"
    netplan_dir.mkdir()
    old_uuid = "cd81ee54-e316-3c82-9542-89b60bdb3a99"
    _write_netplan_keyfile(run_dir, old_uuid, name="Stream")

    installer_yaml = "network:\n  wifis:\n    wlp0s20f3:\n      access-points:\n        Guest WiFi: {}\n"
    nm_yaml = (
        "network:\n"
        "  wifis:\n"
        f"    NM-{old_uuid}:\n"
        "      match: {name: wlp0s20f3}\n"
        "      networkmanager: {uuid: " + old_uuid + ", name: Stream}\n"
        "      access-points:\n"
        "        Stream: {}\n"
    )
    (netplan_dir / "00-installer-config.yaml").write_text(installer_yaml, encoding="utf-8")
    (netplan_dir / f"90-NM-{old_uuid}.yaml").write_text(nm_yaml, encoding="utf-8")

    monkeypatch.setenv("DSIGN_NM_RUN_DIR", str(run_dir))
    monkeypatch.setenv("DSIGN_NETPLAN_DIR", str(netplan_dir))
    monkeypatch.setattr(
        nm,
        "run_nmcli",
        lambda args, timeout_sec=20: (True, f"connection.uuid:{old_uuid}", ""),
    )

    assert nm._netplan_dedup_connection("Stream") == []
    assert (netplan_dir / "00-installer-config.yaml").read_text(encoding="utf-8") == installer_yaml
    assert not (netplan_dir / "00-installer-config.yaml.dsign-bak").exists()


def test_apply_ipv4_restores_netplan_backup_when_modify_fails(monkeypatch, tmp_path):
    run_dir = tmp_path / "run"
    netplan_dir = tmp_path / "netplan"
    netplan_dir.mkdir()
    old_uuid = "11111111-2222-3333-4444-555555555555"
    _write_netplan_keyfile(run_dir, old_uuid)
    original_yaml = (
        "network:\n"
        "  renderer: NetworkManager\n"
        "  wifis:\n"
        "    wlp0s20f3:\n"
        "      dhcp4: true\n"
        "      access-points:\n"
        "        Stream:\n"
        "          password: '123456789'\n"
    )
    (netplan_dir / "00-installer-config.yaml").write_text(original_yaml, encoding="utf-8")

    monkeypatch.setenv("DSIGN_NM_RUN_DIR", str(run_dir))
    monkeypatch.setenv("DSIGN_NETPLAN_DIR", str(netplan_dir))
    monkeypatch.setattr(nm.time, "sleep", lambda _s: None)

    def fake_run(args, timeout_sec=20):
        if args[:4] == ["-t", "-f", "connection.uuid", "connection"]:
            return True, f"connection.uuid:{old_uuid}", ""
        if args[:2] == ["connection", "modify"]:
            return False, "", "netplan-dbus failed"
        return True, "", ""

    monkeypatch.setattr(nm, "run_nmcli", fake_run)
    ok, _msg = nm._apply_ipv4_to_connection(
        "netplan-wlp0s20f3-Stream",
        {"method": "manual", "address": "172.16.0.170", "prefix": 21, "gateway": "172.16.0.1", "dns": []},
    )
    assert ok is False
    assert (netplan_dir / "00-installer-config.yaml").read_text(encoding="utf-8") == original_yaml


def test_apply_ipv4_succeeds_after_dedup(monkeypatch, tmp_path):
    run_dir = tmp_path / "run"
    netplan_dir = tmp_path / "netplan"
    netplan_dir.mkdir()
    old_uuid = "11111111-2222-3333-4444-555555555555"
    _write_netplan_keyfile(run_dir, old_uuid)
    (netplan_dir / "00-installer-config.yaml").write_text(
        "network:\n  wifis:\n    wlp0s20f3:\n      access-points:\n        Stream: {}\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("DSIGN_NM_RUN_DIR", str(run_dir))
    monkeypatch.setenv("DSIGN_NETPLAN_DIR", str(netplan_dir))
    monkeypatch.setattr(nm.time, "sleep", lambda _s: None)

    calls = []

    def fake_run(args, timeout_sec=20):
        calls.append(args)
        if args[:4] == ["-t", "-f", "connection.uuid", "connection"]:
            return True, f"connection.uuid:{old_uuid}", ""
        if args[:3] == ["-t", "-f", "ipv4.method,ipv4.addresses,ipv4.gateway,ipv4.dns"]:
            return True, "ipv4.method:manual\nipv4.addresses:172.16.0.170/21", ""
        return True, "", ""

    monkeypatch.setattr(nm, "run_nmcli", fake_run)
    ok, msg = nm._apply_ipv4_to_connection(
        "netplan-wlp0s20f3-Stream",
        {"method": "manual", "address": "172.16.0.170", "prefix": 21, "gateway": "172.16.0.1", "dns": ["172.16.0.12"]},
    )
    assert ok is True, msg
    assert not any(c[:2] == ["connection", "add"] for c in calls)
    assert any(c[:3] == ["connection", "modify", "netplan-wlp0s20f3-Stream"] for c in calls)
    assert ["connection", "up", "netplan-wlp0s20f3-Stream"] in calls
