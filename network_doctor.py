"""Fast, low-overhead Windows network diagnostics, USB-C iPhone detection, and elevated Doctor repair."""

from __future__ import annotations

import base64
import ipaddress
import re
import socket
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from engine_installer import get_bonjour_service_status
from win32_helpers import (
    AdapterInfo,
    enumerate_ipv4_adapters,
    get_udp_port_pids,
    run_elevated,
)


def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass
class UsbLinkInfo:
    connected: bool
    alias: str = ""
    ipv4: str = ""
    mac: str = ""
    profile: str = "Unknown"
    metric: Optional[int] = None


@dataclass
class NetworkDiagnostics:
    ipv4_address: str
    bonjour_state: str
    udp_5353_status: str
    wifi_profile: str = "Unknown"
    wifi_alias: str = ""
    tailscale_active: bool = False
    usb_link: Optional[UsbLinkInfo] = None


@dataclass
class _ParsedAdapters:
    wifi_ip: str
    wifi_mac: Optional[str]
    wifi_alias: str
    usb_link: UsbLinkInfo
    tailscale_active: bool


_IPV4_RE = re.compile(r"ipv4[^:]*:\s*([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)", re.IGNORECASE)
_MAC_RE = re.compile(r"([0-9A-Fa-f]{2}(?:-[0-9A-Fa-f]{2}){5})")
_DESC_RE = re.compile(r"(?:description|description[^:]*)\s*:\s*(.+)", re.IGNORECASE)
_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")


def _is_usable_lan_ipv4(ip_str: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip_str.strip())
    except ValueError:
        return False
    return not (addr.is_loopback or addr.is_link_local or addr in _CGNAT_NET)


def _parse_ipconfig_all() -> _ParsedAdapters:
    """Parse `ipconfig /all` once (~25ms) to discover Wi-Fi, USB-C iPhone Ethernet, MACs, and Tailscale."""
    wifi_ip = ""
    wifi_mac: Optional[str] = None
    wifi_alias = ""
    fallback_ip = ""
    fallback_mac: Optional[str] = None
    fallback_alias = ""
    usb_link = UsbLinkInfo(connected=False)
    tailscale_active = False

    try:
        res = subprocess.run(
            ["ipconfig", "/all"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            creationflags=_no_window_flags(),
        )
        blocks: list[tuple[str, list[str]]] = []
        cur_hdr = ""
        cur_lines: list[str] = []
        for raw in (res.stdout or "").splitlines():
            if raw and not raw.startswith(" ") and raw.strip().endswith(":"):
                if cur_hdr:
                    blocks.append((cur_hdr, cur_lines))
                cur_hdr = raw.strip()[:-1]
                cur_lines = []
            else:
                cur_lines.append(raw)
        if cur_hdr:
            blocks.append((cur_hdr, cur_lines))

        for hdr, lines in blocks:
            hdr_lower = hdr.lower()
            joined = "\n".join(lines)
            desc_match = _DESC_RE.search(joined)
            desc_lower = desc_match.group(1).strip().lower() if desc_match else ""

            ip = ""
            for cand_ip in _IPV4_RE.findall(joined):
                cand_ip = cand_ip.strip()
                if not cand_ip.startswith(("127.", "169.254.")):
                    ip = cand_ip
                    break

            mac_match = _MAC_RE.search(joined)
            mac = mac_match.group(1).replace("-", ":").upper() if mac_match else ""

            # Extract clean alias (e.g., "Ethernet 2" from "Ethernet adapter Ethernet 2")
            alias = re.sub(
                r"^(?:ethernet|wireless lan|unknown|tunnel)\s+adapter\s+",
                "",
                hdr,
                flags=re.IGNORECASE,
            ).strip()

            if "tailscale" in hdr_lower or "tailscale" in desc_lower:
                if ip:
                    tailscale_active = True
                continue

            is_virtual = any(
                v in hdr_lower or v in desc_lower
                for v in ("vethernet", "wsl", "hyper-v", "virtual", "vmware", "vbox", "bluetooth")
            )
            is_wifi = any(k in hdr_lower or k in desc_lower for k in ("wi-fi", "wifi", "wireless", "wlan"))

            if "apple mobile device ethernet" in desc_lower or (
                ip.startswith("172.20.10.") and not is_virtual and not is_wifi
            ):
                if ip:
                    usb_link = UsbLinkInfo(
                        connected=True,
                        alias=alias,
                        ipv4=ip,
                        mac=mac,
                    )
                continue

            if is_virtual:
                continue

            if ip and is_wifi:
                if not wifi_ip:
                    wifi_ip = ip
                    wifi_mac = mac or None
                    wifi_alias = alias
            elif ip and _is_usable_lan_ipv4(ip) and not fallback_ip:
                fallback_ip = ip
                fallback_mac = mac or None
                fallback_alias = alias
    except Exception:
        pass

    if not wifi_ip and fallback_ip:
        wifi_ip = fallback_ip
        wifi_mac = fallback_mac
        wifi_alias = fallback_alias

    if not wifi_ip:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("1.1.1.1", 80))
                cand = s.getsockname()[0]
                if cand and cand != usb_link.ipv4 and _is_usable_lan_ipv4(cand):
                    wifi_ip = cand
        except Exception:
            wifi_ip = "Unavailable"

    return _ParsedAdapters(
        wifi_ip=wifi_ip or "Unavailable",
        wifi_mac=wifi_mac,
        wifi_alias=wifi_alias,
        usb_link=usb_link,
        tailscale_active=tailscale_active,
    )


