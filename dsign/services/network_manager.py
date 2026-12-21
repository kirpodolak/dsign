"""NetworkManager (nmcli) helpers shared by the web API and the on-display network setup UI."""

from __future__ import annotations

import configparser
import ipaddress
import os
import re
import shutil
import socket
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

IP_ADDR_TIMEOUT_SEC = 4.0
NMCLI_TIMEOUT_SEC = 20.0


def is_available() -> bool:
    return shutil.which("nmcli") is not None


def run_nmcli(args: List[str], timeout_sec: int = NMCLI_TIMEOUT_SEC) -> Tuple[bool, str, str]:
    if not is_available():
        return False, "", "nmcli is not available"
    try:
        result = subprocess.run(
            ["nmcli", *args],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        return (
            result.returncode == 0,
            (result.stdout or "").strip(),
            (result.stderr or "").strip(),
        )
    except subprocess.TimeoutExpired:
        return False, "", "nmcli command timed out"
    except Exception as exc:
        return False, "", str(exc)


def split_terse_line(line: str) -> List[str]:
    r"""Split nmcli -t output on ':' honoring escaped '\:' and '\\'."""
    parts: List[str] = []
    current: List[str] = []
    escaped = False
    for ch in line:
        if escaped:
            current.append(ch)
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == ":":
            parts.append("".join(current))
            current = []
            continue
        current.append(ch)
    parts.append("".join(current))
    return parts


def list_devices() -> List[Dict[str, str]]:
    ok, out, _ = run_nmcli(["-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"])
    if not ok and not out:
        return []
    devices: List[Dict[str, str]] = []
    for raw in out.splitlines():
        if not raw.strip():
            continue
        parts = split_terse_line(raw.strip())
        while len(parts) < 4:
            parts.append("")
        device, dev_type, state, connection = (p.strip() for p in parts[:4])
        if dev_type not in ("wifi", "ethernet"):
            continue
        devices.append(
            {
                "device": device,
                "type": dev_type,
                "state": state,
                "connection": "" if connection in ("--", "N/A") else connection,
            }
        )
    return devices


def get_wifi_device() -> Optional[Dict[str, str]]:
    for dev in list_devices():
        if dev["type"] == "wifi":
            return dev
    return None


def get_ethernet_device() -> Optional[Dict[str, str]]:
    for dev in list_devices():
        if dev["type"] == "ethernet":
            return dev
    return None


def get_ipv4_addresses() -> List[Dict[str, Any]]:
    if not shutil.which("ip"):
        return []
    try:
        out = subprocess.check_output(
            ["ip", "-4", "-o", "addr", "show", "scope", "global"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=IP_ADDR_TIMEOUT_SEC,
        )
    except Exception:
        return []

    addresses: List[Dict[str, Any]] = []
    for line in out.splitlines():
        match = re.match(r"^\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)/(\d+)", line.strip())
        if not match:
            continue
        iface, ip_addr, prefix = match.groups()
        addresses.append({"interface": iface, "ip": ip_addr, "prefix": int(prefix)})
    return addresses


def get_default_gateway() -> Optional[str]:
    if not shutil.which("ip"):
        return None
    try:
        out = subprocess.check_output(
            ["ip", "-4", "route", "show", "default"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=IP_ADDR_TIMEOUT_SEC,
        )
    except Exception:
        return None
    for line in out.splitlines():
        parts = line.split()
        if "via" in parts:
            idx = parts.index("via")
            if idx + 1 < len(parts):
                return parts[idx + 1]
    return None


def get_dns_servers() -> List[str]:
    servers: List[str] = []
    try:
        for line in Path("/etc/resolv.conf").read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "nameserver" and not parts[1].startswith("127."):
                if parts[1] not in servers:
                    servers.append(parts[1])
    except OSError:
        pass
    if servers or not shutil.which("resolvectl"):
        return servers
    try:
        out = subprocess.check_output(
            ["resolvectl", "dns"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=IP_ADDR_TIMEOUT_SEC,
        )
        for token in out.split():
            try:
                ip_obj = ipaddress.ip_address(token)
                if not ip_obj.is_loopback and token not in servers:
                    servers.append(token)
            except ValueError:
                continue
    except Exception:
        pass
    return servers


def has_internet(timeout_sec: float = 1.5) -> bool:
    for host, port in (("1.1.1.1", 53), ("8.8.8.8", 53), ("9.9.9.9", 53)):
        try:
            with socket.create_connection((host, port), timeout=timeout_sec):
                return True
        except OSError:
            continue
    return False


def _connection_ipv4_config(conn_name: str) -> Dict[str, Any]:
    if not conn_name:
        return {}
    ok, out, _ = run_nmcli(
        ["-t", "-f", "ipv4.method,ipv4.addresses,ipv4.gateway,ipv4.dns", "connection", "show", conn_name],
        timeout_sec=8,
    )
    if not ok:
        return {}
    cfg: Dict[str, Any] = {}
    for line in out.splitlines():
        parts = split_terse_line(line)
        if len(parts) < 2:
            continue
        key, val = parts[0], ":".join(parts[1:])
        if key == "ipv4.method":
            cfg["method"] = val or "auto"
        elif key == "ipv4.addresses":
            cfg["addresses"] = [] if val in ("", "--") else val.split(", ")
        elif key == "ipv4.gateway":
            cfg["gateway"] = "" if val in ("", "--") else val
        elif key == "ipv4.dns":
            cfg["dns"] = [] if val in ("", "--") else val.split(", ")
    return cfg


def _connection_wifi_ssid(conn_name: str) -> str:
    if not conn_name:
        return ""
    ok, out, _ = run_nmcli(
        ["-t", "-f", "802-11-wireless.ssid", "connection", "show", conn_name],
        timeout_sec=8,
    )
    if not ok or not out:
        return ""
    parts = split_terse_line(out.splitlines()[0])
    val = ":".join(parts[1:]).strip() if len(parts) >= 2 else ""
    return "" if val in ("", "--") else val


def get_status() -> Dict[str, Any]:
    devices = list_devices()
    addresses = get_ipv4_addresses()
    primary = addresses[0] if addresses else None
    gateway = get_default_gateway()
    dns = get_dns_servers()
    for dev in devices:
        addr = next((a for a in addresses if a["interface"] == dev["device"]), None)
        dev["ip"] = addr["ip"] if addr else None
        dev["prefix"] = addr["prefix"] if addr else None
        dev["gateway"] = gateway if addr else None
        dev["dns"] = dns if addr else []
        dev["ipv4"] = _connection_ipv4_config(dev["connection"]) if dev["connection"] else {}
        dev["carrier"] = True
        if dev["type"] == "ethernet":
            dev["carrier"] = _ethernet_has_carrier(dev["device"])
        elif dev["type"] == "wifi":
            dev["ssid"] = _connection_wifi_ssid(dev["connection"]) or dev["connection"]
    wifi = next((d for d in devices if d["type"] == "wifi"), None)
    eth = next((d for d in devices if d["type"] == "ethernet"), None)
    online = has_internet() if primary else False
    unmanaged = [d["device"] for d in devices if d["state"] == "unmanaged"]
    return {
        "nmcli_available": is_available(),
        "online": online,
        "has_ip": bool(primary),
        "primary_ip": primary["ip"] if primary else None,
        "primary_interface": primary["interface"] if primary else None,
        "gateway": gateway,
        "dns": dns,
        "wifi": wifi,
        "ethernet": eth,
        "devices": devices,
        "unmanaged_devices": unmanaged,
        "needs_nm_migration": bool(unmanaged) and bool(list(Path("/etc/netplan").glob("*.yaml"))),
        "hostname": socket.gethostname(),
    }


def _ethernet_has_carrier(device: str) -> bool:
    try:
        operstate = Path(f"/sys/class/net/{device}/operstate").read_text(encoding="utf-8").strip()
        return operstate in ("up", "unknown")
    except OSError:
        return False


def scan_wifi() -> List[Dict[str, Any]]:
    ok, out, err = run_nmcli(
        ["-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", "auto"],
        timeout_sec=25,
    )
    if not ok and not out:
        raise RuntimeError(err or "Failed to scan Wi-Fi networks")

    dedup: Dict[str, Dict[str, Any]] = {}
    for raw in out.splitlines():
        if not raw.strip():
            continue
        parts = split_terse_line(raw.strip())
        while len(parts) < 4:
            parts.append("")
        in_use_raw, ssid_raw, signal_raw, security_raw = parts[:4]
        ssid = ssid_raw.strip()
        if not ssid:
            continue
        try:
            signal = int(signal_raw)
        except (TypeError, ValueError):
            signal = 0
        security = security_raw.strip()
        if security in ("", "--"):
            security = "open"
        candidate = {
            "ssid": ssid,
            "signal": max(0, min(100, signal)),
            "security": security,
            "in_use": in_use_raw.strip() == "*",
        }
        existing = dedup.get(ssid)
        if (
            existing is None
            or (candidate["in_use"] and not existing["in_use"])
            or candidate["signal"] > existing["signal"]
        ):
            dedup[ssid] = candidate

    networks = list(dedup.values())
    networks.sort(key=lambda item: (not item["in_use"], -item["signal"], item["ssid"].lower()))
    return networks


def validate_ipv4_settings(
    method: str,
    address: Optional[str] = None,
    prefix: Optional[Any] = None,
    gateway: Optional[str] = None,
    dns: Optional[Any] = None,
) -> Dict[str, Any]:
    method_norm = str(method or "auto").strip().lower()
    if method_norm in ("dhcp", "auto"):
        return {"method": "auto"}
    if method_norm not in ("manual", "static"):
        raise ValueError("method must be dhcp or manual")
    if not address:
        raise ValueError("IP address is required for manual configuration")
    try:
        ip_obj = ipaddress.IPv4Address(str(address).strip())
    except ValueError as exc:
        raise ValueError(f"Invalid IPv4 address: {address}") from exc

    prefix_val: Optional[int] = None
    if prefix is not None and str(prefix).strip() != "":
        raw_prefix = str(prefix).strip().lstrip("/")
        if "." in raw_prefix:
            try:
                prefix_val = ipaddress.IPv4Network(f"0.0.0.0/{raw_prefix}").prefixlen
            except ValueError as exc:
                raise ValueError(f"Invalid netmask: {prefix}") from exc
        else:
            try:
                prefix_val = int(raw_prefix)
            except ValueError as exc:
                raise ValueError(f"Invalid prefix: {prefix}") from exc
            if prefix_val < 1 or prefix_val > 32:
                raise ValueError("Prefix must be between 1 and 32")
    else:
        prefix_val = 24

    gw_val = ""
    if gateway and str(gateway).strip():
        try:
            gw_val = str(ipaddress.IPv4Address(str(gateway).strip()))
        except ValueError as exc:
            raise ValueError(f"Invalid gateway: {gateway}") from exc

    dns_list: List[str] = []
    if dns:
        raw_items = dns.split(",") if isinstance(dns, str) else list(dns)
        for item in raw_items:
            text = str(item).strip()
            if not text:
                continue
            try:
                dns_list.append(str(ipaddress.IPv4Address(text)))
            except ValueError as exc:
                raise ValueError(f"Invalid DNS server: {text}") from exc

    return {
        "method": "manual",
        "address": str(ip_obj),
        "prefix": prefix_val,
        "gateway": gw_val,
        "dns": dns_list,
    }


def _find_connection_for_device(device: str, preferred: str = "") -> Optional[str]:
    ok, out, _ = run_nmcli(["-t", "-f", "GENERAL.CONNECTION", "device", "show", device], timeout_sec=8)
    if ok and out:
        val = split_terse_line(out.splitlines()[0])
        if len(val) >= 2 and val[1] not in ("", "--"):
            return val[1]
    return preferred or None


def _find_netplan_keyfile(conn_name: str) -> Optional[Path]:
    if not conn_name:
        return None
    ok, out, _ = run_nmcli(
        ["-t", "-f", "connection.uuid", "connection", "show", conn_name],
        timeout_sec=8,
    )
    conn_uuid = ""
    if ok and out:
        parts = split_terse_line(out.splitlines()[0])
        if len(parts) >= 2:
            conn_uuid = parts[1].strip()

    run_dir = Path(os.environ.get("DSIGN_NM_RUN_DIR", "/run/NetworkManager/system-connections"))
    if not run_dir.is_dir():
        return None
    for kf in sorted(run_dir.glob("netplan-*.nmconnection")):
        if conn_uuid and conn_uuid in kf.name:
            return kf
        if conn_uuid and os.access(kf, os.R_OK):
            try:
                for line in kf.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.strip() == f"uuid={conn_uuid}":
                        return kf
            except OSError:
                continue
        if kf.name == f"netplan-{conn_name}.nmconnection":
            return kf
    return None


def _unique_connection_name(preferred: str, current_name: str) -> str:
    ok, out, _ = run_nmcli(["-t", "-f", "NAME", "connection", "show"], timeout_sec=8)
    existing = set()
    if ok and out:
        for line in out.splitlines():
            parts = split_terse_line(line)
            if parts and parts[0] and parts[0] != current_name:
                existing.add(parts[0])
    if preferred not in existing:
        return preferred
    for idx in range(1, 20):
        candidate = f"{preferred}-dsign" if idx == 1 else f"{preferred}-dsign-{idx}"
        if candidate not in existing:
            return candidate
    return f"{preferred}-{uuid.uuid4().hex[:6]}"


def _strip_netplan_connection(
    conn_name: str,
    old_uuid: str,
    conn_type: str,
    ifname: str,
    ssid: str,
) -> None:
    import yaml

    netplan_dir = Path(os.environ.get("DSIGN_NETPLAN_DIR", "/etc/netplan"))
    if not netplan_dir.is_dir():
        return
    changed_any = False
    for yaml_path in sorted(netplan_dir.glob("*.yaml")):
        try:
            raw = yaml_path.read_text(encoding="utf-8")
            data = yaml.safe_load(raw) or {}
        except (OSError, ValueError):
            continue
        net = data.get("network")
        if not isinstance(net, dict):
            continue
        changed = False
        if conn_type == "wifi" and ssid:
            wifis = net.get("wifis")
            if isinstance(wifis, dict):
                for dev_name in list(wifis.keys()):
                    dev_cfg = wifis[dev_name]
                    if not isinstance(dev_cfg, dict):
                        continue
                    aps = dev_cfg.get("access-points")
                    if not isinstance(aps, dict):
                        continue
                    for ap_name in list(aps.keys()):
                        ap_cfg = aps[ap_name] if isinstance(aps[ap_name], dict) else {}
                        nm_meta = ap_cfg.get("networkmanager") or {}
                        meta_uuid = str(nm_meta.get("uuid") or "")
                        meta_name = str(nm_meta.get("name") or "")
                        if (
                            ap_name == ssid
                            or (old_uuid and meta_uuid == old_uuid)
                            or (meta_name and meta_name == conn_name)
                        ):
                            del aps[ap_name]
                            changed = True
                    if not aps:
                        dev_cfg.pop("access-points", None)
                        if not ifname or dev_name == ifname:
                            wifis.pop(dev_name, None)
                            changed = True
                if not wifis:
                    net.pop("wifis", None)
        elif conn_type == "ethernet" and ifname:
            eths = net.get("ethernets")
            if isinstance(eths, dict) and ifname in eths:
                eth_cfg = eths[ifname] if isinstance(eths[ifname], dict) else {}
                nm_meta = eth_cfg.get("networkmanager") or {}
                meta_uuid = str(nm_meta.get("uuid") or "")
                meta_name = str(nm_meta.get("name") or "")
                if (
                    (old_uuid and meta_uuid == old_uuid)
                    or (meta_name and meta_name == conn_name)
                    or conn_name == f"netplan-{ifname}"
                ):
                    eths.pop(ifname, None)
                    changed = True
            if isinstance(eths, dict) and not eths:
                net.pop("ethernets", None)
        if not changed:
            continue
        try:
            bak = yaml_path.with_name(yaml_path.name + ".dsign-bak")
            if not bak.exists():
                shutil.copy2(yaml_path, bak)
            header = ""
            for line in raw.splitlines():
                if line.lstrip().startswith("#"):
                    header += line + "\n"
                elif line.strip():
                    break
            body = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
            yaml_path.write_text(header + body, encoding="utf-8")
            os.chmod(yaml_path, 0o600)
            changed_any = True
        except OSError:
            continue

    if changed_any and shutil.which("netplan"):
        subprocess.run(["netplan", "generate"], check=False, capture_output=True, timeout=20)


def _detach_netplan_connection(conn_name: str) -> str:
    """Replace a netplan-owned /run profile with an NM-managed profile so netplan stops resetting IPv4."""
    kf = _find_netplan_keyfile(conn_name)
    if kf is None or not os.access(kf, os.R_OK):
        return conn_name
    if not os.access("/etc/netplan", os.W_OK) and not os.environ.get("DSIGN_NETPLAN_DIR"):
        return conn_name

    try:
        parser = configparser.ConfigParser(interpolation=None, allow_no_value=True)
        parser.optionxform = str
        parser.read(kf, encoding="utf-8")
        if "connection" not in parser:
            return conn_name
        if parser.has_section("802-1x"):
            return conn_name

        conn_sec = parser["connection"]
        old_uuid = conn_sec.get("uuid", "").strip()
        conn_type = conn_sec.get("type", "").strip()
        ifname = conn_sec.get("interface-name", "").strip()
        ssid = parser.get("wifi", "ssid", fallback="").strip() if parser.has_section("wifi") else ""

        if ssid:
            base_name = ssid
        elif conn_type == "ethernet":
            base_name = "DSign LAN"
        elif conn_name.startswith("netplan-"):
            base_name = conn_name[len("netplan-"):]
        else:
            base_name = conn_name
        new_name = _unique_connection_name(base_name, conn_name)

        if conn_type == "wifi":
            if not ssid:
                return conn_name
            hidden = parser.get("wifi", "hidden", fallback="false").strip().lower() in ("1", "true", "yes")
            key_mgmt = parser.get("wifi-security", "key-mgmt", fallback="").strip()
            psk = parser.get("wifi-security", "psk", fallback="")
            add_args = ["connection", "add", "type", "wifi", "con-name", new_name, "ssid", ssid]
            if ifname:
                add_args += ["ifname", ifname]
            add_args += ["--", "connection.autoconnect", "yes", "wifi.hidden", "yes" if hidden else "no"]
            if key_mgmt and key_mgmt != "none":
                add_args += ["wifi-sec.key-mgmt", key_mgmt]
                if psk:
                    add_args += ["wifi-sec.psk", psk]
        elif conn_type == "ethernet":
            add_args = ["connection", "add", "type", "ethernet", "con-name", new_name]
            if ifname:
                add_args += ["ifname", ifname]
            add_args += ["--", "connection.autoconnect", "yes"]
        else:
            return conn_name

        add_ok, _out, _err = run_nmcli(add_args, timeout_sec=15)
        if not add_ok:
            return conn_name

        _strip_netplan_connection(conn_name, old_uuid, conn_type, ifname, ssid)
        run_nmcli(["connection", "reload"], timeout_sec=10)
        return new_name
    except (OSError, configparser.Error, subprocess.SubprocessError):
        return conn_name


def _apply_ipv4_to_connection(conn_name: str, ipv4: Dict[str, Any]) -> Tuple[bool, str]:
    conn_name = _detach_netplan_connection(conn_name)
    expected_method = "auto" if ipv4["method"] == "auto" else "manual"
    if expected_method == "auto":
        args = [
            "connection", "modify", conn_name,
            "ipv4.method", "auto",
            "ipv4.addresses", "",
            "ipv4.gateway", "",
            "ipv4.dns", "",
            "ipv4.ignore-auto-dns", "no",
        ]
    else:
        dns_csv = ",".join(ipv4.get("dns") or [])
        args = [
            "connection", "modify", conn_name,
            "ipv4.method", "manual",
            "ipv4.addresses", f"{ipv4['address']}/{ipv4['prefix']}",
            "ipv4.gateway", ipv4.get("gateway") or "",
            "ipv4.dns", dns_csv,
        ]
    ok, _out, err = run_nmcli(args, timeout_sec=15)
    if not ok:
        return False, err or f"Failed to update {conn_name}"

    expected_addr = "" if expected_method == "auto" else f"{ipv4['address']}/{ipv4['prefix']}"
    for attempt in range(3):
        time.sleep(0.6)
        current = _connection_ipv4_config(conn_name)
        if not current or (
            current.get("method") == expected_method
            and (not expected_addr or expected_addr in (current.get("addresses") or []))
        ):
            break
        if attempt == 2:
            return False, f"NetworkManager/netplan did not keep IPv4 settings on {conn_name}"
        run_nmcli(args, timeout_sec=15)

    up_ok, up_out, up_err = run_nmcli(["connection", "up", conn_name], timeout_sec=35)
    if not up_ok:
        return False, up_err or up_out or f"Failed to bring up {conn_name}"
    return True, "OK"


def _find_saved_wifi_connection(ssid: str) -> Optional[str]:
    ok, out, _ = run_nmcli(["-t", "-f", "NAME,TYPE", "connection", "show"], timeout_sec=8)
    if not ok or not out:
        return None
    fallback = None
    for line in out.splitlines():
        parts = split_terse_line(line)
        if len(parts) < 2 or parts[1] != "802-11-wireless":
            continue
        name = parts[0]
        if name == ssid:
            return name
        if _connection_wifi_ssid(name) == ssid:
            fallback = fallback or name
    return fallback


def connect_wifi(
    ssid: str,
    password: Optional[str] = None,
    hidden: bool = False,
    ipv4: Optional[Dict[str, Any]] = None,
    device: Optional[str] = None,
) -> Tuple[bool, str]:
    ssid_clean = str(ssid or "").strip()
    if not ssid_clean:
        return False, "SSID is required"
    if len(ssid_clean.encode("utf-8")) > 32:
        return False, "SSID must be at most 32 bytes"
    if password and len(password) < 8:
        return False, "Wi-Fi password must be at least 8 characters"

    parsed_ipv4: Optional[Dict[str, Any]] = None
    if ipv4:
        parsed_ipv4 = validate_ipv4_settings(
            ipv4.get("method", "auto"),
            ipv4.get("address"),
            ipv4.get("prefix"),
            ipv4.get("gateway"),
            ipv4.get("dns"),
        )

    wifi_dev = device or (get_wifi_device() or {}).get("device")
    active_conn = _find_connection_for_device(wifi_dev, "") if (wifi_dev and not password) else None
    out = ""

    if not password:
        if active_conn and (active_conn == ssid_clean or _connection_wifi_ssid(active_conn) == ssid_clean):
            if parsed_ipv4:
                applied, msg = _apply_ipv4_to_connection(active_conn, parsed_ipv4)
                if not applied:
                    return False, msg
            return True, f"Настройки сети {ssid_clean} сохранены"

        saved_conn = _find_saved_wifi_connection(ssid_clean)
        if saved_conn:
            up_cmd = ["connection", "up", saved_conn]
            if wifi_dev:
                up_cmd.extend(["ifname", wifi_dev])
            up_ok, up_out, up_err = run_nmcli(up_cmd, timeout_sec=45)
            if not up_ok:
                msg = (up_err or up_out or "Failed to activate Wi-Fi").strip()
                return False, _humanize_nmcli_error(msg)
            out = up_out
            conn = saved_conn
        else:
            command = ["device", "wifi", "connect", ssid_clean]
            if hidden:
                command.extend(["hidden", "yes"])
            if wifi_dev:
                command.extend(["ifname", wifi_dev])
            ok, out, err = run_nmcli(command, timeout_sec=45)
            if not ok:
                msg = (err or out or "Failed to connect to Wi-Fi").strip()
                low = msg.lower()
                if "key-mgmt" in low or "secrets" in low or "password" in low:
                    return False, "Для подключения к защищённой сети введите пароль Wi-Fi"
                return False, _humanize_nmcli_error(msg)
            conn = _find_connection_for_device(wifi_dev or "", ssid_clean)
    else:
        command = ["device", "wifi", "connect", ssid_clean, "password", password]
        if hidden:
            command.extend(["hidden", "yes"])
        if wifi_dev:
            command.extend(["ifname", wifi_dev])
        ok, out, err = run_nmcli(command, timeout_sec=45)
        if not ok:
            msg = (err or out or "Failed to connect to Wi-Fi").strip()
            return False, _humanize_nmcli_error(msg)
        conn = _find_connection_for_device(wifi_dev or "", ssid_clean)

    if parsed_ipv4:
        if not conn:
            return False, "Connected, but NetworkManager connection profile was not found"
        applied, msg = _apply_ipv4_to_connection(conn, parsed_ipv4)
        if not applied:
            return False, msg

    return True, out or f"Connected to {ssid_clean}"


def configure_interface_ipv4(
    kind: str,
    method: str,
    address: Optional[str] = None,
    prefix: Optional[Any] = None,
    gateway: Optional[str] = None,
    dns: Optional[Any] = None,
    device: Optional[str] = None,
) -> Tuple[bool, str]:
    parsed = validate_ipv4_settings(method, address, prefix, gateway, dns)
    target_dev = device
    if not target_dev:
        dev = get_wifi_device() if kind == "wifi" else get_ethernet_device()
        target_dev = (dev or {}).get("device")
    if not target_dev:
        return False, f"No {kind} interface found"

    conn = _find_connection_for_device(target_dev)
    if not conn:
        if kind == "ethernet":
            conn = "DSign LAN"
            add_ok, _out, err = run_nmcli(
                ["connection", "add", "type", "ethernet", "ifname", target_dev, "con-name", conn],
                timeout_sec=10,
            )
            if not add_ok:
                return False, err or "Failed to create Ethernet connection"
        else:
            return False, "Connect to a Wi-Fi network first before changing its IP settings"

    return _apply_ipv4_to_connection(conn, parsed)


def _mark_idle_ethernets_optional(yaml_text: str, net: dict) -> str:
    """Mark unconfigured ethernet ports optional so wait-online ignores unplugged cables."""
    ethernets = net.get("ethernets")
    if not isinstance(ethernets, dict) or not ethernets:
        return yaml_text
    idle = {
        str(name)
        for name, cfg in ethernets.items()
        if isinstance(cfg, dict)
        and not cfg.get("optional")
        and not cfg.get("addresses")
        and not cfg.get("dhcp4")
        and not cfg.get("dhcp6")
    }
    if not idle:
        return yaml_text

    lines = yaml_text.splitlines()
    insertions = []
    in_ethernets = False
    current_name: Optional[str] = None
    has_optional = False

    def flush_current(pos: int) -> None:
        if current_name in idle and not has_optional:
            insertions.append((pos, "      optional: true"))

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if not in_ethernets:
            if indent == 2 and re.match(r"^ethernets:\s*(?:#.*)?$", stripped):
                in_ethernets = True
            continue
        if indent <= 2:
            flush_current(idx)
            current_name = None
            in_ethernets = False
            continue
        if indent == 4:
            flush_current(idx)
            m = re.match(r"^([^\s:]+):\s*(?:#.*)?$", stripped)
            current_name = m.group(1) if m else None
            has_optional = False
        elif indent == 6 and re.match(r"^optional\s*:", stripped):
            has_optional = True
    flush_current(len(lines))

    for pos, text in reversed(insertions):
        lines.insert(pos, text)
    return "\n".join(lines) + "\n"


def set_netplan_renderer_networkmanager(yaml_text: str) -> str:
    """Return netplan YAML with renderer=NetworkManager and idle ethernets optional."""
    import yaml

    data = yaml.safe_load(yaml_text) or {}
    if not isinstance(data, dict):
        raise ValueError("Netplan YAML root must be a mapping")
    net = data.get("network") or {}
    if not isinstance(net, dict):
        raise ValueError("Netplan 'network' section must be a mapping")
    if str(net.get("renderer") or "").lower() == "networkmanager":
        return _mark_idle_ethernets_optional(yaml_text, net)

    lines = yaml_text.splitlines()
    start_idx: Optional[int] = None
    for idx, line in enumerate(lines):
        if re.match(r"^network:\s*(?:#.*)?$", line):
            start_idx = idx
            break

    if start_idx is None:
        lines.insert(0, "network:")
        lines.insert(1, "  renderer: NetworkManager")
    else:
        base_indent = len(lines[start_idx]) - len(lines[start_idx].lstrip())
        child_indent = base_indent + 2
        end_idx = len(lines)
        for idx in range(start_idx + 1, len(lines)):
            stripped = lines[idx].strip()
            indent = len(lines[idx]) - len(lines[idx].lstrip())
            if stripped and not stripped.startswith("#") and indent <= base_indent:
                end_idx = idx
                break
        replaced = False
        for idx in range(start_idx + 1, end_idx):
            stripped = lines[idx].strip()
            indent = len(lines[idx]) - len(lines[idx].lstrip())
            if indent == child_indent and re.match(r"^renderer\s*:", stripped):
                lines[idx] = " " * child_indent + "renderer: NetworkManager"
                replaced = True
                break
        if not replaced:
            lines.insert(start_idx + 1, " " * child_indent + "renderer: NetworkManager")

    result = "\n".join(lines) + "\n"
    parsed = yaml.safe_load(result) or {}
    if str((parsed.get("network") or {}).get("renderer") or "").lower() != "networkmanager":
        raise ValueError("Failed to set network.renderer: NetworkManager in netplan YAML")
    return _mark_idle_ethernets_optional(result, parsed.get("network") or {})


def _humanize_nmcli_error(msg: str) -> str:
    low = msg.lower()
    if "secrets were required" in low or "password" in low and "wrong" in low:
        return "Неверный пароль Wi-Fi"
    if "no network with ssid" in low:
        return "Сеть с таким SSID не найдена (проверьте имя или включите «Скрытая сеть»)"
    if "not managed" in low or "unmanaged" in low:
        return "Интерфейс не управляется NetworkManager (нужна миграция с networkd)"
    if "insufficient privileges" in low or "not authorized" in low:
        return "Недостаточно прав для настройки сети (polkit)"
    if "timed out" in low:
        return "Таймаут подключения к Wi-Fi"
    return msg
