"""Silent USB Direct engine using Apple CoreDevice DisplayService (native HEVC + AAC-ELD) + in-process GStreamer."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
from dataclasses import dataclass, field
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Optional
import uuid

from packaging.version import InvalidVersion, Version
from PySide6.QtCore import QThread, Signal

from engine_installer import build_uxplay_env, find_uxplay_executable
from stream_muxer import CompressedReplayBuffer, DirectStreamRecorder
from win32_helpers import boost_current_thread_priority
from pymobiledevice3 import usbmux
from pymobiledevice3.exceptions import (
    AlreadyMountedError,
    ConnectionFailedToUsbmuxdError,
    CoreDeviceError,
    DeveloperModeIsNotEnabledError,
    DeviceNotFoundError,
    DeviceVersionNotSupportedError,
    NotPairedError,
    PairingError,
    PasswordRequiredError,
    UserDeniedPairingError,
)
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.remote.core_device.device_info import DeviceInfoService, select_display
from pymobiledevice3.remote.core_device.display_service import (
    MEDIA_IN_USE_MESSAGE,
    VIDEO_STREAM_MIN_VERSION,
    DisplayService,
    is_media_in_use_error,
)
from pymobiledevice3.remote.core_device.rtp import (
    extend_sequence,
    rtcp_pli,
    rtcp_receiver_report,
    rtcp_sdes,
    rtp_payload,
)
from pymobiledevice3.remote.core_device.screen_stream import (
    depacketize_hevc,
    hevc_codec_string_from_sps,
    is_key_nal,
    open_media_receiver,
)
from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
from pymobiledevice3.services.amfi import AmfiService
from pymobiledevice3.services.mobile_image_mounter import auto_mount

ANNEX_B_START_CODE = b"\x00\x00\x00\x01"
_HEVC_NAL_VPS = 32
_HEVC_NAL_SPS = 33
_HEVC_NAL_PPS = 34

_STALL_TIMEOUT_SECS = 8.0
_PLI_MIN_INTERVAL_SECS = 0.5


# ── Configuration ─────────────────────────────────────────────────────────────


@dataclass
class UsbQuickTimeConfig:
    base_dir: Path
    uxplay_exe: Optional[Path] = None
    resolution_key: str = "4k_supersampled"
    decoder_key: str = "nvdec"
    force_avdec: bool = False
    enable_audio: bool = True
    low_latency_audio: bool = True
    serial: Optional[str] = None
    restrict_devices: bool = False
    allowed_device_ids: list[str] = field(default_factory=list)


# ── In-Process GStreamer 1.26.2 Direct Hardware Pipeline (ctypes appsrc) ─────


class _GError(ctypes.Structure):
    _fields_ = [
        ("domain", ctypes.c_uint32),
        ("code", ctypes.c_int),
        ("message", ctypes.c_char_p),
    ]


class _GstLib:
    """Thread-safe singleton loader for bundled GStreamer 1.26.2 C libraries."""

    _lock = threading.Lock()
    _instance: Optional["_GstLib"] = None

    def __init__(self, bin_dir: Path) -> None:
        bin_dir = bin_dir.resolve()
        self._dll_dir = os.add_dll_directory(str(bin_dir)) if hasattr(os, "add_dll_directory") else None
        self.gst = ctypes.CDLL(str(bin_dir / "libgstreamer-1.0-0.dll"))
        self.gstapp = ctypes.CDLL(str(bin_dir / "libgstapp-1.0-0.dll"))
        self.glib = ctypes.CDLL(str(bin_dir / "libglib-2.0-0.dll"))

        self.gst.gst_init(None, None)

        self.gst.gst_parse_launch.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.POINTER(_GError))]
        self.gst.gst_parse_launch.restype = ctypes.c_void_p

        self.gst.gst_bin_get_by_name.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        self.gst.gst_bin_get_by_name.restype = ctypes.c_void_p

        self.gst.gst_element_set_state.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.gst.gst_element_set_state.restype = ctypes.c_int

        self.gst.gst_element_get_state.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_uint64,
        ]
        self.gst.gst_element_get_state.restype = ctypes.c_int

        self.gst.gst_element_get_bus.argtypes = [ctypes.c_void_p]
        self.gst.gst_element_get_bus.restype = ctypes.c_void_p

        self.gst.gst_bus_pop_filtered.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        self.gst.gst_bus_pop_filtered.restype = ctypes.c_void_p

        self.gst.gst_message_parse_error.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.POINTER(_GError)),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        self.gst.gst_message_parse_error.restype = None

        self.gst.gst_buffer_new_allocate.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
        self.gst.gst_buffer_new_allocate.restype = ctypes.c_void_p

        self.gst.gst_buffer_fill.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t]
        self.gst.gst_buffer_fill.restype = ctypes.c_size_t

        self.gst.gst_object_unref.argtypes = [ctypes.c_void_p]
        self.gst.gst_mini_object_unref.argtypes = [ctypes.c_void_p]

        self.gstapp.gst_app_src_push_buffer.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.gstapp.gst_app_src_push_buffer.restype = ctypes.c_int

        self.gstapp.gst_app_src_end_of_stream.argtypes = [ctypes.c_void_p]
        self.gstapp.gst_app_src_end_of_stream.restype = ctypes.c_int

        self.glib.g_error_free.argtypes = [ctypes.POINTER(_GError)]
        self.glib.g_free.argtypes = [ctypes.c_void_p]

    @classmethod
    def get(cls, base_dir: Path, uxplay_exe: Optional[Path] = None) -> "_GstLib":
        with cls._lock:
            if cls._instance is not None:
                return cls._instance
            base_resolved = base_dir.resolve()
            exe = uxplay_exe.resolve() if uxplay_exe else find_uxplay_executable(base_resolved)
            if not exe or not exe.is_file():
                raise FileNotFoundError(
                    "Bundled GStreamer runtime not found under ./bin/uxplay/bin/."
                )
            env = build_uxplay_env(exe)
            for key, val in env.items():
                if key.startswith("GST_") or key == "PATH":
                    os.environ[key] = val
            cls._instance = cls(exe.parent)
            return cls._instance


class DirectGStreamerBridge:
    """Zero-copy in-process GStreamer 1.26.2 HEVC video + AAC-ELD WASAPI audio bridge."""

    GST_STATE_NULL = 1
    GST_STATE_READY = 2
    GST_STATE_PLAYING = 4
    GST_MESSAGE_ERROR = 1 << 1

    def __init__(
        self,
        base_dir: Path,
        uxplay_exe: Optional[Path],
        decoder_key: str,
        force_avdec: bool,
        enable_audio: bool,
        low_latency_audio: bool,
        log_cb: Callable[[str], None],
    ) -> None:
        self._gst = _GstLib.get(base_dir, uxplay_exe)
        self._log = log_cb
        self.decoder_key = decoder_key
        self.use_avdec = force_avdec
        self.enable_audio = enable_audio
        self.low_latency_audio = low_latency_audio

        self._v_pipe: Optional[int] = None
        self._v_src: Optional[int] = None
        self._v_bus: Optional[int] = None
        self._v_candidates: list[tuple[str, str, bool]] = []
        self._v_candidate_idx: int = -1

        self._a_pipe: Optional[int] = None
        self._a_src: Optional[int] = None
        self._a_bus: Optional[int] = None
        self._audio_candidates: list[tuple[str, str, str, str]] = []
        self._audio_candidate_idx: int = -1
        self._audio_disabled_on_err = False
        self._lock = threading.Lock()

    def _video_decoder_candidates(self) -> list[tuple[str, str, bool]]:
        if self.use_avdec:
            return [("Software (avdec_h265)", "avdec_h265 max-threads=4", True)]
        if self.decoder_key == "d3d11":
            return [
                ("Direct3D 11 HW (d3d11h265dec)", "d3d11h265dec qos=false", False),
                ("Software (avdec_h265)", "avdec_h265 max-threads=4", True),
            ]
        return [
            ("NVIDIA NVDEC Zero-Delay (nvh265dec)", "nvh265dec max-display-delay=0 qos=false", False),
            ("Direct3D 11 HW (d3d11h265dec)", "d3d11h265dec qos=false", False),
            ("Software (avdec_h265)", "avdec_h265 max-threads=4", True),
        ]

    def _build_audio_candidates(self) -> list[tuple[str, str, str, str]]:
        sinks: list[tuple[str, str]] = []
        if self.low_latency_audio:
            sinks.append(
                (
                    "WASAPI2 Low-Latency",
                    "wasapi2sink low-latency=true sync=false",
                )
            )
        sinks.append(("WASAPI2 Standard", "wasapi2sink sync=false"))
        sinks.append(("WASAPI Legacy", "wasapisink sync=false"))
        decoders = [
            ("FDK-AAC ELD", "fdkaacdec"),
            ("FFmpeg AAC", "avdec_aac"),
        ]
        return [
            (dec_label, dec_elem, sink_label, sink_elem)
            for dec_label, dec_elem in decoders
            for sink_label, sink_elem in sinks
        ]

    def _launch_pipeline(self, desc: str, src_name: bytes) -> tuple[int, int, int]:
        err_ptr = ctypes.POINTER(_GError)()
        pipe = self._gst.gst.gst_parse_launch(desc.encode("utf-8"), ctypes.byref(err_ptr))
        if err_ptr:
            try:
                msg = (err_ptr.contents.message or b"").decode("utf-8", errors="replace")
            finally:
                self._gst.glib.g_error_free(err_ptr)
            if pipe:
                self._gst.gst.gst_object_unref(pipe)
            raise RuntimeError(f"GStreamer pipeline failed: {msg or 'unknown parse error'}")
        if not pipe:
            raise RuntimeError("GStreamer pipeline failed: unknown parse error")

        src = self._gst.gst.gst_bin_get_by_name(pipe, src_name)
        bus = self._gst.gst.gst_element_get_bus(pipe)
        if not src:
            self._gst.gst.gst_object_unref(pipe)
            if bus:
                self._gst.gst.gst_object_unref(bus)
            raise RuntimeError(f"Could not find GStreamer element '{src_name.decode()}'")

        for target_state, state_name in (
            (self.GST_STATE_READY, "READY"),
            (self.GST_STATE_PLAYING, "PLAYING"),
        ):
            ret = self._gst.gst.gst_element_set_state(pipe, target_state)
            if ret == 0:  # GST_STATE_CHANGE_FAILURE
                err_text = self._pop_bus_error(bus) or f"state change to {state_name} failed"
                self._teardown_pipeline_locked(pipe, src, bus)
                raise RuntimeError(err_text)

        immediate_err = self._pop_bus_error(bus)
        if immediate_err:
            self._teardown_pipeline_locked(pipe, src, bus)
            raise RuntimeError(immediate_err)
        return int(pipe), int(src), int(bus)

    def _pop_bus_error(self, bus: Optional[int]) -> Optional[str]:
        if not bus:
            return None
        msg = self._gst.gst.gst_bus_pop_filtered(bus, self.GST_MESSAGE_ERROR)
        if not msg:
            return None
        try:
            err_ptr = ctypes.POINTER(_GError)()
            dbg_ptr = ctypes.c_void_p(0)
            self._gst.gst.gst_message_parse_error(msg, ctypes.byref(err_ptr), ctypes.byref(dbg_ptr))
            text = ""
            if err_ptr:
                text = (err_ptr.contents.message or b"").decode("utf-8", errors="replace")
                self._gst.glib.g_error_free(err_ptr)
            if dbg_ptr.value:
                self._gst.glib.g_free(dbg_ptr)
            return text or "GStreamer pipeline error"
        finally:
            self._gst.gst.gst_mini_object_unref(msg)

    def _start_video_locked(self, start_index: int = 0) -> bool:
        self._stop_video_locked()
        if not self._v_candidates or start_index == 0:
            self._v_candidates = self._video_decoder_candidates()
        last_exc: Optional[Exception] = None
        for idx in range(start_index, len(self._v_candidates)):
            dec_label, dec_elem, is_sw = self._v_candidates[idx]
            desc = (
                "appsrc name=vsrc is-live=true format=time do-timestamp=true block=false stream-type=stream "
                "caps=video/x-h265,stream-format=byte-stream,alignment=au ! "
                f"h265parse config-interval=-1 ! {dec_elem} ! "
                "queue max-size-buffers=2 max-size-bytes=0 max-size-time=0 leaky=downstream ! "
                "d3d11videosink name=vsink sync=false qos=false max-lateness=-1 "
                "enable-last-sample=false sampling-method=anisotropic"
            )
            try:
                self._v_pipe, self._v_src, self._v_bus = self._launch_pipeline(desc, b"vsrc")
                self._v_candidate_idx = idx
                self.use_avdec = is_sw
                self._log(f"[USB Direct] In-process GStreamer HEVC ready ({dec_label} → D3D11 Anisotropic).")
                return is_sw
            except Exception as exc:
                last_exc = exc
                self._log(f"[USB Direct] {dec_label} init failed ({exc}) — trying next decoder...")
        raise RuntimeError(f"All HEVC video decoders failed: {last_exc}")

    def start_video(self) -> bool:
        """Start the zero-delay HEVC video pipeline; returns True only if software avdec_h265 was used."""
        with self._lock:
            self._v_candidates = self._video_decoder_candidates()
            return self._start_video_locked(0)

    def switch_to_next_video_decoder(self) -> tuple[bool, bool]:
        """Advance to the next video decoder candidate; returns (switched, is_software)."""
        with self._lock:
            next_idx = self._v_candidate_idx + 1
            if next_idx >= len(self._v_candidates):
                return False, self.use_avdec
            is_sw = self._start_video_locked(next_idx)
            return True, is_sw

    def switch_to_software_video(self) -> None:
        self.use_avdec = True
        self.start_video()

    def _start_audio_locked(self, start_index: int = 0) -> bool:
        self._stop_audio_locked()
        if not self._audio_candidates or start_index == 0:
            self._audio_candidates = self._build_audio_candidates()
        for idx in range(start_index, len(self._audio_candidates)):
            dec_label, dec_elem, sink_label, sink_elem = self._audio_candidates[idx]
            desc = (
                "appsrc name=asrc is-live=true format=time do-timestamp=true block=false stream-type=stream "
                "caps=audio/mpeg,mpegversion=4,stream-format=raw,codec_data=(buffer)f8e64000,rate=48000,channels=2 ! "
                f"{dec_elem} ! "
                "queue max-size-buffers=6 max-size-bytes=0 max-size-time=0 leaky=downstream ! "
                f"audioconvert ! audioresample ! {sink_elem}"
            )
            try:
                self._a_pipe, self._a_src, self._a_bus = self._launch_pipeline(desc, b"asrc")
                self._audio_candidate_idx = idx
                self._audio_disabled_on_err = False
                self._log(f"[USB Direct] Audio pipeline ready (48kHz AAC-ELD {dec_label} → {sink_label}).")
                return True
            except Exception as exc:
                self._log(f"[USB Direct] Audio ({dec_label} → {sink_label}) unavailable ({exc}), trying fallback...")
        self._audio_disabled_on_err = True
        self._log("[USB Direct] Continuing video-only (AAC-ELD / WASAPI audio unavailable).")
        return False

    def start_audio(self) -> None:
        """Start independent non-blocking 48 kHz stereo AAC-ELD → WASAPI audio pipeline."""
        if not self.enable_audio:
            return
        with self._lock:
            self._audio_disabled_on_err = False
            self._start_audio_locked(0)

    def push_video(self, data: bytes) -> bool:
        """Push an Annex-B HEVC access unit directly into video appsrc."""
        if not data:
            return False
        with self._lock:
            src = self._v_src
            if not src:
                return False
            size = len(data)
            buf = self._gst.gst.gst_buffer_new_allocate(None, size, None)
            if not buf:
                return False
            self._gst.gst.gst_buffer_fill(buf, 0, data, size)
            flow = self._gst.gstapp.gst_app_src_push_buffer(src, buf)
            return flow == 0  # GST_FLOW_OK

    def push_audio(self, data: bytes) -> None:
        """Push one raw AAC-ELD access unit into independent audio appsrc."""
        if not data:
            return
        with self._lock:
            if self._audio_disabled_on_err:
                return
            src = self._a_src
            if not src:
                return
            size = len(data)
            buf = self._gst.gst.gst_buffer_new_allocate(None, size, None)
            if not buf:
                return
            self._gst.gst.gst_buffer_fill(buf, 0, data, size)
            flow = self._gst.gstapp.gst_app_src_push_buffer(src, buf)
            if flow != 0:
                if self._audio_candidate_idx + 1 < len(self._audio_candidates):
                    self._log(f"[USB Direct] Audio push failed (flow={flow}) — trying fallback...")
                    self._start_audio_locked(self._audio_candidate_idx + 1)
                else:
                    self._audio_disabled_on_err = True

    def poll_video_error(self) -> Optional[str]:
        with self._lock:
            return self._pop_bus_error(self._v_bus)

    def poll_audio_error(self) -> Optional[str]:
        with self._lock:
            err = self._pop_bus_error(self._a_bus)
            if err and not self._audio_disabled_on_err:
                if self._audio_candidate_idx + 1 < len(self._audio_candidates):
                    self._log(f"[USB Direct] Audio pipeline error ({err}) — switching to fallback...")
                    self._start_audio_locked(self._audio_candidate_idx + 1)
                else:
                    self._audio_disabled_on_err = True
                    self._log(f"[USB Direct] Audio warning (video unaffected): {err}")
            return err

    def _teardown_pipeline_locked(
        self, pipe: Optional[int], src: Optional[int], bus: Optional[int]
    ) -> None:
        if src:
            with contextlib.suppress(Exception):
                self._gst.gstapp.gst_app_src_end_of_stream(src)
        if pipe:
            with contextlib.suppress(Exception):
                self._gst.gst.gst_element_set_state(pipe, self.GST_STATE_NULL)
        for handle in (bus, src, pipe):
            if handle:
                with contextlib.suppress(Exception):
                    self._gst.gst.gst_object_unref(handle)

    def _stop_video_locked(self) -> None:
        self._teardown_pipeline_locked(self._v_pipe, self._v_src, self._v_bus)
        self._v_pipe = None
        self._v_src = None
        self._v_bus = None

    def _stop_audio_locked(self) -> None:
        self._teardown_pipeline_locked(self._a_pipe, self._a_src, self._a_bus)
        self._a_pipe = None
        self._a_src = None
        self._a_bus = None

    def stop(self) -> None:
        with self._lock:
            self._stop_video_locked()
            self._stop_audio_locked()


def _boost_thread_priority() -> None:
    """Raise current Win32 worker thread priority to ABOVE_NORMAL for low-jitter streaming."""
    boost_current_thread_priority(1)


class HevcRtpReassembler:
    """Stateful RFC 7798 RTP/HEVC depacketizer with packet-loss and marker-loss recovery."""

    def __init__(self) -> None:
        self.cached_vps: Optional[bytes] = None
        self.cached_sps: Optional[bytes] = None
        self.cached_pps: Optional[bytes] = None
        self.waiting_for_key: bool = True
        self.last_seq: Optional[int] = None
        self.current_ts: Optional[int] = None
        self.v_highest_seq: int = 0
        self.fu_buffer: bytearray = bytearray()
        self.current_au: list[bytes] = []
        self.au_is_key: bool = False
        self.last_au_is_key: bool = False
        self.au_corrupt: bool = False
        self.codec_str: Optional[str] = None

    def feed_packet(self, data: bytes) -> tuple[Optional[bytes], bool, Optional[str]]:
        """Process one RTP packet; return (annex_b_au_or_none, need_pli, new_codec_str)."""
        self.last_au_is_key = False
        payload = rtp_payload(data)
        if payload is None:
            return None, False, None

        marker = (data[1] >> 7) & 1
        seq = int.from_bytes(data[2:4], "big")
        rtp_ts = int.from_bytes(data[4:8], "big")
        self.v_highest_seq = extend_sequence(self.v_highest_seq, seq)

        if self.last_seq is not None and (
            seq == self.last_seq or ((seq - self.last_seq) & 0xFFFF) >= 0x8000
        ):
            if self.current_ts is not None and rtp_ts == self.current_ts:
                self.au_corrupt = True
            return None, False, None

        need_pli = False
        new_codec: Optional[str] = None

        if self.current_ts is not None and rtp_ts != self.current_ts:
            # Previous frame never received its marker packet — discard it cleanly before the new AU.
            self.waiting_for_key = True
            need_pli = True
            self.current_au = []
            self.fu_buffer.clear()
            self.au_is_key = False
            self.au_corrupt = False

        same_au = self.current_ts is not None and rtp_ts == self.current_ts
        self.current_ts = rtp_ts

        if self.last_seq is not None and seq != ((self.last_seq + 1) & 0xFFFF):
            self.fu_buffer.clear()
            if same_au:
                self.au_corrupt = True
            else:
                self.waiting_for_key = True
                need_pli = True
        self.last_seq = seq

        if (
            len(payload) >= 3
            and ((payload[0] >> 1) & 0x3F) == 49
            and not (payload[2] & 0x80)
            and not self.fu_buffer
        ):
            self.au_corrupt = True

        if not self.au_corrupt:
            nals: list[bytes] = []
            if not (len(payload) >= 2 and ((payload[0] >> 1) & 0x3F) == 49 and len(payload) < 3):
                depacketize_hevc(payload, self.fu_buffer, nals)
            for nal in nals:
                if not nal:
                    continue
                nt = (nal[0] >> 1) & 0x3F
                if nt == _HEVC_NAL_VPS:
                    self.cached_vps = nal
                elif nt == _HEVC_NAL_PPS:
                    self.cached_pps = nal
                elif nt == _HEVC_NAL_SPS:
                    self.cached_sps = nal
                    if self.codec_str is None:
                        with contextlib.suppress(Exception):
                            self.codec_str = hevc_codec_string_from_sps(nal)
                            new_codec = self.codec_str
                if is_key_nal(nt):
                    self.au_is_key = True
                self.current_au.append(nal)

        out_bytes: Optional[bytes] = None
        if marker:
            if self.au_corrupt:
                self.waiting_for_key = True
                need_pli = True
            elif self.current_au:
                if self.waiting_for_key and not self.au_is_key:
                    need_pli = True
                else:
                    if self.au_is_key:
                        self.waiting_for_key = False
                    out_nals = self.current_au
                    if self.au_is_key and self.cached_vps and self.cached_sps and self.cached_pps:
                        present_types = {(n[0] >> 1) & 0x3F for n in self.current_au if n}
                        prefix: list[bytes] = []
                        if _HEVC_NAL_VPS not in present_types:
                            prefix.append(self.cached_vps)
                        if _HEVC_NAL_SPS not in present_types:
                            prefix.append(self.cached_sps)
                        if _HEVC_NAL_PPS not in present_types:
                            prefix.append(self.cached_pps)
                        if prefix:
                            out_nals = prefix + self.current_au
                    out_bytes = b"".join(ANNEX_B_START_CODE + n for n in out_nals)
                    self.last_au_is_key = bool(self.au_is_key)

            self.current_au = []
            self.fu_buffer.clear()
            self.au_is_key = False
            self.au_corrupt = False
            self.current_ts = None

        return out_bytes, need_pli, new_codec


# ── Asynchronous Qt Worker (Drop-in Signal Compatible with UxPlayWorker) ──────


class UsbQuickTimeWorker(QThread):
    """Streams native HEVC + AAC-ELD over stock Apple USB via pymobiledevice3 CoreDevice DisplayService."""

    log_line = Signal(str)
    status_changed = Signal(str)
    fps_updated = Signal(float)
    error_occurred = Signal(str)
    device_connected = Signal(str, str)  # (serial, product_name)
    device_seen = Signal(str, str)       # compatibility alias for app.py
    process_started = Signal(int)        # emits os.getpid() when D3D11 sink is active
    avdec_fallback_triggered = Signal()
    stopped = Signal()

    def __init__(self, config: UsbQuickTimeConfig, parent=None) -> None:
        super().__init__(parent)
        self.config = config
        self._stop_requested = False
        self._loop_lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._setup_task: Optional[asyncio.Task[Any]] = None
        self._replay_buffer = CompressedReplayBuffer(max_duration_sec=25.0)
        self._direct_recorder = DirectStreamRecorder()
        self._stream_lock = threading.Lock()

    @property
    def direct_recorder(self) -> DirectStreamRecorder:
        return self._direct_recorder

    @property
    def is_direct_recording(self) -> bool:
        return self._direct_recorder.is_recording

    def has_buffered_video(self) -> bool:
        return self._replay_buffer.has_video

    def snapshot_replay(
        self, duration_sec: float = 20.0
    ) -> tuple[list[tuple[float, bool, bytes]], list[tuple[float, bytes]]]:
        return self._replay_buffer.snapshot(duration_sec)

    def snapshot_latest_gop(self) -> list[tuple[float, bool, bytes]]:
        return self._replay_buffer.snapshot_latest_gop()

    def start_direct_recording(
        self, captures_dir: Path, ffmpeg_exe: Path
    ) -> tuple[bool, str]:
        with self._stream_lock:
            seed_gop, seed_audio = self._replay_buffer.snapshot_latest_gop_with_audio()
            return self._direct_recorder.start(
                captures_dir,
                ffmpeg_exe,
                seed_gop=seed_gop,
                seed_audio=seed_audio,
            )

    def stop_direct_recording(self) -> Optional[Path]:
        return self._direct_recorder.stop()

    def request_stop(self) -> None:
        self._stop_requested = True
        with self._loop_lock:
            loop = self._loop
            ev = self._stop_event
            setup_task = self._setup_task
        if loop is not None and not loop.is_closed():
            def _cancel_and_signal() -> None:
                if ev is not None:
                    ev.set()
                if setup_task is not None and not setup_task.done():
                    setup_task.cancel()

            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_cancel_and_signal)

    async def _await_cancellable(self, coro: Any) -> Any:
        task = asyncio.create_task(coro)
        with self._loop_lock:
            self._setup_task = task
        try:
            if self._stop_requested and not task.done():
                task.cancel()
            return await task
        finally:
            with self._loop_lock:
                if self._setup_task is task:
                    self._setup_task = None

    async def _sleep_or_stop(self, seconds: float) -> bool:
        """Sleep up to *seconds*, returning True early if stop was requested."""
        if self._stop_requested or self._stop_event is None:
            return True
        if self._stop_event.is_set():
            return True
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
            return True
        except asyncio.TimeoutError:
            return self._stop_requested

    def run(self) -> None:
        _boost_thread_priority()

        try:
            _GstLib.get(self.config.base_dir, self.config.uxplay_exe)
        except Exception as exc:
            msg = f"Bundled GStreamer runtime unavailable: {exc}"
            self.log_line.emit(f"[USB Direct] {msg}")
            self.error_occurred.emit(msg)
            self.status_changed.emit("Offline")
            self.stopped.emit()
            return

        self.log_line.emit(
            "[USB Direct] Silent USB Direct active (iOS 27+ CoreDevice DisplayService) — zero AirPlay, zero Bonjour, zero mirroring badge."
        )
        self.status_changed.emit("Waiting for iPhone...")

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        stop_event = asyncio.Event()
        with self._loop_lock:
            self._loop = loop
            self._stop_event = stop_event
            if self._stop_requested:
                stop_event.set()

        try:
            loop.run_until_complete(self._async_main())
        except Exception as exc:
            if not self._stop_requested:
                self.log_line.emit(f"[USB Direct] Worker exited with error: {exc}")
        finally:
            with self._loop_lock:
                self._loop = None
                self._stop_event = None
            with contextlib.suppress(Exception):
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            with contextlib.suppress(Exception):
                loop.close()

        self.status_changed.emit("Offline")
        self.stopped.emit()

    async def _async_main(self) -> None:
        last_hint = ""
        while not self._stop_requested:
            # 1. Poll usbmuxd for USB-connected iOS device
            try:
                devices = await usbmux.list_devices()
            except ConnectionFailedToUsbmuxdError:
                if last_hint != "usbmuxd":
                    last_hint = "usbmuxd"
                    self.status_changed.emit("Waiting for iPhone...")
                    self.log_line.emit(
                        "[USB Direct] Apple Mobile Device Service (usbmuxd) is not running — open the 'Apple Devices' app once and keep iPhone plugged in."
                    )
                await self._sleep_or_stop(2.0)
                continue
            except Exception as exc:
                if last_hint != f"mux:{exc}":
                    last_hint = f"mux:{exc}"
                    self.log_line.emit(f"[USB Direct] USB discovery error ({exc}) — retrying...")
                await self._sleep_or_stop(2.0)
                continue

            usb_devs = [d for d in devices if getattr(d, "connection_type", "") == "USB"]
            if self.config.serial:
                usb_devs = [d for d in usb_devs if d.serial == self.config.serial]
            if not usb_devs:
                if last_hint != "plug":
                    last_hint = "plug"
                    self.status_changed.emit("Waiting for iPhone...")
                    self.log_line.emit(
                        "[USB Direct] Waiting for iPhone over USB-C (unlock iPhone & plug in cable)..."
                    )
                await self._sleep_or_stop(1.0)
                continue

            if self.config.restrict_devices and self.config.allowed_device_ids:
                allowed = {
                    dev_id.strip().lower()
                    for dev_id in self.config.allowed_device_ids
                    if dev_id.strip()
                }
                trusted_devs = [d for d in usb_devs if d.serial.strip().lower() in allowed]
                if not trusted_devs:
                    blocked_serial = usb_devs[0].serial
                    if last_hint != f"blocked:{blocked_serial}":
                        last_hint = f"blocked:{blocked_serial}"
                        self.device_seen.emit(blocked_serial, "Blocked iPhone")
                        self.status_changed.emit("Waiting for iPhone...")
                        self.log_line.emit(
                            f"[USB Direct] Blocked untrusted iPhone ({blocked_serial}) — click 'Trust Current iPhone' in Video & Security."
                        )
                    await self._sleep_or_stop(2.0)
                    continue
                usb_devs = trusted_devs

            target_serial = usb_devs[0].serial

            # 2. Check Lockdown, iOS version (>= 27.0), and Developer Mode
            device_name = "iPhone"
            try:
                lockdown = await self._await_cancellable(
                    create_using_usbmux(
                        serial=target_serial,
                        connection_type="USB",
                        autopair=True,
                    )
                )
            except asyncio.CancelledError:
                return
            except (UserDeniedPairingError, NotPairedError, PairingError, PasswordRequiredError) as exc:
                if last_hint != "trust":
                    last_hint = "trust"
                    self.status_changed.emit("Unlock iPhone & Trust")
                    self.log_line.emit(
                        f"[USB Direct] Unlock your iPhone and tap 'Trust This Computer' ({exc})."
                    )
                await self._sleep_or_stop(2.0)
                continue
            except DeviceNotFoundError:
                await self._sleep_or_stop(1.0)
                continue
            except Exception as exc:
                if last_hint != f"ld:{exc}":
                    last_hint = f"ld:{exc}"
                    self.log_line.emit(f"[USB Direct] Lockdown connection warning ({exc}) — retrying...")
                await self._sleep_or_stop(2.0)
                continue

            try:
                device_name = str(lockdown.all_values.get("DeviceName") or "iPhone")
                ios_ver = str(lockdown.product_version or "0.0")
                try:
                    parsed_ver = Version(ios_ver)
                except InvalidVersion:
                    parsed_ver = None
                    self.log_line.emit(
                        f"[USB Direct] Unrecognized iOS version string '{ios_ver}' on {device_name} — proceeding..."
                    )
                if parsed_ver is not None and parsed_ver < VIDEO_STREAM_MIN_VERSION:
                    msg = (
                        f"Native USB Direct HEVC requires iOS {VIDEO_STREAM_MIN_VERSION}+ "
                        f"(this {device_name} runs iOS {ios_ver}). Use AirPlay USB-C or Auto mode instead."
                    )
                    self.log_line.emit(f"[USB Direct] {msg}")
                    self.error_occurred.emit(msg)
                    self._stop_requested = True
                    return

                if lockdown.has_developer_mode:
                    dev_enabled = await self._await_cancellable(lockdown.get_developer_mode_status())
                    if not dev_enabled:
                        with contextlib.suppress(Exception):
                            await self._await_cancellable(
                                AmfiService(lockdown).reveal_developer_mode_option_in_ui()
                            )
                        if last_hint != "devmode":
                            last_hint = "devmode"
                            self.status_changed.emit("Enable Developer Mode")
                            self.log_line.emit(
                                f"[USB Direct] Developer Mode is OFF on {device_name}. "
                                "Enable Settings → Privacy & Security → Developer Mode on your iPhone and reboot it."
                            )
                        await self._sleep_or_stop(3.0)
                        continue
            except asyncio.CancelledError:
                return
            except (UserDeniedPairingError, NotPairedError, PairingError, PasswordRequiredError) as exc:
                if last_hint != "trust":
                    last_hint = "trust"
                    self.status_changed.emit("Unlock iPhone & Trust")
                    self.log_line.emit(
                        f"[USB Direct] Unlock your iPhone and tap 'Trust This Computer' ({exc})."
                    )
                await self._sleep_or_stop(2.0)
                continue
            except DeviceNotFoundError:
                await self._sleep_or_stop(1.0)
                continue
            except Exception as exc:
                if last_hint != f"ldcheck:{exc}":
                    last_hint = f"ldcheck:{exc}"
                    self.log_line.emit(
                        f"[USB Direct] Device readiness check interrupted ({exc}) — retrying..."
                    )
                await self._sleep_or_stop(2.0)
                continue
            finally:
                with contextlib.suppress(Exception):
                    await lockdown.close()

            last_hint = ""
            await self._run_streaming_session(target_serial, device_name)

            if not self._stop_requested:
                self.status_changed.emit("Waiting for iPhone...")
                await self._sleep_or_stop(1.5)

    async def _run_streaming_session(self, serial: str, device_name: str) -> None:
        tunnel: Optional[UserspaceRsdTunnel] = None
        bridge: Optional[DirectGStreamerBridge] = None
        v_svc: Optional[DisplayService] = None
        a_svc: Optional[DisplayService] = None
        v_transport = None
        a_transport = None
        tasks: list[asyncio.Task[Any]] = []
        stalled = False

        try:
            self.log_line.emit(f"[USB Direct] Opening no-admin USB RSD tunnel to {device_name} ({serial})...")
            tunnel = UserspaceRsdTunnel(serial=serial, autopair=True, remotepairing_fallback=False)
            rsd = await self._await_cancellable(tunnel.aopen())

            services = (rsd.peer_info or {}).get("Services", {})
            if DisplayService.SERVICE_NAME not in services:
                self.log_line.emit("[USB Direct] Mounting Apple Developer Disk Image (DDI)...")
                try:
                    await self._await_cancellable(auto_mount(rsd))
                except AlreadyMountedError:
                    pass
                except DeveloperModeIsNotEnabledError:
                    self.status_changed.emit("Enable Developer Mode")
                    self.log_line.emit(
                        "[USB Direct] Developer Mode must be enabled on the iPhone to mount DDI."
                    )
                    return

                await tunnel.aclose()
                tunnel = UserspaceRsdTunnel(serial=serial, autopair=True, remotepairing_fallback=False)
                rsd = await self._await_cancellable(tunnel.aopen())
                services = (rsd.peer_info or {}).get("Services", {})
                if DisplayService.SERVICE_NAME not in services:
                    self.log_line.emit(
                        "[USB Direct] CoreDevice DisplayService unavailable after DDI mount — retrying..."
                    )
                    return

            display_id = 1
            try:
                async with DeviceInfoService(rsd) as info:
                    disp = select_display(await info.get_display_info())
                    display_id = int(disp.get("displayId", 1))
                    ns = disp.get("nativeSize")
                    if isinstance(ns, list) and len(ns) == 2:
                        self.log_line.emit(
                            f"[USB Direct] Display {display_id} ready ({int(ns[0])}x{int(ns[1])} native)."
                        )
            except Exception as exc:
                self.log_line.emit(f"[USB Direct] Using default displayId=1 ({exc}).")

            bridge = DirectGStreamerBridge(
                base_dir=self.config.base_dir,
                uxplay_exe=self.config.uxplay_exe,
                decoder_key=self.config.decoder_key,
                force_avdec=self.config.force_avdec,
                enable_audio=self.config.enable_audio,
                low_latency_audio=self.config.low_latency_audio,
                log_cb=self.log_line.emit,
            )
            used_avdec = bridge.start_video()
            if used_avdec and not self.config.force_avdec:
                self.avdec_fallback_triggered.emit()
            bridge.start_audio()

            self.process_started.emit(os.getpid())
            self.device_connected.emit(serial, device_name)
            self.device_seen.emit(serial, device_name)

            sender_ip = rsd.service.address[0]
            shared_sid = uuid.uuid4()

            v_svc = DisplayService(rsd)
            await self._await_cancellable(v_svc.connect())
            v_transport, v_recv_ip = open_media_receiver(v_svc, (8 * 1024 * 1024, 4 * 1024 * 1024))
            try:
                v_ans = await self._await_cancellable(
                    v_svc.start_video_stream(
                        receiver_ip=v_recv_ip,
                        receiver_port=v_transport.port,
                        sender_ip=sender_ip,
                        display_id=display_id,
                        client_session_id=shared_sid,
                        allow_rtcp_fb=False,
                        ltrp_enabled=False,
                    )
                )
            except DeviceVersionNotSupportedError as exc:
                self.log_line.emit(f"[USB Direct] {exc}")
                self.error_occurred.emit(str(exc))
                self._stop_requested = True
                return
            except CoreDeviceError as exc:
                if is_media_in_use_error(exc):
                    self.log_line.emit(f"[USB Direct] {MEDIA_IN_USE_MESSAGE}")
                    await self._sleep_or_stop(3.0)
                    return
                raise

            v_cfg = v_ans.get("connection", {}).get("streamConfig", {})
            v_source_port = int(v_cfg.get("SourcePort", 0))
            v_local_ssrc = int(v_cfg.get("RemoteSSRC", 0))
            v_remote_ssrc = int(v_cfg.get("LocalSSRC", 0))
            v_rtcp_dest = (sender_ip, v_source_port) if (v_source_port and v_local_ssrc and v_remote_ssrc) else None

            a_rtcp_dest: Optional[tuple[str, int]] = None
            a_local_ssrc = 0
            a_remote_ssrc = 0
            if self.config.enable_audio:
                try:
                    a_svc = DisplayService(rsd)
                    await self._await_cancellable(a_svc.connect())
                    a_transport, a_recv_ip = open_media_receiver(a_svc, (4 * 1024 * 1024, 1 * 1024 * 1024))
                    a_ans = await self._await_cancellable(
                        a_svc.start_audio_stream(
                            receiver_ip=a_recv_ip,
                            receiver_port=a_transport.port,
                            sender_ip=sender_ip,
                            client_session_id=shared_sid,
                        )
                    )
                    a_cfg = a_ans.get("connection", {}).get("streamConfig", {})
                    a_source_port = int(a_cfg.get("SourcePort", 0))
                    a_local_ssrc = int(a_cfg.get("RemoteSSRC", 0))
                    a_remote_ssrc = int(a_cfg.get("LocalSSRC", 0))
                    if a_source_port and a_local_ssrc and a_remote_ssrc:
                        a_rtcp_dest = (sender_ip, a_source_port)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.log_line.emit(f"[USB Direct] Audio stream unavailable ({exc}) — continuing video-only.")
                    if a_transport is not None:
                        with contextlib.suppress(Exception):
                            a_transport.close()
                        a_transport = None
                    if a_svc is not None:
                        with contextlib.suppress(Exception):
                            await a_svc.close()
                        a_svc = None

            loop = asyncio.get_running_loop()
            last_datagram_t = loop.time()
            a_highest_seq = 0
            last_pli_t = 0.0
            reassembler = HevcRtpReassembler()
            self._replay_buffer.clear()

            async def _send_pli(reason: str) -> None:
                nonlocal last_pli_t
                if v_rtcp_dest is None or v_transport is None:
                    return
                now = loop.time()
                if now - last_pli_t < _PLI_MIN_INTERVAL_SECS:
                    return
                last_pli_t = now
                with contextlib.suppress(OSError):
                    await v_transport.sendto(rtcp_pli(v_local_ssrc, v_remote_ssrc), *v_rtcp_dest)

            async def _video_recv_loop() -> None:
                nonlocal last_datagram_t
                connected_emitted = False
                fps_window_start = time.monotonic()
                fps_window_frames = 0

                while not self._stop_requested:
                    data = await v_transport.recv(65535)
                    last_datagram_t = loop.time()
                    au_bytes, need_pli, new_codec = reassembler.feed_packet(data)
                    if new_codec:
                        self.log_line.emit(f"[USB Direct] Native HEVC stream active ({new_codec}).")
                    if need_pli:
                        await _send_pli("rtp-recovery")
                    if au_bytes:
                        now_mono = time.monotonic()
                        bridge.push_video(au_bytes)
                        with self._stream_lock:
                            self._replay_buffer.push_video(
                                au_bytes, reassembler.last_au_is_key, now_mono
                            )
                            if self._direct_recorder.is_recording:
                                self._direct_recorder.push_video(
                                    au_bytes, reassembler.last_au_is_key, now_mono
                                )
                        if self._replay_buffer.consume_pli_request():
                            await _send_pli("replay-buffer-cap")
                        if not connected_emitted:
                            connected_emitted = True
                            self.status_changed.emit("Connected")
                        fps_window_frames += 1
                        dt = now_mono - fps_window_start
                        if dt >= 1.0:
                            self.fps_updated.emit(round(fps_window_frames / dt, 1))
                            fps_window_start = now_mono
                            fps_window_frames = 0

            async def _video_rtcp_loop() -> None:
                while not self._stop_requested:
                    if await self._sleep_or_stop(1.0):
                        return
                    if v_rtcp_dest is None or reassembler.v_highest_seq == 0:
                        continue
                    pkt = (
                        rtcp_receiver_report(v_local_ssrc, v_remote_ssrc, reassembler.v_highest_seq)
                        + rtcp_sdes(v_local_ssrc)
                    )
                    with contextlib.suppress(OSError):
                        await v_transport.sendto(pkt, *v_rtcp_dest)

            async def _audio_recv_loop() -> None:
                nonlocal a_highest_seq
                while not self._stop_requested and a_transport is not None:
                    data = await a_transport.recv(65535)
                    payload = rtp_payload(data)
                    if payload is None:
                        continue
                    seq = int.from_bytes(data[2:4], "big")
                    a_highest_seq = extend_sequence(a_highest_seq, seq)
                    if payload:
                        now_mono = time.monotonic()
                        bridge.push_audio(payload)
                        with self._stream_lock:
                            self._replay_buffer.push_audio(payload, now_mono)
                            if self._direct_recorder.is_recording:
                                self._direct_recorder.push_audio(payload, now_mono)

            async def _audio_rtcp_loop() -> None:
                while not self._stop_requested and a_transport is not None:
                    if await self._sleep_or_stop(1.0):
                        return
                    if a_rtcp_dest is None:
                        continue
                    pkt = rtcp_receiver_report(a_local_ssrc, a_remote_ssrc, a_highest_seq) + rtcp_sdes(a_local_ssrc)
                    with contextlib.suppress(OSError):
                        await a_transport.sendto(pkt, *a_rtcp_dest)

            async def _watchdog_loop() -> None:
                nonlocal stalled
                while not self._stop_requested:
                    if await self._sleep_or_stop(0.25):
                        return
                    v_err = bridge.poll_video_error()
                    if v_err:
                        if "window was closed" in v_err.lower():
                            self.log_line.emit("[USB Direct] Video window closed — stopping receiver.")
                            self._stop_requested = True
                            if self._stop_event is not None:
                                self._stop_event.set()
                            return
                        if not bridge.use_avdec:
                            self.log_line.emit(
                                f"[USB Direct] Hardware decoder error ({v_err}) — switching decoder..."
                            )
                            try:
                                switched, is_sw = bridge.switch_to_next_video_decoder()
                            except Exception as exc:
                                self.log_line.emit(f"[USB Direct] Decoder fallback failed: {exc}")
                                return
                            if not switched:
                                self.log_line.emit(f"[USB Direct] Video pipeline error: {v_err}")
                                return
                            if is_sw:
                                self.avdec_fallback_triggered.emit()
                            if reassembler.cached_vps and reassembler.cached_sps and reassembler.cached_pps:
                                bridge.push_video(
                                    ANNEX_B_START_CODE + reassembler.cached_vps
                                    + ANNEX_B_START_CODE + reassembler.cached_sps
                                    + ANNEX_B_START_CODE + reassembler.cached_pps
                                )
                            reassembler.waiting_for_key = True
                            await _send_pli("hw-fallback")
                        else:
                            self.log_line.emit(f"[USB Direct] Video pipeline error: {v_err}")
                            return
                    bridge.poll_audio_error()

                    if (loop.time() - last_datagram_t) > _STALL_TIMEOUT_SECS:
                        stalled = True
                        self.log_line.emit("[USB Direct] No RTP/RTCP datagrams for 8s — reconnecting...")
                        return

            tasks.append(asyncio.create_task(_video_recv_loop(), name="usb-direct-video-recv"))
            if v_rtcp_dest is not None:
                tasks.append(asyncio.create_task(_video_rtcp_loop(), name="usb-direct-video-rtcp"))
            if a_transport is not None:
                tasks.append(asyncio.create_task(_audio_recv_loop(), name="usb-direct-audio-recv"))
                if a_rtcp_dest is not None:
                    tasks.append(asyncio.create_task(_audio_rtcp_loop(), name="usb-direct-audio-rtcp"))
            tasks.append(asyncio.create_task(_watchdog_loop(), name="usb-direct-watchdog"))
            stop_wait_task = asyncio.create_task(self._stop_event.wait(), name="usb-direct-stop-wait")
            tasks.append(stop_wait_task)

            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                if not t.cancelled():
                    exc = t.exception()
                    if exc is not None and not self._stop_requested:
                        self.log_line.emit(f"[USB Direct] Stream ended ({exc}).")
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if not self._stop_requested:
                self.log_line.emit(f"[USB Direct] Session error: {exc}")
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

            if v_svc is not None and not stalled:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(v_svc.stop_media_stream(stop_all=True), timeout=1.2)

            for tr in (v_transport, a_transport):
                if tr is not None:
                    with contextlib.suppress(Exception):
                        tr.close()
            svcs = [s for s in (v_svc, a_svc) if s is not None]
            if svcs:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        asyncio.gather(*(s.close() for s in svcs), return_exceptions=True),
                        timeout=1.2,
                    )
            if tunnel is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(tunnel.aclose(), timeout=1.5)
            if bridge is not None:
                bridge.stop()
