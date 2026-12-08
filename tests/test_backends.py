"""Tests for uxplay_backend.py and usb_quicktime_backend.py."""

from __future__ import annotations

import struct
from pathlib import Path

from usb_quicktime_backend import DirectGStreamerBridge, HevcRtpReassembler
from uxplay_backend import UxPlayConfig, UxPlayWorker


def _rtp_hevc_packet(seq: int, rtp_ts: int, nal: bytes, marker: bool = False) -> bytes:
    b0 = 0x80
    b1 = (0x80 if marker else 0x00) | 96
    hdr = struct.pack(">BBHII", b0, b1, seq & 0xFFFF, rtp_ts & 0xFFFFFFFF, 0x12345678)
    return hdr + nal


def test_uxplay_config_uses_wasapi2sink_without_legacy_property() -> None:
    cfg = UxPlayConfig(
        exe_path=Path("uxplay.exe"),
        low_latency_audio=True,
        audio_only=False,
        h265=True,
        restrict_devices=True,
        allowed_device_ids=["AA:BB:CC:DD:EE:FF"],
    )
    cmd = cfg.build_command(use_avdec=False, use_standard_audio=False)
    as_idx = cmd.index("-as")
    sink_str = cmd[as_idx + 1]
    assert "wasapi2sink" in sink_str
    assert "low-latency=true" in sink_str
    assert "use-audioclient3" not in sink_str
    assert "-h265" in cmd
    assert "-restrict" in cmd
    assert "AA:BB:CC:DD:EE:FF" in cmd

    cmd_std = cfg.build_command(use_avdec=False, use_standard_audio=True)
    assert cmd_std[cmd_std.index("-as") + 1] == "wasapisink"

    cfg.audio_only = True
    cmd_audio = cfg.build_command(use_avdec=False)
    assert cmd_audio[cmd_audio.index("-vs") + 1] == "0"


def test_uxplay_worker_detects_wasapi2_and_legacy_audio_errors() -> None:
    dummy = UxPlayWorker.__new__(UxPlayWorker)
    assert dummy._is_audio_ll_failure("error: could not open wasapi2sink low-latency device")
    assert dummy._is_audio_ll_failure("wasapisink iaudioclient3 init failed")
    assert not dummy._is_audio_ll_failure("raop_rtp audio stream started cleanly")


def test_direct_gstreamer_bridge_audio_candidate_order() -> None:
    bridge = DirectGStreamerBridge.__new__(DirectGStreamerBridge)
    bridge.low_latency_audio = True
    cands = bridge._build_audio_candidates()

    # For the primary decoder (fdkaacdec), order must be:
    # 1. wasapi2sink low-latency=true sync=false (no use-audioclient3)
    # 2. wasapi2sink sync=false
    # 3. wasapisink sync=false
    fdk_sinks = [sink for _dl, dec, _sl, sink in cands if dec == "fdkaacdec"]
    assert fdk_sinks == [
        "wasapi2sink low-latency=true sync=false",
        "wasapi2sink sync=false",
        "wasapisink sync=false",
    ]
    assert all("use-audioclient3" not in sink for sink in fdk_sinks)

    bridge.low_latency_audio = False
    cands_no_ll = bridge._build_audio_candidates()
    fdk_no_ll = [sink for _dl, dec, _sl, sink in cands_no_ll if dec == "fdkaacdec"]
    assert fdk_no_ll == ["wasapi2sink sync=false", "wasapisink sync=false"]


def test_hevc_rtp_reassembler_tracks_keyframe_and_prepends_parameter_sets() -> None:
    r = HevcRtpReassembler()
    vps = b"\x40\x01\x0C\x01"
    sps = b"\x42\x01\x01\x60"
    pps = b"\x44\x01\xC0\xF0"
    idr = b"\x26\x01\xAA\xBB"
    trail = b"\x02\x01\xCC\xDD"

    au, pli, _ = r.feed_packet(_rtp_hevc_packet(1, 100, vps, marker=False))
    assert au is None and not pli
    au, pli, _ = r.feed_packet(_rtp_hevc_packet(2, 100, sps, marker=False))
    assert au is None
    au, pli, _ = r.feed_packet(_rtp_hevc_packet(3, 100, pps, marker=False))
    assert au is None
    au, pli, _ = r.feed_packet(_rtp_hevc_packet(4, 100, idr, marker=True))
    assert au is not None and r.last_au_is_key is True

    au_p, _, _ = r.feed_packet(_rtp_hevc_packet(5, 200, trail, marker=True))
    assert au_p is not None and r.last_au_is_key is False

    # Second IDR without VPS/SPS/PPS must auto-prepend cached parameter sets
    au_k2, _, _ = r.feed_packet(_rtp_hevc_packet(6, 300, idr, marker=True))
    assert au_k2 is not None and r.last_au_is_key is True
    assert vps in au_k2 and sps in au_k2 and pps in au_k2
