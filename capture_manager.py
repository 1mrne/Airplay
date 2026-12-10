"""Window detection, 1-click screenshot (mss/Pillow), and 1-click MP4 recording (ffmpeg)."""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, Optional

from win32_helpers import WNDENUMPROC, get_user32, get_window_monitor_rect


def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _timestamp_ms() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]


@dataclass
class WindowInfo:
    hwnd: int
    title: str
    left: int
    top: int
    width: int
    height: int


def find_airplay_window(
    uxplay_pid: Optional[int],
    exclude_hwnd: Optional[int] = None,
) -> Optional[WindowInfo]:
    """Locate the visible iPhone video window (UxPlay AirPlay or Silent USB Direct D3D11 sink)."""
    if not uxplay_pid:
        return None

    user32 = get_user32()
    my_pid = os.getpid()
    matches_d3d_by_pid: list[WindowInfo] = []
    matches_by_pid: list[WindowInfo] = []
    matches_by_gst_class: list[WindowInfo] = []

    def _callback(hwnd: int, _lparam: int) -> bool:
        if exclude_hwnd and hwnd == exclude_hwnd:
            return True
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        title_lower = title.lower()

        # Never capture our own PySide6 control panel window
        if "pc airplay studio" in title_lower:
            return True

        cls_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        cls_lower = cls_buf.value.strip().lower()

        client_rect = wintypes.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(client_rect)):
            return True
        width = client_rect.right - client_rect.left
        height = client_rect.bottom - client_rect.top
        if width < 100 or height < 100:
            return True

        pt = wintypes.POINT(0, 0)
        if not user32.ClientToScreen(hwnd, ctypes.byref(pt)):
            return True

        info = WindowInfo(
            hwnd=hwnd,
            title=title or "iPhone Video",
            left=pt.x,
            top=pt.y,
            width=width,
            height=height,
        )

        is_gst_class = any(kw in cls_lower for kw in ("gstd3d11", "gstgl", "direct3d"))
        is_d3d_sink = is_gst_class or ("d3d11" in cls_lower) or any(
            kw in title_lower for kw in ("direct3d", "d3d11")
        )

        if pid.value == uxplay_pid:
            if is_d3d_sink:
                matches_d3d_by_pid.append(info)
            elif pid.value != my_pid:
                matches_by_pid.append(info)
        elif is_gst_class:
            matches_by_gst_class.append(info)

        return True

    user32.EnumWindows(WNDENUMPROC(_callback), 0)

    if matches_d3d_by_pid:
        return matches_d3d_by_pid[0]
    if matches_by_pid:
        return matches_by_pid[0]
    if (uxplay_pid is None or uxplay_pid == my_pid) and matches_by_gst_class:
        return matches_by_gst_class[0]
    return None


def capture_screenshot(
    captures_dir: Path,
    uxplay_pid: Optional[int],
    exclude_hwnd: Optional[int] = None,
) -> tuple[bool, str]:
    """Capture the active iPhone video window directly to PNG via mss + Pillow."""
    win = find_airplay_window(uxplay_pid, exclude_hwnd=exclude_hwnd)
    if win is None:
        return (
            False,
            "No active iPhone video window detected. Connect an iPhone first.",
        )

    captures_dir.mkdir(parents=True, exist_ok=True)
    out_path = captures_dir / f"screenshot_{_timestamp_ms()}.png"

    try:
        import mss
        from PIL import Image

        region = {
            "left": win.left,
            "top": win.top,
            "width": win.width,
            "height": win.height,
        }
        with mss.mss() as sct:
            shot = sct.grab(region)
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
            img.save(out_path, format="PNG")
        return True, str(out_path)
    except Exception as exc:
        return False, f"Screenshot failed: {exc}"


