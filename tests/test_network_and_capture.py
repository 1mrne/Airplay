"""Tests for native iphlpapi adapter classification and ddagrab/NVENC command builder."""

from __future__ import annotations

from pathlib import Path

from capture_manager import WindowInfo, build_recording_command
from network_doctor import _classify_adapters
from win32_helpers import AdapterInfo, enumerate_ipv4_adapters, get_udp_port_pids


def test_classify_adapters_handles_english_and_french_locales() -> None:
    adapters = [
        AdapterInfo(
            alias="Loopback Pseudo-Interface 1",
            description="Software Loopback Interface 1",
            ipv4_addresses=["127.0.0.1"],
            mac="",
            if_type=24,
            oper_up=True,
        ),
        AdapterInfo(
            alias="vEthernet (WSL)",
            description="Hyper-V Virtual Ethernet Adapter",
            ipv4_addresses=["172.25.16.1"],
            mac="00:15:5D:01:02:03",
            if_type=6,
            oper_up=True,
        ),
        AdapterInfo(
            alias="Tailscale",
            description="Tailscale Tunnel",
            ipv4_addresses=["100.88.12.34"],
            mac="",
            if_type=53,
            oper_up=True,
        ),
        AdapterInfo(
            alias="Carte réseau sans fil",  # Non-English alias with IEEE80211 IANA type 71
            description="Intel(R) Wi-Fi 6 AX201 160MHz",
            ipv4_addresses=["192.168.1.42"],
            mac="A1:B2:C3:D4:E5:F6",
            if_type=71,
            oper_up=True,
        ),
        AdapterInfo(
            alias="Ethernet 3",
            description="Apple Mobile Device Ethernet",
            ipv4_addresses=["172.20.10.2"],
            mac="02:AA:BB:CC:DD:EE",
            if_type=6,
            oper_up=True,
        ),
    ]

    parsed = _classify_adapters(adapters, allow_socket_probe=False)
    assert parsed.wifi_ip == "192.168.1.42"
    assert parsed.wifi_mac == "A1:B2:C3:D4:E5:F6"
    assert parsed.wifi_alias == "Carte réseau sans fil"
    assert parsed.tailscale_active is True
    assert parsed.usb_link.connected is True
    assert parsed.usb_link.ipv4 == "172.20.10.2"
    assert parsed.usb_link.alias == "Ethernet 3"


def test_classify_adapters_iftype_71_works_even_with_opaque_names() -> None:
    adapters = [
        AdapterInfo(
            alias="Réseau local 4",
            description="Custom Wireless Hardware",
            ipv4_addresses=["10.0.0.15"],
            mac="11:22:33:44:55:66",
            if_type=71,  # IF_TYPE_IEEE80211
            oper_up=True,
        )
    ]
    parsed = _classify_adapters(adapters, allow_socket_probe=False)
    assert parsed.wifi_ip == "10.0.0.15"
    assert parsed.wifi_alias == "Réseau local 4"


def test_live_windows_iphlpapi_smoke() -> None:
    adapters = enumerate_ipv4_adapters()
    assert isinstance(adapters, list)
    assert len(adapters) >= 1
    assert all(isinstance(a, AdapterInfo) for a in adapters)

    pids = get_udp_port_pids(5353)
    assert isinstance(pids, list)
    assert all(isinstance(p, int) for p in pids)


def test_build_recording_command_all_tiers() -> None:
    ff = Path("ffmpeg.exe")
    out = Path("captures/out.mp4")
    win = WindowInfo(hwnd=1, title="UxPlay", left=100, top=50, width=1080, height=1920)

    cmd_hw = build_recording_command(
        ff, out, win, 1080, 1920, "Stereo Mix", "ddagrab_nvenc_hw", dda_offset=(100, 50)
    )
    assert "-init_hw_device" in cmd_hw and "d3d11va" in cmd_hw
    assert any("ddagrab=" in part and "hwdownload" not in part for part in cmd_hw)
    assert "h264_nvenc" in cmd_hw
    assert "-pix_fmt" not in cmd_hw  # Zero-copy GPU path keeps D3D11 textures in VRAM
    assert "audio=Stereo Mix" in cmd_hw

    cmd_dl = build_recording_command(
        ff, out, win, 1080, 1920, None, "ddagrab_nvenc_dl", dda_offset=(100, 50)
    )
    assert any("ddagrab=" in part and "hwdownload,format=bgra" in part for part in cmd_dl)
    assert "h264_nvenc" in cmd_dl
    assert "-pix_fmt" in cmd_dl and "yuv420p" in cmd_dl

    cmd_g_nv = build_recording_command(ff, out, win, 1080, 1920, None, "gdigrab_nvenc")
    assert "gdigrab" in cmd_g_nv and "h264_nvenc" in cmd_g_nv

    cmd_g_x264 = build_recording_command(ff, out, win, 1080, 1920, None, "gdigrab_x264")
    assert "gdigrab" in cmd_g_x264 and "libx264" in cmd_g_x264
