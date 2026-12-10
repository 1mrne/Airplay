"""Zero-copy HEVC MPEG-TS + AAC-ELD Matroska muxer, rolling replay buffer,
occlusion-free frame grabber, and direct stream recorder for Silent USB Direct.

All container muxing is pure Python stdlib (zero extra dependencies) and preserves
exact variable-frame-rate (VFR) timestamps from iOS CoreDevice DisplayService so
FFmpeg can remux with ``-c:v copy`` in milliseconds at ~0% CPU.
"""

from __future__ import annotations

import os
import struct
import subprocess
import tempfile
import threading
import time
from collections import deque
from datetime import datetime
import itertools
from pathlib import Path
import queue
from typing import Iterable, Iterator, List, Optional, Tuple


# ---------------------------------------------------------------------------
# MPEG-TS constants & CRC-32 (ISO/IEC 13818-1, polynomial 0x04C11DB7)
# ---------------------------------------------------------------------------
_TS_PACKET_SIZE = 188
_PAT_PID = 0x0000
_PMT_PID = 0x1000
_VIDEO_PID = 0x0100
_HEVC_STREAM_TYPE = 0x24
_HEVC_AUD_NAL = b"\x00\x00\x00\x01\x46\x01\x50"

# AAC-ELD 48 kHz stereo AudioSpecificConfig matching usb_quicktime_backend.py
_AAC_ELD_CODEC_PRIVATE = bytes.fromhex("f8e64000")

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _build_mpeg_crc32_table() -> Tuple[int, ...]:
    table = []
    for i in range(256):
        crc = i << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
        table.append(crc)
    return tuple(table)


_MPEG_CRC32_TABLE = _build_mpeg_crc32_table()


def _mpeg_crc32(data: bytes) -> int:
    crc = 0xFFFFFFFF
    table = _MPEG_CRC32_TABLE
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ table[((crc >> 24) ^ b) & 0xFF]
    return crc


def _ts_pat_packet(cc: int) -> bytes:
    """Build a 188-byte PAT packet mapping Program 1 -> PMT PID 0x1000."""
    section = bytes(
        [
            0x00,  # table_id (PAT)
            0xB0,
            0x0D,  # section_syntax_indicator=1, section_length=13
            0x00,
            0x01,  # transport_stream_id=1
            0xC1,  # version=0, current_next=1
            0x00,  # section_number
            0x00,  # last_section_number
            0x00,
            0x01,  # program_number=1
            0xE0 | ((_PMT_PID >> 8) & 0x1F),
            _PMT_PID & 0xFF,
        ]
    )
    crc = struct.pack(">I", _mpeg_crc32(section))
    header = bytes([0x47, 0x40, 0x00, 0x10 | (cc & 0x0F), 0x00])  # pointer_field=0
    pkt = header + section + crc
    return pkt + b"\xFF" * (_TS_PACKET_SIZE - len(pkt))


def _ts_pmt_packet(cc: int) -> bytes:
    """Build a 188-byte PMT packet declaring HEVC (0x24) on PID 0x0100."""
    section = bytes(
        [
            0x02,  # table_id (PMT)
            0xB0,
            0x12,  # section_syntax_indicator=1, section_length=18
            0x00,
            0x01,  # program_number=1
            0xC1,  # version=0, current_next=1
            0x00,  # section_number
            0x00,  # last_section_number
            0xE0 | ((_VIDEO_PID >> 8) & 0x1F),
            _VIDEO_PID & 0xFF,  # PCR_PID
            0xF0,
            0x00,  # program_info_length=0
            _HEVC_STREAM_TYPE,
            0xE0 | ((_VIDEO_PID >> 8) & 0x1F),
            _VIDEO_PID & 0xFF,  # elementary_PID
            0xF0,
            0x00,  # ES_info_length=0
        ]
    )
    crc = struct.pack(">I", _mpeg_crc32(section))
    header = bytes(
        [
            0x47,
            0x40 | ((_PMT_PID >> 8) & 0x1F),
            _PMT_PID & 0xFF,
            0x10 | (cc & 0x0F),
            0x00,  # pointer_field=0
        ]
    )
    pkt = header + section + crc
    return pkt + b"\xFF" * (_TS_PACKET_SIZE - len(pkt))


def _encode_pts(pts_90k: int) -> bytes:
    """Encode a 33-bit 90 kHz PTS with '0010' prefix."""
    p = pts_90k & ((1 << 33) - 1)
    return bytes(
        [
            0x21 | (((p >> 30) & 0x07) << 1),
            (p >> 22) & 0xFF,
            0x01 | (((p >> 15) & 0x7F) << 1),
            (p >> 7) & 0xFF,
            0x01 | ((p & 0x7F) << 1),
        ]
    )


