# PC AirPlay Studio

Hardware-accelerated iPhone screen mirroring, lossless ALAC audio, and zero-CPU capture studio for Windows 10/11.

## Features
- **Silent USB Direct (Zero AirPlay / Zero Bonjour):** Streams native HEVC + 48 kHz AAC-ELD directly over USB-C via Apple CoreDevice `DisplayService` (`pymobiledevice3`) into an in-process GStreamer `NVDEC` / `D3D11` pipeline.
- **Instant Replay (`Ctrl+Shift+R`):** Rolling 20-second IDR-aligned compressed HEVC + audio buffer with zero video re-encoding (`-c:v copy`, exact VFR timestamps).
- **Occlusion-Free Native Frame Grab (`Ctrl+S`):** Extracts the newest full-resolution PNG straight from the live HEVC stream in Silent USB Direct (falls back to window capture in AirPlay).
- **Zero-CPU Direct MP4 Recording (`Ctrl+R`):** Direct HEVC stream copy in Silent USB Direct (immune to overlapping/moved windows), and GPU-accelerated **DXGI `ddagrab` + `h264_nvenc`** (with automatic fallback) in AirPlay modes.
- **USB Silent Snapshot (`Ctrl+Shift+S`):** Captures a raw PNG over USB via Apple DVT without starting screen mirroring.
- **Modern Windows Pipelines:** GStreamer `wasapi2sink` low-latency audio (hot-plug safe, auto-fallback to `wasapisink`), native `iphlpapi` network/USB-C detection (locale-independent, zero polling subprocesses), and instant-render PySide6 dark-graphite UI.

---

## Option 1: One-Click Windows Installer (Recommended)

1. Download **`PC-AirPlay-Studio-Setup.exe`** from the [**Latest Release**](https://github.com/1mrne/Airplay/releases/latest).
2. Double-click it and click **Install / Update**.

The installer automatically downloads and sets up:
- Latest **PC AirPlay Studio** source from this repository
- **Python 3.12** (if not already installed) + `.venv` & all Python packages
- **UxPlay + GStreamer** hardware decoder runtime
- **FFmpeg** via `winget` (for MP4 recording & 20s Replay)
- **Apple Devices** USB driver check (`usbmuxd`)
- **AirPlay** Desktop & Start Menu shortcuts

*(Re-running `PC-AirPlay-Studio-Setup.exe` later updates your install in place while keeping your `captures/`, `logs/`, and settings.)*

---

## Option 2: Manual / Developer Setup

**Requirements:** Windows 10/11, Python 3.11+ (3.12 recommended), and **Apple Devices** (Microsoft Store) or **iTunes** (for USB driver / Bonjour).

```powershell
git clone https://github.com/1mrne/Airplay.git
cd Airplay
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
```

Launch with zero console window (double-click **`Launch PC AirPlay Studio.vbs`** or run):
```powershell
.\.venv\Scripts\pythonw.exe AirPlay.pyw
```

Create Desktop (`AirPlay.lnk`) & Start Menu shortcuts (double-click **`Create Desktop Launcher.bat`** or run):
```powershell
powershell -ExecutionPolicy Bypass -File .\update_desktop_shortcut.ps1
```

Run the test suite:
```powershell
.\.venv\Scripts\pip install pytest
.\.venv\Scripts\python.exe -m pytest -v
```

---

## Keyboard Shortcuts

| Shortcut | Action |
| :--- | :--- |
| `Ctrl+Enter` | Start / Stop Receiver |
| `Ctrl+S` | Screenshot (Native HEVC frame in USB Direct / Window PNG in AirPlay) |
| `Ctrl+Shift+S` | USB Silent Snapshot (raw DVT PNG without mirroring) |
| `Ctrl+R` | Start / Stop MP4 Recording |
| `Ctrl+Shift+R` | Save Replay (last 20s, Silent USB Direct) |
| `Ctrl+O` | Open Captures Folder |
| `Ctrl+B` | Boost mDNS Discovery (AirPlay modes) |
| `F11` | Toggle Fullscreen on the mirrored iPhone window (`Esc` to exit) |

---

## Building the Installer `.exe` Yourself

Uses Windows' built-in `.NET Framework 4.x` compiler (`csc.exe`) — no Visual Studio or extra SDK needed:

```powershell
powershell -ExecutionPolicy Bypass -File .\build_installer.ps1
```

Outputs `dist\PC-AirPlay-Studio-Setup.exe` (~40 KB).