def find_ffmpeg() -> Optional[Path]:
    """Locate ffmpeg.exe on PATH or in standard winget installation locations."""
    on_path = shutil.which("ffmpeg")
    if on_path:
        return Path(on_path)

    local_app = Path(os.environ.get("LOCALAPPDATA", ""))
    candidates = [
        local_app / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand

    winget_pkgs = local_app / "Microsoft" / "WinGet" / "Packages"
    if winget_pkgs.is_dir():
        for pkg in winget_pkgs.glob("Gyan.FFmpeg*"):
            found = next(pkg.rglob("ffmpeg.exe"), None)
            if found and found.is_file():
                return found

    return None


def ensure_ffmpeg(log_cb: Optional[Callable[[str], None]] = None) -> Optional[Path]:
    """Locate ffmpeg or auto-fetch via winget install Gyan.FFmpeg."""
    existing = find_ffmpeg()
    if existing:
        return existing

    if log_cb:
        log_cb("ffmpeg not found on PATH. Installing Gyan.FFmpeg via winget...")
    try:
        res = subprocess.run(
            [
                "winget",
                "install",
                "-e",
                "--id",
                "Gyan.FFmpeg",
                "--accept-package-agreements",
                "--accept-source-agreements",
            ],
            capture_output=True,
            text=True,
            timeout=300,
            creationflags=_no_window_flags(),
        )
        if res.returncode != 0 and log_cb:
            log_cb(f"winget Gyan.FFmpeg returned code {res.returncode}: {res.stderr or res.stdout}")
    except Exception as exc:
        if log_cb:
            log_cb(f"Failed to install ffmpeg via winget: {exc}")

    return find_ffmpeg()


_AUDIO_DEVICE_CACHE: dict[str, Optional[str]] = {}


def detect_desktop_audio_device(ffmpeg_exe: Path, force_refresh: bool = False) -> Optional[str]:
    """Probe DirectShow audio devices for a desktop loopback capture source (cached per ffmpeg path)."""
    cache_key = str(ffmpeg_exe.resolve())
    if not force_refresh and cache_key in _AUDIO_DEVICE_CACHE:
        return _AUDIO_DEVICE_CACHE[cache_key]
    found: Optional[str] = None
    try:
        res = subprocess.run(
            [str(ffmpeg_exe), "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=_no_window_flags(),
        )
        output = (res.stdout or "") + "\n" + (res.stderr or "")
        devices: list[str] = []
        for line in output.splitlines():
            if "(audio)" in line.lower():
                m = re.search(r'"([^"]+)"', line)
                if m:
                    devices.append(m.group(1))
        for dev in devices:
            lower = dev.lower()
            if any(
                kw in lower
                for kw in ("stereo mix", "virtual-audio-capturer", "cable output", "loopback", "what u hear")
            ):
                found = dev
                break
    except Exception:
        pass
    _AUDIO_DEVICE_CACHE[cache_key] = found
    return found


_NVENC_CACHE: dict[str, bool] = {}
_DDAGRAB_CACHE: dict[str, bool] = {}
_CAPTURE_MODE_CACHE: dict[str, str] = {}

_RECORD_MODE_LABELS: dict[str, str] = {
    "ddagrab_nvenc_hw": "DXGI ddagrab -> GPU h264_nvenc zero-copy",
    "ddagrab_nvenc_dl": "DXGI ddagrab -> GPU h264_nvenc",
    "gdigrab_nvenc": "GDI -> GPU h264_nvenc",
    "gdigrab_x264": "GDI -> CPU libx264",
}


def detect_nvenc_h264(ffmpeg_exe: Path) -> bool:
    """Return True if this ffmpeg binary advertises the NVIDIA h264_nvenc encoder."""
    cache_key = str(ffmpeg_exe)
    if cache_key in _NVENC_CACHE:
        return _NVENC_CACHE[cache_key]

    supported = False
    try:
        res = subprocess.run(
            [str(ffmpeg_exe), "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            creationflags=_no_window_flags(),
        )
        output = (res.stdout or "") + "\n" + (res.stderr or "")
        supported = "h264_nvenc" in output
    except Exception:
        supported = False
    _NVENC_CACHE[cache_key] = supported
    return supported


def detect_ddagrab(ffmpeg_exe: Path) -> bool:
    """Return True if this ffmpeg binary supports the DXGI Desktop Duplication ddagrab filter."""
    cache_key = str(ffmpeg_exe)
    if cache_key in _DDAGRAB_CACHE:
        return _DDAGRAB_CACHE[cache_key]

    supported = False
    try:
        res = subprocess.run(
            [str(ffmpeg_exe), "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            creationflags=_no_window_flags(),
        )
        output = (res.stdout or "") + "\n" + (res.stderr or "")
        supported = "ddagrab" in output
    except Exception:
        supported = False
    _DDAGRAB_CACHE[cache_key] = supported
    return supported


def build_recording_command(
    ffmpeg_exe: Path,
    output_path: Path,
    win: WindowInfo,
    width: int,
    height: int,
    audio_dev: Optional[str],
    mode: str,
    dda_offset: Optional[tuple[int, int]] = None,
) -> list[str]:
    """Build the ffmpeg CLI command for the given AirPlay capture + encode tier."""
    cmd: list[str] = [
        str(ffmpeg_exe),
        "-y",
        "-hide_banner",
        "-loglevel",
        "warning",
    ]

    ox, oy = dda_offset if dda_offset is not None else (max(0, win.left), max(0, win.top))
    if mode == "ddagrab_nvenc_hw":
        cmd.extend(
            [
                "-init_hw_device",
                "d3d11va",
                "-f",
                "lavfi",
                "-i",
                f"ddagrab=output_idx=0:framerate=60:offset_x={ox}:offset_y={oy}:video_size={width}x{height}:draw_mouse=0",
            ]
        )
    elif mode == "ddagrab_nvenc_dl":
        cmd.extend(
            [
                "-f",
                "lavfi",
                "-i",
                f"ddagrab=output_idx=0:framerate=60:offset_x={ox}:offset_y={oy}:video_size={width}x{height}:draw_mouse=0,hwdownload,format=bgra",
            ]
        )
    else:
        cmd.extend(
            [
                "-f",
                "gdigrab",
                "-framerate",
                "60",
                "-offset_x",
                str(win.left),
                "-offset_y",
                str(win.top),
                "-video_size",
                f"{width}x{height}",
                "-i",
                "desktop",
            ]
        )

    if audio_dev:
        cmd.extend(["-f", "dshow", "-i", f"audio={audio_dev}", "-c:a", "aac", "-b:a", "192k"])

    if mode in ("ddagrab_nvenc_hw", "ddagrab_nvenc_dl", "gdigrab_nvenc"):
        cmd.extend(
            [
                "-c:v",
                "h264_nvenc",
                "-preset",
                "p4",
                "-cq",
                "20",
                "-rc",
                "vbr",
                "-b:v",
                "0",
            ]
        )
        if mode != "ddagrab_nvenc_hw":
            cmd.extend(["-pix_fmt", "yuv420p"])
    elif mode == "gdigrab_x264":
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
            ]
        )
    else:
        raise ValueError(f"Unknown recording mode: {mode}")

    cmd.extend(["-movflags", "+frag_keyframe+empty_moov+default_base_moof", str(output_path)])
    return cmd


class RecordingSession:
    """Manages an active ffmpeg MP4 recording process."""

    def __init__(self, captures_dir: Path) -> None:
        self.captures_dir = captures_dir
        self._process: Optional[subprocess.Popen] = None
        self.output_path: Optional[Path] = None
        self._stderr_tail: deque[str] = deque(maxlen=25)
        self._stderr_lock = threading.Lock()
        self._stderr_thread: Optional[threading.Thread] = None

    @property
    def is_recording(self) -> bool:
        return self._process is not None and self._process.poll() is None

    @property
    def last_error(self) -> str:
        with self._stderr_lock:
            return "\n".join(self._stderr_tail).strip()

    def _drain_stderr(self, pipe) -> None:
        try:
            for raw_line in pipe:
                line = raw_line.rstrip("\r\n")
                if line:
                    with self._stderr_lock:
                        self._stderr_tail.append(line)
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def start(
        self,
        ffmpeg_exe: Path,
        uxplay_pid: Optional[int],
        log_cb: Optional[Callable[[str], None]] = None,
        exclude_hwnd: Optional[int] = None,
    ) -> tuple[bool, str]:
        if self.is_recording:
            return False, "Recording is already active."

        win = find_airplay_window(uxplay_pid, exclude_hwnd=exclude_hwnd)
        if win is None:
            return (
                False,
                "No active iPhone video window detected. Connect an iPhone first.",
            )

        # libx264 yuv420p requires even width and height
        width = max(2, win.width - (win.width % 2))
        height = max(2, win.height - (win.height % 2))

        self.captures_dir.mkdir(parents=True, exist_ok=True)
        self.output_path = self.captures_dir / f"record_{_timestamp_ms()}.mp4"
        with self._stderr_lock:
            self._stderr_tail.clear()

        audio_dev = detect_desktop_audio_device(ffmpeg_exe)

        # Verify the AirPlay window is fully contained on the primary monitor before enabling ddagrab.
        dda_offset: Optional[tuple[int, int]] = None
        mon = get_window_monitor_rect(win.hwnd)
        if mon is not None:
            m_left, m_top, m_right, m_bottom, is_primary = mon
            if (
                is_primary
                and win.left >= m_left
                and win.top >= m_top
                and (win.left + width) <= m_right
                and (win.top + height) <= m_bottom
            ):
                dda_offset = (win.left - m_left, win.top - m_top)

        has_dda = dda_offset is not None and detect_ddagrab(ffmpeg_exe)
        has_nvenc = detect_nvenc_h264(ffmpeg_exe)

        tiers: list[str] = []
        if has_dda and has_nvenc:
            tiers.extend(["ddagrab_nvenc_hw", "ddagrab_nvenc_dl"])
        if has_nvenc:
            tiers.append("gdigrab_nvenc")
        tiers.append("gdigrab_x264")

        cache_key = str(ffmpeg_exe)
        cached_mode = _CAPTURE_MODE_CACHE.get(cache_key)
        if cached_mode and cached_mode in tiers:
            tiers.remove(cached_mode)
            tiers.insert(0, cached_mode)

        def _spawn(full_cmd: list[str]) -> subprocess.Popen:
            with self._stderr_lock:
                self._stderr_tail.clear()
            proc = subprocess.Popen(
                full_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=_no_window_flags(),
            )
            self._process = proc
            if proc.stderr is not None:
                self._stderr_thread = threading.Thread(
                    target=self._drain_stderr,
                    args=(proc.stderr,),
                    daemon=True,
                    name="FfmpegStderrDrain",
                )
                self._stderr_thread.start()
            return proc

        def _try_tiers(cur_audio_dev: Optional[str]) -> Optional[str]:
            for idx, mode in enumerate(tiers):
                full_cmd = build_recording_command(
                    ffmpeg_exe=ffmpeg_exe,
                    output_path=self.output_path,
                    win=win,
                    width=width,
                    height=height,
                    audio_dev=cur_audio_dev,
                    mode=mode,
                    dda_offset=dda_offset,
                )
                proc = _spawn(full_cmd)
                # Verify startup liveness on ALL tiers so immediate failures never cache or report false success.
                for _ in range(7):
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                if proc.poll() is not None and proc.returncode != 0:
                    if self._stderr_thread and self._stderr_thread.is_alive():
                        self._stderr_thread.join(timeout=0.5)
                    self._stderr_thread = None
                    self._process = None
                    if self.output_path is not None:
                        try:
                            self.output_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                    if log_cb and idx < len(tiers) - 1:
                        log_cb(
                            f"[Record] {_RECORD_MODE_LABELS.get(mode, mode)} failed at startup — trying fallback..."
                        )
                    continue
                return mode
            return None

        try:
            active_mode = _try_tiers(audio_dev)
            if active_mode is None and audio_dev is not None:
                # A broken/unplugged DirectShow audio device fails every tier; invalidate cache and retry video-only.
                _AUDIO_DEVICE_CACHE.pop(str(ffmpeg_exe.resolve()), None)
                if log_cb:
                    log_cb(
                        f"[Record] DirectShow audio device '{audio_dev}' failed — retrying video-only..."
                    )
                audio_dev = None
                active_mode = _try_tiers(None)

            if active_mode is None:
                err_detail = self.last_error or "ffmpeg exited immediately"
                return False, f"Failed to start recording: {err_detail}"

            _CAPTURE_MODE_CACHE[cache_key] = active_mode
            if log_cb:
                enc_label = _RECORD_MODE_LABELS.get(active_mode, active_mode)
                if audio_dev:
                    log_cb(
                        f"[Record] Capturing AirPlay window ({width}x{height}) [{enc_label}] + audio '{audio_dev}'"
                    )
                else:
                    log_cb(
                        f"[Record] Capturing AirPlay window ({width}x{height}) [{enc_label}] video-only "
                        "(enable Windows Stereo Mix or VB-Cable for desktop audio capture)."
                    )
            return True, str(self.output_path)
        except Exception as exc:
            self._process = None
            return False, f"Failed to start ffmpeg: {exc}"

    def stop(self) -> Optional[Path]:
        if not self._process:
            if self.output_path and self.output_path.is_file() and self.output_path.stat().st_size > 0:
                return self.output_path
            return None

        proc = self._process
        if proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write("q\n")
                    proc.stdin.flush()
                    proc.stdin.close()
                proc.wait(timeout=8.0)
            except Exception:
                from uxplay_backend import terminate_process_tree

                terminate_process_tree(proc)
        elif proc.stdin:
            try:
                proc.stdin.close()
            except Exception:
                pass

        if self._stderr_thread and self._stderr_thread.is_alive():
            self._stderr_thread.join(timeout=1.0)
        self._stderr_thread = None
        self._process = None

        out_path = self.output_path
        if out_path is not None:
            try:
                if out_path.is_file() and out_path.stat().st_size > 0:
                    return out_path
                out_path.unlink(missing_ok=True)
            except OSError:
                pass
        return None


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _format_usb_snapshot_error(raw_output: str, returncode: int) -> str:
    clean = _ANSI_ESCAPE_RE.sub("", raw_output or "").strip()
    low = clean.lower()
    if "usbmuxd" in low or "connectionfailedtousbmuxd" in low:
        return "Apple Mobile Device Service (usbmuxd) is not running. Open the 'Apple Devices' app once, then retry."
    if any(
        k in low
        for k in (
            "no device",
            "not found",
            "not connected",
            "devicenotfounderror",
        )
    ):
        return "No iPhone detected over USB-C. Unlock your iPhone and plug in the USB-C cable."
    if any(k in low for k in ("passcode", "password", "not paired", "notpaired", "denied", "trust")):
        return "iPhone is locked or not trusted. Unlock your iPhone and tap 'Trust This Computer'."
    if "developer mode" in low or "developermode" in low:
        return "Developer Mode is disabled on your iPhone. Enable Settings → Privacy & Security → Developer Mode and reboot."
    if "developer disk image" in low or "ddi" in low or "not mounted" in low:
        return "Developer Disk Image (DDI) is not mounted yet. Open 'Diagnostics & Log' and click 'Prepare iPhone (Dev Mode / DDI)'."
    lines = [
        ln.strip()
        for ln in clean.splitlines()
        if ln.strip() and "run again with -v" not in ln.lower()
    ]
    if lines:
        return f"USB snapshot failed: {lines[-1]}"
    return f"USB snapshot failed (exit code {returncode})."


def capture_usb_silent_screenshot(
    captures_dir: Path,
    timeout_sec: float = 15.0,
    proc_holder: Optional[list[subprocess.Popen]] = None,
) -> tuple[bool, str]:
    """Capture a raw PNG directly from the plugged-in iPhone via pymobiledevice3 DVT screenshot."""
    captures_dir.mkdir(parents=True, exist_ok=True)
    out_path = captures_dir / f"usb_snap_{_timestamp_ms()}.png"

    cmd = [
        sys.executable,
        "-m",
        "pymobiledevice3",
        "developer",
        "dvt",
        "screenshot",
        str(out_path),
        "--userspace",
    ]

    proc: Optional[subprocess.Popen] = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_no_window_flags(),
        )
        if proc_holder is not None:
            proc_holder.append(proc)

        stdout_txt, stderr_txt = proc.communicate(timeout=timeout_sec)
        if (
            proc.returncode == 0
            and out_path.is_file()
            and out_path.stat().st_size > 8
            and out_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
        ):
            return True, str(out_path)

        out_path.unlink(missing_ok=True)
        combined = f"{stderr_txt or ''}\n{stdout_txt or ''}"
        return False, _format_usb_snapshot_error(combined, proc.returncode)
    except subprocess.TimeoutExpired:
        if proc is not None:
            from uxplay_backend import terminate_process_tree

            terminate_process_tree(proc)
            try:
                proc.communicate(timeout=2.0)
            except Exception:
                pass
        out_path.unlink(missing_ok=True)
        return False, f"USB snapshot timed out ({int(timeout_sec)}s). Make sure your iPhone is unlocked and connected via USB-C."
    except Exception as exc:
        out_path.unlink(missing_ok=True)
        return False, f"USB snapshot error: {exc}"
    finally:
        if proc_holder is not None and proc is not None and proc in proc_holder:
            proc_holder.remove(proc)
