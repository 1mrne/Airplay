"""Asynchronous UxPlay subprocess backend and live stdout/stderr stream parser."""

from __future__ import annotations

import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QThread, Signal

from engine_installer import build_uxplay_env
from win32_helpers import is_tcp_port_listening, terminate_processes_by_name

PERFORMANCE_PRESETS: dict[str, tuple[str, list[str]]] = {
    "moonlight": ("Moonlight Ultra-Low", ["-vsync", "no", "-al", "0.01"]),
    "low_latency": ("Low-Latency", ["-vsync", "no", "-al", "0.03"]),
    "balanced": ("Balanced (Default)", ["-vsync", "-al", "0.15"]),
    "cinema": ("Cinema", ["-vsync", "-al", "0.35"]),
}

TRANSPORT_MODES: dict[str, str] = {
    "usb_direct": "Silent USB Direct (No AirPlay)",
    "auto": "Auto (Prefer USB-C Cable, Fallback Wi-Fi)",
    "usb": "USB-C Wired Only (Lowest Latency)",
    "wifi": "Wi-Fi Wireless Only",
}

_WASAPI2_ULTRA_LOW = "wasapi2sink low-latency=true"
_WASAPI_ULTRA_LOW = (
    "wasapisink low-latency=true use-audioclient3=true "
    "buffer-time=20000 latency-time=5000"
)
_WASAPI_STANDARD = "wasapisink"
_WASAPI2_FAILED_EXES: set[str] = set()
_WASAPI2_PLUGIN_CACHE: dict[str, tuple[tuple[int, int], bool]] = {}


def _has_wasapi2_plugin(exe_path: Path) -> bool:
    """Return True if UxPlay's GStreamer bundle includes the wasapi2 plugin DLL (mtime-cached)."""
    key = str(exe_path)
    if key in _WASAPI2_FAILED_EXES:
        return False
    plugin_dirs = (
        exe_path.parent.parent / "lib" / "gstreamer-1.0",
        exe_path.parent / "lib" / "gstreamer-1.0",
    )
    mtimes: list[int] = []
    for pdir in plugin_dirs:
        try:
            mtimes.append(pdir.stat().st_mtime_ns if pdir.is_dir() else -1)
        except OSError:
            mtimes.append(-1)
    stamp = (mtimes[0], mtimes[1])
    cached = _WASAPI2_PLUGIN_CACHE.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    found = False
    for pdir, mt in zip(plugin_dirs, mtimes):
        if mt < 0:
            continue
        for dll_name in ("gstwasapi2.dll", "libgstwasapi2.dll"):
            if (pdir / dll_name).is_file():
                found = True
                break
        if found:
            break
    _WASAPI2_PLUGIN_CACHE[key] = (stamp, found)
    return found

RESOLUTION_PROFILES: dict[str, tuple[str, str, bool]] = {
    "4k_supersampled": ("4K Retina Supersampled (3840x2160@60 — Sharpest)", "3840x2160@60", True),
    "1440p_crisp": ("1440p Crisp (2560x1440@60)", "2560x1440@60", False),
    "1080p_native": ("1080p Native (1920x1080@60)", "1920x1080@60", False),
}

DECODER_MODES: dict[str, tuple[str, Optional[str]]] = {
    "nvdec": ("NVIDIA NVDEC Zero-Delay (RTX)", "nvh264dec max-display-delay=0 qos=false"),
    "d3d11": ("Direct3D 11 Hardware (DXVA)", "d3d11h264dec qos=false"),
    "auto": ("Auto (GStreamer decodebin)", None),
}

_D3D11_SINK_MOONLIGHT = (
    "d3d11videosink sampling-method=anisotropic qos=false "
    "max-lateness=-1 enable-last-sample=false"
)