def _encode_pcr(pcr_90k: int) -> bytes:
    """Encode a 6-byte MPEG-TS PCR (33-bit base + 6 reserved 1s + 9-bit ext=0)."""
    base = pcr_90k & ((1 << 33) - 1)
    return bytes(
        [
            (base >> 25) & 0xFF,
            (base >> 17) & 0xFF,
            (base >> 9) & 0xFF,
            (base >> 1) & 0xFF,
            ((base & 1) << 7) | 0x7E,
            0x00,
        ]
    )


def _ensure_hevc_aud(au_bytes: bytes) -> bytes:
    """Ensure the HEVC Annex-B access unit starts with an AUD NAL (type 35)."""
    if (
        (len(au_bytes) >= 5 and au_bytes[:4] == b"\x00\x00\x00\x01" and ((au_bytes[4] >> 1) & 0x3F) == 35)
        or (len(au_bytes) >= 4 and au_bytes[:3] == b"\x00\x00\x01" and ((au_bytes[3] >> 1) & 0x3F) == 35)
    ):
        return au_bytes
    return _HEVC_AUD_NAL + au_bytes


class _HevcTsWriter:
    """Stateful streaming writer that emits 188-byte MPEG-TS packets for HEVC."""

    def __init__(self, fp) -> None:
        self._fp = fp
        self._pat_cc = 0
        self._pmt_cc = 0
        self._vid_cc = 0
        self._last_pts: Optional[int] = None
        self._wrote_tables = False

    def write_frame(self, au_bytes: bytes, is_key: bool, pts_90k: int) -> None:
        if not au_bytes:
            return

        if self._last_pts is not None and pts_90k <= self._last_pts:
            pts_90k = self._last_pts + 90  # monotonic >= 1 ms step
        self._last_pts = pts_90k

        out = bytearray()

        # Emit PAT/PMT at stream start and before every IDR keyframe.
        if is_key or not self._wrote_tables:
            out.extend(_ts_pat_packet(self._pat_cc))
            self._pat_cc = (self._pat_cc + 1) & 0x0F
            out.extend(_ts_pmt_packet(self._pmt_cc))
            self._pmt_cc = (self._pmt_cc + 1) & 0x0F
            self._wrote_tables = True

        # Build unbounded video PES (stream_id=0xE0) with 5-byte PTS.
        pes = (
            b"\x00\x00\x01\xE0\x00\x00\x80\x80\x05"
            + _encode_pts(pts_90k)
            + _ensure_hevc_aud(au_bytes)
        )

        mv = memoryview(pes)
        total = len(mv)
        offset = 0
        first = True
        pid_hi = (_VIDEO_PID >> 8) & 0x1F
        pid_lo = _VIDEO_PID & 0xFF

        while offset < total:
            remaining = total - offset
            if first:
                # Include PCR (+ RAI on IDR) in the first TS packet's adaptation field.
                flags = 0x50 if is_key else 0x10
                pcr = _encode_pcr(pts_90k)
                base_af = bytes([flags]) + pcr  # 7 bytes
                max_payload = _TS_PACKET_SIZE - 4 - 1 - len(base_af)  # 176 bytes
                chunk_len = min(remaining, max_payload)
                stuff = max_payload - chunk_len
                af_len = len(base_af) + stuff
                out.extend(
                    bytes([0x47, 0x40 | pid_hi, pid_lo, 0x30 | self._vid_cc, af_len])
                )
                out.extend(base_af)
                if stuff:
                    out.extend(b"\xFF" * stuff)
                out.extend(mv[offset : offset + chunk_len])
                offset += chunk_len
                first = False
            elif remaining >= 184:
                out.extend(bytes([0x47, pid_hi, pid_lo, 0x10 | self._vid_cc]))
                out.extend(mv[offset : offset + 184])
                offset += 184
            else:
                # Final partial packet requires adaptation field stuffing.
                pad = 184 - remaining
                out.extend(bytes([0x47, pid_hi, pid_lo, 0x30 | self._vid_cc]))
                if pad == 1:
                    out.append(0x00)  # adaptation_field_length=0 (no flags byte)
                else:
                    out.append(pad - 1)
                    out.append(0x00)  # adaptation flags=0
                    if pad > 2:
                        out.extend(b"\xFF" * (pad - 2))
                out.extend(mv[offset : offset + remaining])
                offset += remaining

            self._vid_cc = (self._vid_cc + 1) & 0x0F

        self._fp.write(out)


