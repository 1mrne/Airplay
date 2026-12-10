"""Tests for stream_muxer.py (CompressedReplayBuffer, MPEG-TS, Matroska, DirectStreamRecorder)."""

from __future__ import annotations

import struct
from pathlib import Path
from unittest.mock import patch

from stream_muxer import (
    CompressedReplayBuffer,
    DirectStreamRecorder,
    write_aac_eld_mka,
    write_hevc_mpegts,
)


def test_replay_buffer_ignores_pre_idr_and_aligns_snapshot() -> None:
    buf = CompressedReplayBuffer(max_duration_sec=10.0)
    buf.push_video(b"\x00\x00\x00\x01\x02\x01P_orphan", False, 1.0)
    assert not buf.has_video

    buf.push_video(b"\x00\x00\x00\x01\x26\x01IDR1", True, 2.0)
    buf.push_video(b"\x00\x00\x00\x01\x02\x01P1", False, 2.5)
    buf.push_video(b"\x00\x00\x00\x01\x26\x01IDR2", True, 5.0)
    buf.push_video(b"\x00\x00\x00\x01\x02\x01P2", False, 10.5)
    buf.push_audio(b"\xAA\xBB\xCC", 4.0)
    buf.push_audio(b"\xDD\xEE\xFF", 5.2)

    video, audio = buf.snapshot(5.0)  # cutoff = 5.5 -> latest IDR <= 5.5 is 5.0
    assert [f[0] for f in video] == [5.0, 10.5]
    assert video[0][1] is True
    assert len(audio) == 1 and audio[0][1] == b"\xDD\xEE\xFF"


def test_replay_buffer_drops_old_gops_on_duration_and_max_bytes() -> None:
    buf = CompressedReplayBuffer(max_duration_sec=5.0, max_bytes=4 * 1024 * 1024)
    # Force smaller internal byte cap to test byte pruning without huge allocations
    buf._max_bytes = 2500

    big_p = b"\x00\x00\x00\x01\x02\x01" + b"X" * 900
    idr = b"\x00\x00\x00\x01\x26\x01" + b"K" * 100
    buf.push_video(idr, True, 1.0)
    buf.push_video(big_p, False, 1.2)
    buf.push_video(idr, True, 2.0)
    buf.push_video(big_p, False, 2.2)
    buf.push_video(idr, True, 3.0)
    buf.push_video(big_p, False, 3.2)

    gop, audio = buf.snapshot_latest_gop_with_audio()
    assert len(gop) == 2 and gop[0][0] == 3.0 and gop[0][1] is True
    assert audio == []
    full_v, _ = buf.snapshot(20.0)
    assert full_v[0][1] is True  # Head always stays an IDR


def test_write_hevc_mpegts_packets_and_aud(tmp_path: Path) -> None:
    ts_path = tmp_path / "out.ts"
    frames = [
        (10.0, True, b"\x00\x00\x00\x01\x26\x01IDR"),
        (10.0, False, b"\x00\x00\x00\x01\x02\x01P1"),  # duplicate ts exercises monotonic step
    ]
    count = write_hevc_mpegts(frames, ts_path)
    assert count == 2
    raw = ts_path.read_bytes()
    assert len(raw) >= 188 * 4
    assert len(raw) % 188 == 0
    for off in range(0, len(raw), 188):
        assert raw[off] == 0x47
    # HEVC AUD (NAL type 35 -> 0x46 0x01 0x50) should have been prepended
    assert b"\x00\x00\x00\x01\x46\x01\x50" in raw


def test_write_aac_eld_mka_multi_cluster(tmp_path: Path) -> None:
    mka_path = tmp_path / "audio.mka"
    # Span > 40s so multiple 10s clusters are created without int16 overflow
    pkts = [(1.0 + i * 12.0, b"\x11\x22\x33\x44") for i in range(4)]
    written = write_aac_eld_mka(pkts, base_ts=1.0, out_path=mka_path)
    assert written == 4
    data = mka_path.read_bytes()
    assert data[:4] == b"\x1a\x45\xdf\xa3"
    # Cluster element ID (0x1F43B675) appears multiple times
    assert data.count(b"\x1F\x43\xB6\x75") >= 4


def test_direct_stream_recorder_lifecycle(tmp_path: Path) -> None:
    rec = DirectStreamRecorder()
    cap_dir = tmp_path / "captures"
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    seed_gop = [(5.0, True, b"\x00\x00\x00\x01\x26\x01IDR")]
    seed_aud = [(5.01, b"\xAA\xBB")]

    ok, msg = rec.start(cap_dir, fake_ffmpeg, seed_gop=seed_gop, seed_audio=seed_aud)
    assert ok and rec.is_recording
    assert "Direct stream recording started" in msg

    rec.push_video(b"\x00\x00\x00\x01\x02\x01P1", False, 5.033)
    rec.push_audio(b"\xCC\xDD", 5.04)

    def _fake_remux(_ff, ts_path, mka_path, out_path, timeout_sec=180.0, proc_holder=None):
        assert ts_path.exists() and ts_path.stat().st_size % 188 == 0
        assert mka_path is not None and mka_path.read_bytes()[:4] == b"\x1a\x45\xdf\xa3"
        out_path.write_bytes(b"ftypmp42")
        return True, "ok"

    tmp_dir_ref = rec._tmp_dir
    with patch("stream_muxer._remux_ts_and_mka_to_mp4", side_effect=_fake_remux):
        out = rec.stop()

    assert out is not None and out.exists()
    assert not rec.is_recording
    assert rec.last_error == ""
    assert tmp_dir_ref is not None and not tmp_dir_ref.exists()


def test_replay_buffer_resets_giant_single_gop_and_requests_pli() -> None:
    buf = CompressedReplayBuffer(max_duration_sec=25.0)
    buf._max_bytes = 2000
    buf.push_video(b"\x00\x00\x00\x01\x26\x01" + b"K" * 500, True, 1.0)
    buf.push_video(b"\x00\x00\x00\x01\x02\x01" + b"P" * 1000, False, 1.1)
    assert buf.has_video and not buf.consume_pli_request()
    # Pushing past max_bytes without a second IDR must reset buffer and flag PLI
    buf.push_video(b"\x00\x00\x00\x01\x02\x01" + b"P" * 1000, False, 1.2)
    assert not buf.has_video
    assert buf.consume_pli_request() is True
    assert buf.consume_pli_request() is False


def test_direct_stream_recorder_preserves_disk_error_and_cleans_up(tmp_path: Path) -> None:
    rec = DirectStreamRecorder()
    ok, _ = rec.start(tmp_path / "captures", tmp_path / "ffmpeg.exe")
    assert ok
    tmp_dir_ref = rec._tmp_dir

    with patch.object(rec._ts_writer, "write_frame", side_effect=OSError("disk full")):
        rec.push_video(b"\x00\x00\x00\x01\x26\x01IDR", True, 1.0)
        rec.flush()

    assert not rec.is_recording
    assert "disk full" in rec.last_error
    out = rec.stop()
    assert out is None
    assert "disk full" in rec.last_error
    assert tmp_dir_ref is not None and not tmp_dir_ref.exists()