_FPS_RE = re.compile(
    r"(?:(\d+(?:\.\d+)?)\s*fps\b|\bfps\s*[=:]\s*(\d+(?:\.\d+)?))",
    re.IGNORECASE,
)
_PIN_RE = re.compile(
    r'(?:pin\s*(?:code)?\s*(?:is|=|:)?\s*["\']?(\d{4})["\']?\b|enter\s+["\']?(\d{4})["\']?\b)',
    re.IGNORECASE,
)
_DEVICE_CONN_RE = re.compile(
    r"connection\s+request\s+from\s+(.+?)\s*\([^)]*\)\s*with\s+deviceID\s*=\s*([^\s,;]+)",
    re.IGNORECASE,
)
_DEVICE_REG_RE = re.compile(
    r"registered\s+new\s+client:\s*(.+?)\s+DeviceID\s*=\s*([^\s,;]+)",
    re.IGNORECASE,
)
_DEVICE_GENERIC_RE = re.compile(
    r"\bdeviceID\s*[=:]\s*([^\s,;]+)",
    re.IGNORECASE,
)

_HW_DECODE_ERROR_MARKERS = (
    "gst_element_factory_make",
    "failed to create decoder",
    "could not link",
    "not-negotiated",
    "no element",
    "gst_parse_launch failed",
)

_CONNECTED_MARKERS = (
    "raop_rtp_mirror starting",
    "raop_rtp starting",
    "open video",
    "open audio",
    "mirroring started",
    "video stream started",
    "audio stream started",
    "client connected",
    "raop_ntp",
    "begin streaming",
)

_DISCONNECTED_MARKERS = (
    "raop_rtp_mirror stopping",
    "connection closed",
    "client disconnected",
    "mirroring stopped",
)


_AUDIO_LL_ERROR_MARKERS = (
    "wasapi2sink",
    "wasapi2",
    "wasapisink",
    "iaudioclient3",
    "audioclient",
    "gst_parse_launch error (audio",
)

@dataclass
class UxPlayConfig:
    exe_path: Path
    receiver_name: str = "PC AirPlay Studio"
    preset_key: str = "moonlight"
    resolution_key: str = "4k_supersampled"
    decoder_key: str = "nvdec"
    require_pin: bool = False
    force_avdec: bool = False
    low_latency_audio: bool = True
    h265: bool = True
    srgb: bool = False
    audio_only: bool = False
    cover_art_path: Optional[Path] = None
    metadata_path: Optional[Path] = None
    restrict_devices: bool = False
    allowed_device_ids: list[str] = field(default_factory=list)
    base_port: int = 7100
    mac_address: Optional[str] = None
    key_path: Optional[Path] = None

    @property
    def airplay_srv_port(self) -> int:
        # With `-p n`, UxPlay 1.72 registers RAOP/AirPlay SRV on TCP port n+1
        return self.base_port + 1

    def build_command(self, use_avdec: bool, use_standard_audio: bool = False) -> list[str]:
        name = self.receiver_name.strip() or "PC AirPlay Studio"
        _, preset_args = PERFORMANCE_PRESETS.get(
            self.preset_key, PERFORMANCE_PRESETS["balanced"]
        )
        _, res_str, requires_h265 = RESOLUTION_PROFILES.get(
            self.resolution_key, RESOLUTION_PROFILES["1080p_native"]
        )
        if self.low_latency_audio and not use_standard_audio:
            audiosink = (
                _WASAPI2_ULTRA_LOW
                if _has_wasapi2_plugin(self.exe_path)
                else _WASAPI_ULTRA_LOW
            )
        else:
            audiosink = _WASAPI_STANDARD
        cmd = [
            str(self.exe_path),
            "-n",
            name,
            "-nh",
            "-p",
            str(self.base_port),
            "-nohold",
            "-reset",
            "5",
            "-as",
            audiosink,
            *preset_args,
        ]

        if self.mac_address:
            cmd.extend(["-m", self.mac_address.strip()])
        if self.key_path is not None:
            cmd.extend(["-key", str(self.key_path)])

        if self.audio_only:
            cmd.extend(["-vs", "0"])
            if self.cover_art_path is not None:
                cmd.extend(["-ca", str(self.cover_art_path)])
            if self.metadata_path is not None:
                cmd.extend(["-md", str(self.metadata_path)])
        else:
            enable_h265 = self.h265 or requires_h265
            cmd.extend(
                [
                    "-s",
                    res_str,
                    "-vs",
                    _D3D11_SINK_MOONLIGHT,
                    "-fps",
                    "120",
                    "-FPSdata",
                    "-nc",
                    "-nofreeze",
                ]
            )
            if enable_h265:
                cmd.append("-h265")

            if use_avdec:
                cmd.append("-avdec")
                cmd.extend(["-vc", "videoconvert n-threads=0"])
            else:
                _, dec_elem = DECODER_MODES.get(self.decoder_key, DECODER_MODES["auto"])
                if dec_elem:
                    cmd.extend(["-vd", dec_elem])
                # Avoid double CPU videoconvert bottleneck when using GStreamer 1.26.2 GPU-native color
                if not self.srgb and self.decoder_key == "d3d11":
                    cmd.extend(["-vc", "d3d11convert"])
                else:
                    cmd.extend(["-vc", "videoconvert n-threads=0"])

            if self.srgb:
                cmd.append("-srgb")
            else:
                cmd.extend(["-srgb", "no"])

        if self.require_pin:
            cmd.append("-pin")

        if self.restrict_devices and self.allowed_device_ids:
            cmd.append("-restrict")
            for dev_id in self.allowed_device_ids:
                clean_id = dev_id.strip()
                if clean_id:
                    cmd.extend(["-allow", clean_id])

        return cmd