def _classify_adapters(
    adapters: list[AdapterInfo],
    *,
    allow_socket_probe: bool = True,
) -> _ParsedAdapters:
    """Classify Windows IPv4 adapters into Wi-Fi, USB-C iPhone Ethernet, and Tailscale."""
    _IF_TYPE_SOFTWARE_LOOPBACK = 24
    _IF_TYPE_IEEE80211 = 71

    wifi_ip = ""
    wifi_mac: Optional[str] = None
    wifi_alias = ""
    fallback_ip = ""
    fallback_mac: Optional[str] = None
    fallback_alias = ""
    usb_link = UsbLinkInfo(connected=False)
    tailscale_active = False

    for adapter in adapters:
        if adapter.if_type == _IF_TYPE_SOFTWARE_LOOPBACK or not adapter.oper_up:
            continue

        alias = adapter.alias.strip()
        alias_lower = alias.lower()
        desc_lower = adapter.description.strip().lower()
        mac = adapter.mac.strip().upper()

        ip = ""
        for cand_ip in adapter.ipv4_addresses:
            cand_ip = cand_ip.strip()
            if cand_ip and not cand_ip.startswith(("127.", "169.254.")):
                ip = cand_ip
                break

        if "tailscale" in alias_lower or "tailscale" in desc_lower:
            if ip:
                tailscale_active = True
            continue

        is_virtual = any(
            v in alias_lower or v in desc_lower
            for v in (
                "vethernet",
                "wsl",
                "hyper-v",
                "virtual",
                "vmware",
                "vbox",
                "bluetooth",
                "nordlynx",
                "wireguard",
                "zerotier",
                "wintun",
            )
        )
        is_wifi = (adapter.if_type == _IF_TYPE_IEEE80211) or any(
            k in alias_lower or k in desc_lower
            for k in ("wi-fi", "wifi", "wireless", "wlan", "sans fil")
        )

        if "apple mobile device ethernet" in desc_lower or (
            ip.startswith("172.20.10.") and not is_virtual and not is_wifi
        ):
            if ip and not usb_link.connected:
                usb_link = UsbLinkInfo(
                    connected=True,
                    alias=alias,
                    ipv4=ip,
                    mac=mac,
                )
            continue

        if is_virtual:
            continue

        if ip and is_wifi:
            if not wifi_ip:
                wifi_ip = ip
                wifi_mac = mac or None
                wifi_alias = alias
        elif ip and _is_usable_lan_ipv4(ip) and not fallback_ip:
            fallback_ip = ip
            fallback_mac = mac or None
            fallback_alias = alias

    if not wifi_ip and fallback_ip:
        wifi_ip = fallback_ip
        wifi_mac = fallback_mac
        wifi_alias = fallback_alias

    if not wifi_ip and allow_socket_probe:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("1.1.1.1", 80))
                cand = s.getsockname()[0]
                if cand and cand != usb_link.ipv4 and _is_usable_lan_ipv4(cand):
                    wifi_ip = cand
        except Exception:
            wifi_ip = "Unavailable"

    return _ParsedAdapters(
        wifi_ip=wifi_ip or "Unavailable",
        wifi_mac=wifi_mac,
        wifi_alias=wifi_alias,
        usb_link=usb_link,
        tailscale_active=tailscale_active,
    )


def _get_adapters_snapshot() -> _ParsedAdapters:
    """Query adapter state via native iphlpapi (<1ms), falling back to ipconfig only on API failure."""
    adapters = enumerate_ipv4_adapters()
    if adapters is not None:
        return _classify_adapters(adapters, allow_socket_probe=True)
    return _parse_ipconfig_all()


def get_fast_network_snapshot() -> _ParsedAdapters:
    """Fast (<2ms) native snapshot of Wi-Fi IP/MAC, USB-C iPhone Ethernet, and Tailscale."""
    return _get_adapters_snapshot()


def detect_usb_iphone_link() -> UsbLinkInfo:
    """Fast (<2ms) detection of active Apple Mobile Device Ethernet (USB-C) link."""
    return _get_adapters_snapshot().usb_link