def write_hevc_mpegts(
    frames: Iterable[Tuple[float, bool, bytes]],
    out_path: Path,
    *,
    base_ts: Optional[float] = None,
    fixed_frame_step_90k: Optional[int] = None,
) -> int:
    """Write ``(timestamp_sec, is_key, annex_b_au)`` frames to an MPEG-TS file.

    Returns the number of frames written.
    """
    written = 0
    origin = base_ts
    with open(out_path, "wb") as fp:
        writer = _HevcTsWriter(fp)
        for ts, is_key, au_bytes in frames:
            if not au_bytes:
                continue
            if origin is None:
                origin = ts
            if fixed_frame_step_90k is not None:
                pts_90k = written * fixed_frame_step_90k
            else:
                pts_90k = max(0, int(round((ts - origin) * 90000.0)))
            writer.write_frame(au_bytes, is_key, pts_90k)
            written += 1
    return written


# ---------------------------------------------------------------------------
# Pure-Python Matroska (.mka) EBML muxer for raw AAC-ELD packets
# ---------------------------------------------------------------------------
def _ebml_vint(value: int) -> bytes:
    """Encode an unsigned integer as an EBML VINT size field."""
    for width in range(1, 9):
        limit = (1 << (7 * width)) - 1
        if value < limit:
            encoded = value | (1 << (7 * width))
            return encoded.to_bytes(width, "big")
    raise ValueError(f"EBML VINT overflow: {value}")


def _ebml_uint(value: int) -> bytes:
    """Encode a non-negative integer in big-endian minimal bytes."""
    if value == 0:
        return b"\x00"
    length = (value.bit_length() + 7) // 8
    return value.to_bytes(length, "big")


def _ebml_elem(elem_id: bytes, payload: bytes) -> bytes:
    return elem_id + _ebml_vint(len(payload)) + payload


def write_aac_eld_mka(
    audio_frames: Iterable[Tuple[float, bytes]],
    base_ts: float,
    out_path: Path,
    sample_rate: int = 48000,
    channels: int = 2,
    codec_private: bytes = _AAC_ELD_CODEC_PRIVATE,
) -> int:
    """Stream raw AAC-ELD frames ``(timestamp_sec, payload)`` directly to a valid ``.mka``.

    Writes clusters incrementally to disk (O(1) memory) and patches the 8-byte
    Segment VINT size on completion. Returns the number of audio packets written.
    """
    ebml_header = _ebml_elem(
        b"\x1A\x45\xDF\xA3",
        _ebml_elem(b"\x42\x86", _ebml_uint(1))
        + _ebml_elem(b"\x42\xF7", _ebml_uint(1))
        + _ebml_elem(b"\x42\xF2", _ebml_uint(4))
        + _ebml_elem(b"\x42\xF3", _ebml_uint(8))
        + _ebml_elem(b"\x42\x82", b"matroska")
        + _ebml_elem(b"\x42\x87", _ebml_uint(4))
        + _ebml_elem(b"\x42\x85", _ebml_uint(2)),
    )

    info = _ebml_elem(
        b"\x15\x49\xA9\x66",
        _ebml_elem(b"\x2A\xD7\xB1", _ebml_uint(1_000_000))  # 1 ms scale
        + _ebml_elem(b"\x4D\x80", b"PCAirPlayStudio")
        + _ebml_elem(b"\x57\x41", b"PCAirPlayStudio"),
    )

    audio_elem = _ebml_elem(
        b"\xE1",
        _ebml_elem(b"\xB5", struct.pack(">d", float(sample_rate)))
        + _ebml_elem(b"\x9F", _ebml_uint(channels)),
    )
    track_entry = _ebml_elem(
        b"\xAE",
        _ebml_elem(b"\xD7", _ebml_uint(1))  # TrackNumber
        + _ebml_elem(b"\x73\xC5", _ebml_uint(1))  # TrackUID
        + _ebml_elem(b"\x83", _ebml_uint(2))  # TrackType=audio
        + _ebml_elem(b"\x86", b"A_AAC")
        + _ebml_elem(b"\x63\xA2", codec_private)
        + audio_elem,
    )
    tracks = _ebml_elem(b"\x16\x54\xAE\x6B", track_entry)

    cur_cluster = bytearray()
    cur_cluster_ts: Optional[int] = None
    count = 0
    seg_payload_len = 0
    seg_size_offset = 0
    fp = None

    def _ensure_open() -> None:
        nonlocal fp, seg_size_offset, seg_payload_len
        if fp is not None:
            return
        fp = open(out_path, "wb")
        fp.write(ebml_header)
        fp.write(b"\x18\x53\x80\x67")  # Segment ID
        seg_size_offset = fp.tell()
        fp.write(b"\x01\xFF\xFF\xFF\xFF\xFF\xFF\xFF")  # 8-byte VINT placeholder
        fp.write(info)
        fp.write(tracks)
        seg_payload_len = len(info) + len(tracks)

    def _flush_cluster() -> None:
        nonlocal cur_cluster, cur_cluster_ts, seg_payload_len
        if cur_cluster_ts is not None and cur_cluster:
            _ensure_open()
            body = _ebml_elem(b"\xE7", _ebml_uint(cur_cluster_ts)) + bytes(cur_cluster)
            elem = _ebml_elem(b"\x1F\x43\xB6\x75", body)
            assert fp is not None
            fp.write(elem)
            seg_payload_len += len(elem)
        cur_cluster = bytearray()
        cur_cluster_ts = None

    try:
        for ts, payload in audio_frames:
            if not payload:
                continue
            ts_ms = max(0, int(round((ts - base_ts) * 1000.0)))
            if cur_cluster_ts is None or (ts_ms - cur_cluster_ts) >= 10000 or ts_ms < cur_cluster_ts:
                _flush_cluster()
                cur_cluster_ts = ts_ms
            rel_ms = ts_ms - cur_cluster_ts
            if rel_ms > 32767:
                _flush_cluster()
                cur_cluster_ts = ts_ms
                rel_ms = 0
            # SimpleBlock: track 1 (0x81), int16 rel_ms, flags=0x80 (keyframe), data
            block = b"\x81" + struct.pack(">hB", rel_ms, 0x80) + payload
            cur_cluster.extend(_ebml_elem(b"\xA3", block))
            count += 1

        _flush_cluster()
        if count == 0 or fp is None:
            return 0
        # Patch exact 8-byte EBML VINT size for Segment
        fp.seek(seg_size_offset)
        fp.write(((1 << 56) | seg_payload_len).to_bytes(8, "big"))
        return count
    finally:
        if fp is not None:
            fp.close()