def cleanup_orphan_uxplay() -> int:
    """Fast (<1ms) Win32 check + terminate any lingering uxplay.exe processes."""
    killed = terminate_processes_by_name("uxplay.exe")
    if killed:
        time.sleep(0.12)
    return killed


def terminate_process_tree(proc: Optional[subprocess.Popen]) -> None:
    """Cleanly terminate a subprocess and any child processes on Windows."""
    if proc is None:
        return
    if proc.poll() is not None:
        return

    pid = proc.pid
    try:
        proc.terminate()
        proc.wait(timeout=1.0)
    except Exception:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


class UxPlayWorker(QThread):
    """Runs uxplay.exe asynchronously and parses stdout/stderr in real time."""

    log_line = Signal(str)
    status_changed = Signal(str)
    fps_updated = Signal(float)
    pin_detected = Signal(str)
    device_seen = Signal(str, str)  # (device_id, client_label)
    process_started = Signal(int)
    server_ready = Signal(int)  # advertised AirPlay SRV port
    avdec_fallback_triggered = Signal()
    stopped = Signal()

    def __init__(self, config: UxPlayConfig, parent=None) -> None:
        super().__init__(parent)
        self.config = config
        self._stop_requested = False
        self._process: Optional[subprocess.Popen] = None
        self._proc_lock = threading.Lock()
        self._current_pid: Optional[int] = None
        self._ready_emitted = False
        self._ready_lock = threading.Lock()

    def _emit_server_ready_once(self) -> None:
        with self._ready_lock:
            if self._ready_emitted or self._stop_requested:
                return
            self._ready_emitted = True
        self.status_changed.emit("Waiting for iPhone...")
        self.server_ready.emit(self.config.airplay_srv_port)

    @staticmethod
    def _is_port_bound(port: int, pid: Optional[int] = None) -> bool:
        return is_tcp_port_listening(port, pid=pid)

    @property
    def current_pid(self) -> Optional[int]:
        return self._current_pid

    def request_stop(self) -> None:
        self._stop_requested = True
        with self._proc_lock:
            proc = self._process
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def _is_hw_decode_failure(self, line_lower: str) -> bool:
        if self.config.audio_only:
            return False
        if any(marker in line_lower for marker in _HW_DECODE_ERROR_MARKERS):
            return True
        if any(
            codec in line_lower
            for codec in (
                "h264",
                "h265",
                "hevc",
                "decoder",
                "d3d11h264dec",
                "d3d11h265dec",
                "nvh264dec",
                "nvh265dec",
                "nvdec",
                "hardware decoding",
                "d3d11 decoder",
            )
        ) and any(
            err in line_lower
            for err in ("fail", "error", "missing", "could not", "cannot", "unable", "unsupported")
        ):
            return True
        return False

    def _extract_device_info(self, line: str) -> Optional[tuple[str, str]]:
        m = _DEVICE_CONN_RE.search(line)
        if m:
            label = m.group(1).strip()
            dev_id = m.group(2).strip().strip("\"'")
            return dev_id, label

        m = _DEVICE_REG_RE.search(line)
        if m:
            label = m.group(1).strip()
            dev_id = m.group(2).strip().strip("\"'")
            return dev_id, label

        m = _DEVICE_GENERIC_RE.search(line)
        if m:
            dev_id = m.group(1).strip().strip("\"'")
            if dev_id and dev_id != "<deviceID>":
                return dev_id, "iOS Device"

        return None

    def _parse_line(self, line: str, use_avdec: bool) -> bool:
        """Parse one log line; returns True if hardware decode failure detected."""
        lower = line.lower()

        if not self._ready_emitted and "initialized server socket" in lower:
            self._emit_server_ready_once()

        dev_info = self._extract_device_info(line)
        if dev_info:
            self.device_seen.emit(dev_info[0], dev_info[1])

        pin_match = _PIN_RE.search(line)
        if pin_match:
            pin_val = pin_match.group(1) or pin_match.group(2)
            if pin_val:
                self.pin_detected.emit(pin_val)

        fps_match = _FPS_RE.search(line)
        if fps_match:
            fps_str = fps_match.group(1) or fps_match.group(2)
            try:
                fps_val = float(fps_str)
                self.status_changed.emit("Connected")
                self.fps_updated.emit(fps_val)
            except ValueError:
                pass

        if any(marker in lower for marker in _CONNECTED_MARKERS):
            self.status_changed.emit("Connected")
        elif any(marker in lower for marker in _DISCONNECTED_MARKERS):
            self.status_changed.emit("Waiting for iPhone...")

        if not use_avdec and self._is_hw_decode_failure(lower):
            return True
        return False

    def _is_audio_ll_failure(self, line_lower: str) -> bool:
        if any(m in line_lower for m in _AUDIO_LL_ERROR_MARKERS) and any(
            err in line_lower for err in ("fail", "error", "could not", "unsupported", "invalid")
        ):
            return True
        return False

    def run(self) -> None:
        use_avdec = self.config.force_avdec and not self.config.audio_only
        tried_fallback = use_avdec or self.config.audio_only
        use_standard_audio = not self.config.low_latency_audio
        tried_audio_fallback = use_standard_audio

        # Ensure no orphan uxplay.exe instances collide in Bonjour mDNS
        if cleanup_orphan_uxplay():
            self.log_line.emit("[UxPlay] Cleaned up lingering uxplay.exe instance before launch.")

        while not self._stop_requested:
            with self._ready_lock:
                self._ready_emitted = False
            cmd = self.config.build_command(
                use_avdec=use_avdec, use_standard_audio=use_standard_audio
            )
            used_wasapi2 = (
                not use_standard_audio
                and self.config.low_latency_audio
                and _has_wasapi2_plugin(self.config.exe_path)
            )
            if use_standard_audio:
                audio_tag = "WASAPI Standard"
            elif used_wasapi2:
                audio_tag = "WASAPI2 Low-Latency"
            else:
                audio_tag = "WASAPI Low-Latency"
            if self.config.audio_only:
                mode_label = f"ALAC Audio-Only · {audio_tag}"
            elif use_avdec:
                mode_label = f"Software Decode (-avdec) · {audio_tag}"
            else:
                dec_label = DECODER_MODES.get(self.config.decoder_key, ("Hardware", None))[0]
                res_label = RESOLUTION_PROFILES.get(self.config.resolution_key, ("", "1080p", False))[1]
                mode_label = f"{dec_label} · {res_label} · {audio_tag}"

            self.log_line.emit(f"[UxPlay] Launching ({mode_label}): {' '.join(cmd)}")

            launch_time = time.monotonic()
            hw_decode_failed = False
            audio_ll_failed = False

            proc: Optional[subprocess.Popen] = None
            try:
                proc = subprocess.Popen(
                    cmd,
                    env=build_uxplay_env(self.config.exe_path),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                with self._proc_lock:
                    if self._stop_requested:
                        terminate_process_tree(proc)
                        proc = None
                        break
                    self._process = proc
                    self._current_pid = proc.pid
                self.process_started.emit(proc.pid)
                self.status_changed.emit("Waiting for iPhone...")

                probe_stop = threading.Event()
                proc_ref = proc

                def _watch_srv_port() -> None:
                    deadline = time.monotonic() + 5.0
                    while not probe_stop.is_set() and not self._stop_requested and time.monotonic() < deadline:
                        if proc_ref.poll() is not None:
                            return
                        if self._ready_emitted:
                            return
                        if self._is_port_bound(self.config.airplay_srv_port, proc_ref.pid):
                            self._emit_server_ready_once()
                            return
                        probe_stop.wait(0.15)

                probe_thread = threading.Thread(target=_watch_srv_port, daemon=True)
                probe_thread.start()

                try:
                    if proc.stdout is not None:
                        for raw_line in proc.stdout:
                            if self._stop_requested:
                                break
                            line = raw_line.rstrip("\r\n")
                            if not line:
                                continue
                            self.log_line.emit(line)
                            if not use_standard_audio and self._is_audio_ll_failure(line.lower()):
                                audio_ll_failed = True
                                if not tried_audio_fallback:
                                    break
                            if self._parse_line(line, use_avdec=use_avdec):
                                hw_decode_failed = True
                                if not tried_fallback:
                                    break
                finally:
                    probe_stop.set()
                    probe_thread.join(timeout=1.0)

                if audio_ll_failed and not tried_audio_fallback and not self._stop_requested:
                    if used_wasapi2:
                        _WASAPI2_FAILED_EXES.add(str(self.config.exe_path))
                    self.log_line.emit(
                        "[UxPlay] Audio device rejected WASAPI low-latency — retrying with standard wasapisink..."
                    )
                    with self._proc_lock:
                        cur = self._process
                        self._process = None
                        self._current_pid = None
                    terminate_process_tree(cur)
                    proc = None
                    use_standard_audio = True
                    tried_audio_fallback = True
                    continue

                if hw_decode_failed and not tried_fallback and not self._stop_requested:
                    self.log_line.emit(
                        "[UxPlay] Hardware video decoding failed — retrying automatically with -avdec..."
                    )
                    with self._proc_lock:
                        cur = self._process
                        self._process = None
                        self._current_pid = None
                    terminate_process_tree(cur)
                    proc = None
                    use_avdec = True
                    tried_fallback = True
                    self.avdec_fallback_triggered.emit()
                    continue

                rc = proc.wait() if proc else 0
                elapsed = time.monotonic() - launch_time

                # Safe startup check: if WASAPI low-latency exited immediately before fallback
                if (
                    not self._stop_requested
                    and not tried_audio_fallback
                    and rc != 0
                    and elapsed < 8.0
                ):
                    if used_wasapi2:
                        _WASAPI2_FAILED_EXES.add(str(self.config.exe_path))
                    self.log_line.emit(
                        f"[UxPlay] Engine exited early (code {rc}) with WASAPI Low-Latency — retrying with standard wasapisink..."
                    )
                    use_standard_audio = True
                    tried_audio_fallback = True
                    continue

                # Safe startup check: if process crashed immediately before -avdec retry
                if (
                    not self._stop_requested
                    and not tried_fallback
                    and rc != 0
                    and elapsed < 8.0
                ):
                    self.log_line.emit(
                        f"[UxPlay] Engine exited early (code {rc}) — retrying safely with -avdec..."
                    )
                    use_avdec = True
                    tried_fallback = True
                    self.avdec_fallback_triggered.emit()
                    continue

                if not self._stop_requested and rc != 0:
                    self.log_line.emit(f"[UxPlay] Process exited with code {rc}.")
                break

            except Exception as exc:
                self.log_line.emit(f"[UxPlay] Launch error: {exc}")
                break
            finally:
                with self._proc_lock:
                    cur = self._process
                    self._process = None
                    self._current_pid = None
                terminate_process_tree(cur or proc)

        self.status_changed.emit("Offline")
        self.stopped.emit()