def get_wifi_ipv4() -> str:
    """Fast (<2ms) active Wi-Fi / LAN IPv4 address."""
    return _get_adapters_snapshot().wifi_ip


def _ps_b64_expr(value: str) -> str:
    b64 = base64.b64encode(value.encode("utf-8")).decode("ascii")
    return f"[System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{b64}'))"


def _get_network_category_fast(alias: str) -> str:
    """Read Windows NetworkList profile category for an interface (fast single query, optional)."""
    if not alias:
        return "Unknown"
    alias_expr = _ps_b64_expr(alias)
    try:
        res = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"$alias = {alias_expr}; (Get-NetConnectionProfile -InterfaceAlias $alias -ErrorAction SilentlyContinue | Select-Object -First 1).NetworkCategory",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            creationflags=_no_window_flags(),
        )
        val = (res.stdout or "").strip()
        if val:
            return val
    except Exception:
        pass
    return "Unknown"


def get_udp_5353_status() -> str:
    """Check whether UDP port 5353 (mDNS) is actively bound on Windows (<1ms via iphlpapi)."""
    pids = get_udp_port_pids(5353)
    if pids:
        return f"Listening (PID {', '.join(str(p) for p in pids[:2])})"
    return "Not Listening"


def collect_diagnostics(include_profile: bool = True) -> NetworkDiagnostics:
    """Collect full diagnostics fast (typically < 15ms without profile, ~500ms with profile)."""
    snap = _get_adapters_snapshot()
    bonjour = get_bonjour_service_status()
    udp_5353 = get_udp_5353_status()

    profile = "Unknown"
    target_alias = snap.usb_link.alias if snap.usb_link.connected else snap.wifi_alias
    if include_profile and target_alias:
        profile = _get_network_category_fast(target_alias)
        if snap.usb_link.connected:
            snap.usb_link.profile = profile

    return NetworkDiagnostics(
        ipv4_address=snap.wifi_ip,
        bonjour_state=bonjour,
        udp_5353_status=udp_5353,
        wifi_profile=profile,
        wifi_alias=target_alias,
        tailscale_active=snap.tailscale_active,
        usb_link=snap.usb_link,
    )