# ---------------------------------------------------------------------------
# Thread-safe IDR-keyframe-aligned compressed replay buffer
# ---------------------------------------------------------------------------
class CompressedReplayBuffer:
    """In-memory rolling buffer of compressed HEVC access units + AAC-ELD packets.

    Maintains GOP integrity so any snapshot starts cleanly on an IDR keyframe
    (with VPS/SPS/PPS already prepended by ``UsbQuickTimeWorker``).
    """

    def __init__(
        self,
        max_duration_sec: float = 25.0,
        max_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        self._max_duration = max(5.0, float(max_duration_sec))
        self._max_bytes = max(4 * 1024 * 1024, int(max_bytes))
        self._lock = threading.Lock()
        self._video: deque[Tuple[float, bool, bytes]] = deque()
        self._audio: deque[Tuple[float, bytes]] = deque()
        self._video_bytes = 0
        self._audio_bytes = 0
        self._need_pli = False

    def clear(self) -> None:
        with self._lock:
            self._video.clear()
            self._audio.clear()
            self._video_bytes = 0
            self._audio_bytes = 0
            self._need_pli = False

    def consume_pli_request(self) -> bool:
        """Return True once if a giant open GOP forced a cap reset and needs a fresh IDR."""
        with self._lock:
            val = self._need_pli
            self._need_pli = False
            return val

    @property
    def has_video(self) -> bool:
        with self._lock:
            return bool(self._video)

    @property
    def buffered_seconds(self) -> float:
        with self._lock:
            if len(self._video) < 2:
                return 0.0
            return max(0.0, self._video[-1][0] - self._video[0][0])

    def push_video(
        self,
        au_bytes: bytes,
        is_key: bool,
        ts: Optional[float] = None,
    ) -> None:
        if not au_bytes:
            return
        now = time.monotonic() if ts is None else ts
        with self._lock:
            # Never start the buffer mid-GOP before the first IDR arrives.
            if not self._video and not is_key:
                return
            self._video.append((now, bool(is_key), au_bytes))
            self._video_bytes += len(au_bytes)
            self._prune_locked(now)

    def push_audio(self, aac_bytes: bytes, ts: Optional[float] = None) -> None:
        if not aac_bytes:
            return
        now = time.monotonic() if ts is None else ts
        with self._lock:
            self._audio.append((now, aac_bytes))
            self._audio_bytes += len(aac_bytes)
            audio_cutoff = now - (self._max_duration + 5.0)
            while self._audio and (
                self._audio[0][0] < audio_cutoff
                or self._audio_bytes > (self._max_bytes // 4)
            ):
                _, old = self._audio.popleft()
                self._audio_bytes -= len(old)

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._max_duration
        # Fast-path O(1): skip full scan when oldest frame is still within max_duration.
        if self._video and self._video[0][0] <= cutoff:
            # Only prune whole GOPs: find the latest IDR at or before cutoff,
            # and drop everything strictly before it so the head is always an IDR.
            drop_until = 0
            for idx, (ts, is_key, _) in enumerate(self._video):
                if ts > cutoff:
                    break
                if is_key:
                    drop_until = idx
            for _ in range(drop_until):
                _, _, old = self._video.popleft()
                self._video_bytes -= len(old)

        # Hard memory cap fallback: drop oldest GOPs while over max_bytes.
        while self._video_bytes > self._max_bytes and self._video:
            next_idr = None
            for idx in range(1, len(self._video)):
                if self._video[idx][1]:
                    next_idr = idx
                    break
            if next_idr is None:
                # Single open GOP exceeded max_bytes — reset cleanly and request a fresh IDR.
                self._video.clear()
                self._video_bytes = 0
                self._need_pli = True
                break
            for _ in range(next_idr):
                _, _, old = self._video.popleft()
                self._video_bytes -= len(old)

    def snapshot(
        self,
        duration_sec: float = 20.0,
    ) -> Tuple[List[Tuple[float, bool, bytes]], List[Tuple[float, bytes]]]:
        """Return ``(video_frames, audio_frames)`` for the last ``duration_sec``.

        The returned video slice always begins on an IDR keyframe so decoding
        is artifact-free from frame 0.
        """
        with self._lock:
            if not self._video:
                return [], []
            latest_ts = self._video[-1][0]
            cutoff = latest_ts - max(1.0, float(duration_sec))

            # Pick the latest IDR at or before cutoff (else the first IDR).
            start_idx: Optional[int] = None
            for idx, (ts, is_key, _) in enumerate(self._video):
                if is_key:
                    if ts <= cutoff:
                        start_idx = idx
                    elif start_idx is None:
                        start_idx = idx
                        break
                    else:
                        break
            if start_idx is None:
                return [], []

            video_slice = list(itertools.islice(self._video, start_idx, None))
            first_vts = video_slice[0][0]
            audio_slice = [
                (ts, data) for ts, data in self._audio if ts >= first_vts - 0.05
            ]
            return video_slice, audio_slice

    def snapshot_latest_gop(self) -> List[Tuple[float, bool, bytes]]:
        """Return frames from the most recent IDR keyframe to the newest frame."""
        with self._lock:
            if not self._video:
                return []
            for idx in range(len(self._video) - 1, -1, -1):
                if self._video[idx][1]:
                    return list(itertools.islice(self._video, idx, None))
            return []

    def snapshot_latest_gop_with_audio(
        self,
    ) -> Tuple[List[Tuple[float, bool, bytes]], List[Tuple[float, bytes]]]:
        """Return ``(gop_video_frames, matching_audio_frames)`` from the newest IDR."""
        with self._lock:
            if not self._video:
                return [], []
            for idx in range(len(self._video) - 1, -1, -1):
                if self._video[idx][1]:
                    v_slice = list(itertools.islice(self._video, idx, None))
                    first_vts = v_slice[0][0]
                    a_slice = [
                        (ts, data) for ts, data in self._audio if ts >= first_vts - 0.05
                    ]
                    return v_slice, a_slice
            return [], []


# ---------------------------------------------------------------------------
# FFmpeg remux helpers (zero video re-encoding)
# ---------------------------------------------------------------------------
def _run_ffmpeg_cmd(
    cmd: List[str],
    timeout_sec: float = 60.0,
    proc_holder: Optional[List[subprocess.Popen]] = None,
) -> Tuple[int, str]:
    proc: Optional[subprocess.Popen] = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_CREATE_NO_WINDOW,
        )
        if proc_holder is not None:
            proc_holder.append(proc)
        stdout, stderr = proc.communicate(timeout=timeout_sec)
        return proc.returncode, (stderr or stdout or "").strip()
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                proc.kill()
                proc.communicate(timeout=2.0)
            except Exception:
                pass
        return -1, f"FFmpeg timed out after {int(timeout_sec)}s"
    except Exception as exc:
        return -1, str(exc)
    finally:
        if proc_holder is not None and proc is not None:
            try:
                proc_holder.remove(proc)
            except ValueError:
                pass


def _remux_ts_and_mka_to_mp4(
    ffmpeg_exe: Path,
    ts_path: Path,
    mka_path: Optional[Path],
    out_path: Path,
    timeout_sec: float = 90.0,
    proc_holder: Optional[List[subprocess.Popen]] = None,
) -> Tuple[bool, str]:
    """Remux HEVC MPEG-TS (+ optional AAC-ELD .mka) into MP4 with ``-c:v copy``."""
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if mka_path and mka_path.exists() and mka_path.stat().st_size > 0:
        cmd_av = [
            str(ffmpeg_exe),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(ts_path),
            "-i",
            str(mka_path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-tag:v",
            "hvc1",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        rc, err = _run_ffmpeg_cmd(cmd_av, timeout_sec=timeout_sec, proc_holder=proc_holder)
        if rc == 0 and out_path.exists() and out_path.stat().st_size > 0:
            return True, f"Saved (HEVC copy + AAC): {out_path}"

    # Fallback (or video-only stream): remux video with 0% CPU re-encoding.
    cmd_v = [
        str(ffmpeg_exe),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(ts_path),
        "-map",
        "0:v:0",
        "-c:v",
        "copy",
        "-tag:v",
        "hvc1",
        "-movflags",
        "+faststart",
        str(out_path),
    ]
    rc, err = _run_ffmpeg_cmd(cmd_v, timeout_sec=timeout_sec, proc_holder=proc_holder)
    if rc == 0 and out_path.exists() and out_path.stat().st_size > 0:
        return True, f"Saved (HEVC copy): {out_path}"
    return False, f"FFmpeg remux failed: {err or f'exit code {rc}'}"


def mux_replay_to_mp4(
    ffmpeg_exe: Path,
    video_frames: List[Tuple[float, bool, bytes]],
    audio_frames: List[Tuple[float, bytes]],
    out_path: Path,
    proc_holder: Optional[List[subprocess.Popen]] = None,
) -> Tuple[bool, str]:
    """Remux a replay buffer snapshot into an MP4 file with ``-c:v copy``."""
    if not video_frames:
        return False, "No video frames buffered yet."

    tmp_dir = Path(tempfile.mkdtemp(prefix="airplay_replay_"))
    ts_path = tmp_dir / "video.ts"
    mka_path = tmp_dir / "audio.mka"
    try:
        base_ts = video_frames[0][0]
        v_count = write_hevc_mpegts(video_frames, ts_path, base_ts=base_ts)
        if v_count == 0:
            return False, "Replay snapshot contained no valid video frames."

        use_mka: Optional[Path] = None
        if audio_frames:
            a_count = write_aac_eld_mka(audio_frames, base_ts, mka_path)
            if a_count > 0:
                use_mka = mka_path

        return _remux_ts_and_mka_to_mp4(
            ffmpeg_exe, ts_path, use_mka, out_path, proc_holder=proc_holder
        )
    finally:
        for p in (ts_path, mka_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            tmp_dir.rmdir()
        except OSError:
            pass


def extract_latest_frame_png(
    ffmpeg_exe: Path,
    gop_frames: List[Tuple[float, bool, bytes]],
    out_path: Path,
) -> Tuple[bool, str]:
    """Extract the exact newest native-resolution frame from the latest HEVC GOP."""
    if not gop_frames:
        return False, "No buffered keyframe available yet."

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="airplay_frame_"))
    ts_path = tmp_dir / "gop.ts"
    try:
        # Uniform 30 fps PTS guarantees 1:1 decoded frame indices with zero CFR dupes.
        n_frames = write_hevc_mpegts(gop_frames, ts_path, fixed_frame_step_90k=3000)
        if n_frames == 0:
            return False, "GOP snapshot was empty."

        # Fast path: select only the last frame so FFmpeg encodes a single PNG.
        if n_frames == 1:
            cmd_fast = [
                str(ffmpeg_exe),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(ts_path),
                "-frames:v",
                "1",
                "-update",
                "1",
                str(out_path),
            ]
        else:
            cmd_fast = [
                str(ffmpeg_exe),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(ts_path),
                "-vf",
                f"select=eq(n\\,{n_frames - 1})",
                "-frames:v",
                "1",
                "-update",
                "1",
                str(out_path),
            ]

        rc, err = _run_ffmpeg_cmd(cmd_fast, timeout_sec=15.0)
        if _is_valid_png(out_path):
            return True, f"Native stream frame saved: {out_path}"

        # Safe fallback: overwrite out.png across the GOP, leaving the newest frame.
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
        cmd_fallback = [
            str(ffmpeg_exe),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(ts_path),
            "-update",
            "1",
            str(out_path),
        ]
        rc2, err2 = _run_ffmpeg_cmd(cmd_fallback, timeout_sec=20.0)
        if _is_valid_png(out_path):
            return True, f"Native stream frame saved: {out_path}"

        detail = err2 or err or f"exit code {rc2 or rc}"
        return False, f"Native frame grab failed: {detail}"
    finally:
        try:
            ts_path.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            tmp_dir.rmdir()
        except OSError:
            pass


def _is_valid_png(path: Path) -> bool:
    try:
        if not path.exists() or path.stat().st_size < 16:
            return False
        with open(path, "rb") as fp:
            return fp.read(8) == b"\x89PNG\r\n\x1a\n"
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Zero-CPU Direct Stream Recorder (writes live stream to temp TS + audio log)
# ---------------------------------------------------------------------------
class DirectStreamRecorder:
    """Records live Silent USB Direct HEVC + AAC-ELD packets with ~0% CPU.

    Matches the ``RecordingSession`` lifecycle interface (``is_recording``,
    ``last_error``, ``output_path``, ``stop() -> Optional[Path]``) so ``app.py``
    can stop and finalize it cleanly on ``RecordStopWorker``.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = False
        self._ffmpeg_exe: Optional[Path] = None
        self._output_path: Optional[Path] = None
        self._tmp_dir: Optional[Path] = None
        self._ts_path: Optional[Path] = None
        self._aud_path: Optional[Path] = None
        self._ts_fp = None
        self._aud_fp = None
        self._ts_writer: Optional[_HevcTsWriter] = None
        self._base_ts: Optional[float] = None
        self._video_frames = 0
        self._audio_frames = 0
        self._started_on_key = False
        self._last_error: str = ""
        self._write_error: str = ""
        self._ffmpeg_procs: List[subprocess.Popen] = []
        self._write_queue: Optional[queue.Queue] = None
        self._writer_thread: Optional[threading.Thread] = None

    def cancel_remux(self) -> None:
        """Terminate any active FFmpeg remux subprocess cleanly."""
        for proc in list(self._ffmpeg_procs):
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        proc.kill()
            except Exception:
                pass

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._active

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def output_path(self) -> Optional[Path]:
        return self._output_path

    def start(
        self,
        captures_dir: Path,
        ffmpeg_exe: Path,
        seed_gop: Optional[List[Tuple[float, bool, bytes]]] = None,
        seed_audio: Optional[List[Tuple[float, bytes]]] = None,
    ) -> Tuple[bool, str]:
        """Start recording directly from incoming CoreDevice video/audio frames.

        If ``seed_gop`` (from the replay buffer's latest IDR) is provided, the
        recording starts immediately on frame 0 without waiting for the next IDR.
        """
        with self._lock:
            if self._active:
                return False, "Direct recording is already active."
            self._last_error = ""
            self._write_error = ""
            captures_dir.mkdir(parents=True, exist_ok=True)
            ts_str = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
            out_path = captures_dir / f"record_{ts_str}.mp4"
            tmp_dir = Path(tempfile.mkdtemp(prefix="airplay_drec_"))
            ts_path = tmp_dir / "live.ts"
            aud_path = tmp_dir / "live.aud"
            ts_fp = None
            aud_fp = None
            try:
                ts_fp = open(ts_path, "wb")
                aud_fp = open(aud_path, "wb")
                ts_writer = _HevcTsWriter(ts_fp)
                base_ts: Optional[float] = None
                video_frames = 0
                audio_frames = 0
                started_on_key = False

                # Seed with the latest IDR GOP (if available) so recording starts instantly.
                if seed_gop:
                    for ts, is_key, au in seed_gop:
                        if not au:
                            continue
                        if not started_on_key:
                            if not is_key:
                                continue
                            started_on_key = True
                            base_ts = ts
                        pts_90k = max(0, int(round((ts - base_ts) * 90000.0)))
                        ts_writer.write_frame(au, is_key, pts_90k)
                        video_frames += 1

                if seed_audio and started_on_key:
                    for ts, aac_bytes in seed_audio:
                        if not aac_bytes:
                            continue
                        aud_fp.write(struct.pack("<dI", ts, len(aac_bytes)))
                        aud_fp.write(aac_bytes)
                        audio_frames += 1
            except OSError as exc:
                for fp in (ts_fp, aud_fp):
                    if fp is not None:
                        try:
                            fp.close()
                        except OSError:
                            pass
                self._cleanup_dir(tmp_dir)
                self._active = False
                self._last_error = f"Could not initialize recording files: {exc}"
                return False, self._last_error

            self._ffmpeg_exe = ffmpeg_exe
            self._output_path = out_path
            self._tmp_dir = tmp_dir
            self._ts_path = ts_path
            self._aud_path = aud_path
            self._ts_fp = ts_fp
            self._aud_fp = aud_fp
            self._ts_writer = ts_writer
            self._base_ts = base_ts
            self._video_frames = video_frames
            self._audio_frames = audio_frames
            self._started_on_key = started_on_key
            write_q: queue.Queue = queue.Queue(maxsize=512)
            self._write_queue = write_q
            self._active = True
            writer_thread = threading.Thread(
                target=self._writer_loop,
                args=(write_q,),
                name="DirectStreamWriter",
                daemon=True,
            )
            self._writer_thread = writer_thread
            writer_thread.start()

            return True, f"Direct stream recording started -> {out_path.name}"

    def _writer_loop(self, write_q: queue.Queue) -> None:
        """Consume queued HEVC/AAC-ELD packets off the RTP receive loop and write to disk."""
        while True:
            item = write_q.get()
            try:
                if item is None:
                    return
                kind = item[0]
                if kind == "v":
                    _, now, is_key, au_bytes = item
                    if not self._started_on_key:
                        if not is_key:
                            continue
                        self._started_on_key = True
                        self._base_ts = now
                    ts_writer = self._ts_writer
                    if ts_writer is None or self._base_ts is None:
                        continue
                    pts_90k = max(0, int(round((now - self._base_ts) * 90000.0)))
                    try:
                        ts_writer.write_frame(au_bytes, is_key, pts_90k)
                        self._video_frames += 1
                    except OSError as exc:
                        with self._lock:
                            self._write_error = f"Disk write error during recording: {exc}"
                            self._last_error = self._write_error
                            self._active = False
                        return
                elif kind == "a":
                    _, now, aac_bytes = item
                    aud_fp = self._aud_fp
                    if aud_fp is None or not self._started_on_key:
                        continue
                    try:
                        aud_fp.write(struct.pack("<dI", now, len(aac_bytes)))
                        aud_fp.write(aac_bytes)
                        self._audio_frames += 1
                    except OSError:
                        pass
            finally:
                write_q.task_done()

    def flush(self) -> None:
        """Wait until all currently queued packets have been processed by the writer thread."""
        with self._lock:
            write_q = self._write_queue
        if write_q is not None:
            write_q.join()

    def push_video(
        self,
        au_bytes: bytes,
        is_key: bool,
        ts: Optional[float] = None,
    ) -> None:
        if not au_bytes:
            return
        now = time.monotonic() if ts is None else ts
        with self._lock:
            if not self._active or self._write_queue is None:
                return
            write_q = self._write_queue
        try:
            write_q.put_nowait(("v", now, bool(is_key), au_bytes))
        except queue.Full:
            pass

    def push_audio(self, aac_bytes: bytes, ts: Optional[float] = None) -> None:
        if not aac_bytes:
            return
        now = time.monotonic() if ts is None else ts
        with self._lock:
            if not self._active or self._write_queue is None:
                return
            write_q = self._write_queue
        try:
            write_q.put_nowait(("a", now, aac_bytes))
        except queue.Full:
            pass

    def stop(self) -> Optional[Path]:
        """Stop capturing and remux temp files into the final MP4 (``-c:v copy``)."""
        with self._lock:
            if not self._active and self._ts_fp is None and self._aud_fp is None and self._tmp_dir is None:
                return None
            self._active = False
            write_q = self._write_queue
            self._write_queue = None
            writer_thread = self._writer_thread
            self._writer_thread = None

        if write_q is not None:
            try:
                write_q.put(None, timeout=2.0)
            except queue.Full:
                pass
        if writer_thread is not None and writer_thread.is_alive():
            writer_thread.join(timeout=15.0)

        with self._lock:
            ts_fp = self._ts_fp
            aud_fp = self._aud_fp
            self._ts_fp = None
            self._aud_fp = None
            self._ts_writer = None
            ffmpeg_exe = self._ffmpeg_exe
            out_path = self._output_path
            tmp_dir = self._tmp_dir
            self._tmp_dir = None
            ts_path = self._ts_path
            aud_path = self._aud_path
            base_ts = self._base_ts
            v_frames = self._video_frames
            a_frames = self._audio_frames
            write_err = self._write_error
            self._write_error = ""

        for fp in (ts_fp, aud_fp):
            if fp is not None:
                try:
                    fp.flush()
                    fp.close()
                except OSError:
                    pass

        try:
            if write_err:
                self._last_error = write_err
                return None

            if v_frames == 0 or ts_path is None or out_path is None or ffmpeg_exe is None:
                self._last_error = "No video frames were captured during recording."
                return None

            mka_path: Optional[Path] = None
            if a_frames > 0 and aud_path is not None and base_ts is not None and tmp_dir is not None:
                cand_mka = tmp_dir / "live.mka"
                if write_aac_eld_mka(_iter_spooled_audio(aud_path), base_ts, cand_mka) > 0:
                    mka_path = cand_mka

            ok, msg = _remux_ts_and_mka_to_mp4(
                ffmpeg_exe,
                ts_path,
                mka_path,
                out_path,
                timeout_sec=180.0,
                proc_holder=self._ffmpeg_procs,
            )
            if ok:
                self._last_error = ""
                return out_path
            self._last_error = msg
            return None
        finally:
            if tmp_dir is not None:
                self._cleanup_dir(tmp_dir)

    @staticmethod
    def _cleanup_dir(tmp_dir: Path) -> None:
        try:
            for child in tmp_dir.iterdir():
                try:
                    child.unlink(missing_ok=True)
                except OSError:
                    pass
            tmp_dir.rmdir()
        except OSError:
            pass


def _iter_spooled_audio(aud_path: Path) -> Iterator[Tuple[float, bytes]]:
    try:
        with open(aud_path, "rb") as fp:
            while True:
                hdr = fp.read(12)
                if len(hdr) < 12:
                    break
                ts, length = struct.unpack("<dI", hdr)
                if length <= 0 or length > 1024 * 1024:
                    break
                payload = fp.read(length)
                if len(payload) < length:
                    break
                yield (ts, payload)
    except OSError:
        pass


def _read_spooled_audio(aud_path: Path) -> List[Tuple[float, bytes]]:
    return list(_iter_spooled_audio(aud_path))
