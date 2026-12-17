"""Static checks for the DSign Ubuntu Server ISO builder and chroot install path."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]


def test_autoinstall_template_renders_valid_cloud_config():
    template = (_ROOT / "iso" / "user-data.template").read_text(encoding="utf-8")
    rendered = (
        template.replace("__LOCALE__", "ru_RU.UTF-8")
        .replace("__TIMEZONE__", "Europe/Moscow")
        .replace("__HOSTNAME__", "dsign")
        .replace("__OS_USER__", "dsign-admin")
        .replace("__ADMIN_PASSWORD_HASH__", "$6$rounds=4096$salt$hash")
        .replace("__ADMIN_PLAIN_PASSWORD__", "admin")
        .replace("__STORAGE_SECTION__", "")
        .replace("__NETWORK_SECTION__", "")
        .replace("__OFFLINE_ENV__", "")
    )
    assert "__" not in rendered
    assert rendered.startswith("#cloud-config")
    doc = yaml.safe_load(rendered)
    auto = doc["autoinstall"]
    assert auto["version"] == 1
    assert auto["identity"]["username"] == "dsign-admin"
    assert auto["identity"]["username"] not in {"admin", "root", "ubuntu", "dsign"}
    assert auto["ssh"]["install-server"] is True
    assert "network-manager" in auto["packages"]
    cmds = "\n".join(auto["late-commands"])
    assert "cp -a /cdrom/dsign /target/opt/dsign" in cmds
    assert "curtin in-target" in cmds
    assert "DSIGN_ADMIN_PASSWORD_FILE=/etc/dsign/.initial-admin-pw" in cmds


def test_iso_builder_script_contract():
    script = (_ROOT / "iso" / "build-iso.sh").read_text(encoding="utf-8")
    assert "SHA256SUMS" in script
    assert "report_el_torito as_mkisofs" in script
    assert r"autoinstall ds=nocloud\\;s=/cdrom/autoinstall/" in script
    assert "dsign-iso-cache" in script
    assert 'OS_USER="dsign-admin"' in script
    assert "is reserved by Ubuntu Subiquity" in script
    assert (_ROOT / "iso" / "meta-data").is_file()
    assert (_ROOT / "iso" / "README.md").is_file()


def test_install_sh_is_chroot_safe():
    text = (_ROOT / "install.sh").read_text(encoding="utf-8")
    assert 'if [ ! -d /run/systemd/system ]; then' in text
    assert 'install -d -m 0755 /var/lib/systemd/linger' in text
    assert 'if [ "$IN_CHROOT" -eq 0 ]; then' in text
    assert "DSIGN_LOCAL_DEBS" in text
    assert "DSIGN_ADMIN_PASSWORD_FILE" in text

    netplan = (_ROOT / "scripts" / "dsign-netplan-to-nm").read_text(encoding="utf-8")
    assert "Chroot detected: netplan configured for NetworkManager" in netplan


@pytest.mark.skipif(not Path("/bin/bash").exists(), reason="bash required")
def test_build_iso_bash_syntax():
    import subprocess

    proc = subprocess.run(
        ["/bin/bash", "-n", str(_ROOT / "iso" / "build-iso.sh")],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