def _build_doctor_ps_script(
    exe_str: str,
    active_aliases: Optional[list[str]] = None,
) -> str:
    """Build elevated PowerShell repair script using Base64 inputs and Private,Domain firewall profiles."""
    ps_lines = [
        "$ErrorActionPreference = 'Continue'",
        "$hadError = $false",
        "$activeIfIndexes = New-Object System.Collections.Generic.HashSet[int]",
        "$physAds = @(Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object { $_.Status -eq 'Up' -and ($_.MediaType -eq 'Native 802.11' -or $_.PhysicalMediaType -match '802\\.11|802\\.3') })",
        "foreach ($ad in $physAds) { [void]$activeIfIndexes.Add([int]$ad.ifIndex) }",
    ]
    for idx, alias in enumerate(active_aliases or []):
        clean_alias = (alias or "").strip()
        if clean_alias:
            ps_lines.append(f"$alias_{idx} = {_ps_b64_expr(clean_alias)}")
            ps_lines.append(
                f"foreach ($p in @(Get-NetConnectionProfile -InterfaceAlias $alias_{idx} -ErrorAction SilentlyContinue)) {{ [void]$activeIfIndexes.Add([int]$p.InterfaceIndex) }}"
            )
    ps_lines.extend(
        [
            "$lanProfs = Get-NetConnectionProfile -ErrorAction SilentlyContinue | Where-Object { $activeIfIndexes.Contains([int]$_.InterfaceIndex) -or $_.InterfaceAlias -match 'Wi-?Fi|Wireless|WLAN|Sans fil' }",
            "foreach ($p in $lanProfs) {",
            "  if ($p.NetworkCategory -eq 'Public') {",
            "    Set-NetConnectionProfile -InterfaceIndex $p.InterfaceIndex -NetworkCategory Private -ErrorAction SilentlyContinue",
            "  }",
            "}",
            "$usbAds = @(Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object { $_.InterfaceDescription -match 'Apple Mobile Device Ethernet' })",
            "$usbIpAds = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -like '172.20.10.*' } | ForEach-Object { Get-NetAdapter -InterfaceIndex $_.InterfaceIndex -ErrorAction SilentlyContinue })",
            "$allUsb = @($usbAds + $usbIpAds) | Where-Object { $_ } | Sort-Object -Property ifIndex -Unique",
            "foreach ($ad in $allUsb) {",
            "  Set-NetConnectionProfile -InterfaceIndex $ad.ifIndex -NetworkCategory Private -ErrorAction SilentlyContinue",
            "  Set-NetIPInterface -InterfaceIndex $ad.ifIndex -AddressFamily IPv4 -AutomaticMetric Disabled -InterfaceMetric 500 -ErrorAction SilentlyContinue",
            "  Set-NetIPInterface -InterfaceIndex $ad.ifIndex -AddressFamily IPv6 -AutomaticMetric Disabled -InterfaceMetric 500 -ErrorAction SilentlyContinue",
            "}",
            "Remove-NetFirewallRule -DisplayName 'UxPlay AirPlay Receiver*' -ErrorAction SilentlyContinue",
        ]
    )
    if exe_str:
        ps_lines.extend(
            [
                f"$exePath = {_ps_b64_expr(exe_str)}",
                "try {",
                "  New-NetFirewallRule -DisplayName 'UxPlay AirPlay Receiver (TCP)' -Direction Inbound -Action Allow -Protocol TCP -Program $exePath -Profile Private,Domain -ErrorAction Stop | Out-Null",
                "  New-NetFirewallRule -DisplayName 'UxPlay AirPlay Receiver (UDP)' -Direction Inbound -Action Allow -Protocol UDP -Program $exePath -Profile Private,Domain -ErrorAction Stop | Out-Null",
                "  New-NetFirewallRule -DisplayName 'UxPlay AirPlay Receiver (Fixed TCP 7100-7150)' -Direction Inbound -Action Allow -Protocol TCP -LocalPort 7100-7150 -Program $exePath -Profile Private,Domain -ErrorAction Stop | Out-Null",
                "  New-NetFirewallRule -DisplayName 'UxPlay AirPlay Receiver (Fixed UDP 7100-7150)' -Direction Inbound -Action Allow -Protocol UDP -LocalPort 7100-7150 -Program $exePath -Profile Private,Domain -ErrorAction Stop | Out-Null",
                "} catch {",
                "  $hadError = $true",
                "  Write-Error $_",
                "}",
            ]
        )

    ps_lines.extend(
        [
            "try {",
            "  New-NetFirewallRule -DisplayName 'UxPlay AirPlay Receiver (mDNS UDP 5353)' -Direction Inbound -Action Allow -Protocol UDP -LocalPort 5353 -Profile Private,Domain -ErrorAction Stop | Out-Null",
            "} catch {",
            "  $hadError = $true",
            "  Write-Error $_",
            "}",
            "ipconfig /flushdns | Out-Null",
            "foreach ($name in @('Bonjour Service', 'mDNSResponder')) {",
            "  $svc = Get-Service -Name $name -ErrorAction SilentlyContinue",
            "  if ($svc) {",
            "    try {",
            "      if ($svc.Status -eq 'Running') { Restart-Service -Name $name -Force -ErrorAction Stop }",
            "      else { Start-Service -Name $name -ErrorAction Stop }",
            "    } catch {",
            "      $hadError = $true",
            "      Write-Error $_",
            "    }",
            "    break",
            "  }",
            "}",
            "if ($hadError) { exit 1 }",
        ]
    )
    return "\n".join(ps_lines)


def fix_firewall_and_restart_mdns(uxplay_exe: Optional[Path]) -> tuple[bool, str]:
    """Set active LAN/Wi-Fi & Apple USB Ethernet Private, keep PC internet on LAN/Wi-Fi, allow firewall rules, restart Bonjour."""
    exe_str = str(uxplay_exe) if uxplay_exe and uxplay_exe.exists() else ""
    snap = _get_adapters_snapshot()
    aliases = [
        a
        for a in (snap.wifi_alias, snap.usb_link.alias if snap.usb_link.connected else "")
        if a
    ]
    script_text = _build_doctor_ps_script(exe_str, active_aliases=aliases)

    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".ps1",
        prefix="uxplay_doctor_",
        delete=False,
        encoding="utf-8",
    ) as tmp:
        tmp.write(script_text)
        script_path = Path(tmp.name)

    timed_out = False
    try:
        launched, exit_code, timed_out = run_elevated(
            "powershell.exe",
            f'-NoProfile -ExecutionPolicy Bypass -File "{script_path}"',
            timeout_ms=30_000,
            n_show=0,
        )
        if not launched:
            return False, "Elevation (UAC) was cancelled or failed to launch."
        if timed_out:
            return False, "Elevated repair timed out after 30s (PowerShell may still be running)."
        if exit_code != 0:
            return False, f"Elevated PowerShell exited with code {exit_code}."

        return (
            True,
            "Wi-Fi & USB-C set to Private (USB metric 500 keeps internet on Wi-Fi), Firewall updated, and Bonjour restarted.",
        )
    except Exception as exc:
        return False, f"Elevated repair error: {exc}"
    finally:
        if not timed_out:
            try:
                script_path.unlink(missing_ok=True)
            except Exception:
                pass
