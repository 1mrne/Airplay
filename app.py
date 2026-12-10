"""PC AirPlay Studio — Clean, hardware-accelerated iOS AirPlay receiver for Windows 11."""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
from typing import TYPE_CHECKING, Any, Callable, Optional

from PySide6.QtCore import QFileSystemWatcher, QPoint, QPointF, QRect, QRectF, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QCloseEvent,
    QFont,
    QIcon,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QShortcut,
)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSystemTrayIcon,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from uxplay_backend import (
    DECODER_MODES,
    PERFORMANCE_PRESETS,
    RESOLUTION_PROFILES,
    TRANSPORT_MODES,
)
from win32_helpers import (
    EVENT_SYSTEM_FOREGROUND,
    GA_ROOT,
    MOD_NOREPEAT,
    VK_ESCAPE,
    VK_F11,
    WINEVENT_OUTOFCONTEXT,
    WINEVENTPROC,
    WM_HOTKEY,
    WindowFullscreenManager,
    get_user32,
    get_user_data_dir,
    is_mirrored_video_hwnd,
    set_owner_only_acl,
)

if TYPE_CHECKING:
    from capture_manager import RecordingSession
    from discovery_helper import BleDiscoveryBeacon, MdnsDiscoveryBooster
    from network_doctor import NetworkDiagnostics, UsbLinkInfo

BASE_DIR = Path(__file__).resolve().parent
CAPTURES_DIR = BASE_DIR / "captures"
DATA_DIR = get_user_data_dir()
CONFIG_PATH = DATA_DIR / "config.json"
KEY_PATH = DATA_DIR / "uxplay.pem"
COVER_ART_PATH = CAPTURES_DIR / "current_cover.jpg"
METADATA_PATH = CAPTURES_DIR / "current_track.txt"
IPC_SERVER_NAME = "PCAirPlayStudio_IPC"
_HOTKEY_ID_F11 = 0x5011
_HOTKEY_ID_ESC = 0x5012


def is_mac_device_id(dev_id: str) -> bool:
    """Return True if *dev_id* matches AirPlay's colon-separated MAC deviceID format."""
    return bool(re.fullmatch(r"[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}", dev_id.strip()))


def migrate_legacy_runtime_files(
    base_dir: Path = BASE_DIR,
    data_dir: Path = DATA_DIR,
) -> None:
    """Safely move legacy config.json and uxplay.pem from the source tree into per-user AppData."""
    data_dir.mkdir(parents=True, exist_ok=True)
    for filename, is_key in (("config.json", False), ("uxplay.pem", True)):
        src = base_dir / filename
        dst = data_dir / filename
        if not src.is_file():
            continue
        try:
            src_size = src.stat().st_size
            if not dst.exists():
                shutil.copy2(src, dst)
            if dst.is_file() and (dst.stat().st_size == src_size or dst.stat().st_size > 0):
                if is_key:
                    set_owner_only_acl(dst)
                src.unlink()
        except OSError:
            pass


STYLESHEET = """
QMainWindow, QWidget#CentralRoot {
    background-color: #090B0E;
    color: #EEF2F7;
    font-family: "Segoe UI Variable Text", "Segoe UI", sans-serif;
    font-size: 13px;
}
QWidget#DeckContainer {
    background: transparent;
}
QFrame.Card {
    background-color: #11151C;
    border: 1px solid #1E2633;
    border-radius: 12px;
}
QFrame#HeroCard {
    background-color: #10141B;
    border: 1px solid #222B3A;
    border-radius: 14px;
}
QFrame.SubCard {
    background-color: #0D1117;
    border: 1px solid #1B2330;
    border-radius: 8px;
}
QFrame#SegmentedRail {
    background-color: #0B0E14;
    border: 1px solid #1C2432;
    border-radius: 10px;
}
QPushButton.RailSegment {
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 7px 14px;
    color: #7C889B;
    font-size: 12px;
    font-weight: 500;
}
QPushButton.RailSegment:hover {
    color: #CBD5E1;
    background-color: rgba(255, 255, 255, 8);
}
QPushButton.RailSegment[active="true"] {
    background-color: #182130;
    border: 1px solid rgba(56, 189, 248, 115);
    color: #EEF2F7;
    font-weight: 600;
}
QPushButton.RailSegment:disabled {
    color: #465063;
    background-color: transparent;
    border-color: transparent;
}
QPushButton.RailSegment[active="true"]:disabled {
    background-color: #131924;
    border: 1px solid rgba(56, 189, 248, 48);
    color: #7C889B;
}
QLabel#Wordmark {
    color: #F8FAFC;
    font-family: "Segoe UI Variable Display", "Segoe UI Variable Text", "Segoe UI", sans-serif;
    font-size: 18px;
    font-weight: 600;
    letter-spacing: -0.3px;
}
QLabel.SectionTitle {
    color: #E2E8F0;
    font-size: 13px;
    font-weight: 600;
}
QLabel.Secondary {
    color: #94A3B8;
    font-size: 13px;
    font-weight: 400;
}
QLabel.Muted {
    color: #7C889B;
    font-size: 12px;
    font-weight: 400;
}
QLabel.ValueText {
    color: #EEF2F7;
    font-size: 12px;
    font-weight: 500;
}
QLabel.MonoValue {
    color: #EEF2F7;
    font-family: "Cascadia Mono", "Cascadia Code", "Consolas", monospace;
    font-size: 12px;
    font-weight: 500;
}
QLineEdit, QComboBox {
    background-color: #0D1117;
    border: 1px solid #222B3A;
    border-radius: 8px;
    padding: 8px 12px;
    color: #EEF2F7;
    font-size: 13px;
    min-height: 20px;
}
QLineEdit:focus, QComboBox:focus {
    border: 1px solid #38BDF8;
}
QLineEdit:disabled, QComboBox:disabled {
    color: #4E5869;
    background-color: #0B0E14;
    border-color: #161C26;
}
QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 28px;
    border-left: 1px solid #1C2432;
}
QComboBox::down-arrow {
    width: 0px;
    height: 0px;
    border-left: 4px solid transparent;
    border-right: 4px solid transparent;
    border-top: 5px solid #7C889B;
}
QComboBox::down-arrow:disabled {
    border-top-color: #465063;
}
QComboBox QAbstractItemView {
    background-color: #11151C;
    color: #EEF2F7;
    selection-background-color: #1C2738;
    selection-color: #EEF2F7;
    border: 1px solid #253042;
    padding: 4px;
    outline: 0;
}
QPushButton {
    background-color: #171D28;
    border: 1px solid #242E3F;
    border-radius: 8px;
    padding: 8px 14px;
    color: #E2E8F0;
    font-size: 12.5px;
    font-weight: 500;
}
QPushButton:hover {
    background-color: #1E2736;
    border-color: #34435C;
    color: #F8FAFC;
}
QPushButton:pressed {
    background-color: #121720;
}
QPushButton:disabled {
    color: #4B5568;
    background-color: #10141C;
    border-color: #181F2B;
}
QPushButton.DeckBtn {
    background-color: #141A24;
    border: 1px solid #222C3D;
    border-radius: 9px;
    padding: 10px 12px;
    color: #E2E8F0;
    font-size: 12.5px;
    font-weight: 500;
    text-align: left;
}
QPushButton.DeckBtn:hover {
    background-color: #1B2433;
    border-color: rgba(56, 189, 248, 105);
    color: #F8FAFC;
}
QPushButton.DeckBtn:pressed {
    background-color: #11161F;
}
QPushButton.DeckBtn:disabled {
    color: #465063;
    background-color: #0E1219;
    border-color: #171E2A;
}
QPushButton.QuietBtn {
    background-color: transparent;
    border: 1px solid #222B3A;
    padding: 7px 12px;
    color: #94A3B8;
    font-weight: 500;
}
QPushButton.QuietBtn:hover {
    background-color: #171D28;
    border-color: #334155;
    color: #F8FAFC;
}
QPushButton.QuietBtn:pressed {
    background-color: #11151C;
}
QPushButton#PrimaryStart {
    background-color: #38BDF8;
    border: 1px solid #56CCF9;
    border-radius: 9px;
    color: #06131D;
    font-weight: 600;
    font-size: 13px;
    padding: 8px 20px;
}
QPushButton#PrimaryStart:hover {
    background-color: #60CEFA;
    border-color: #7DD8FC;
}
QPushButton#PrimaryStart:pressed {
    background-color: #0EA5E9;
}
QPushButton#PrimaryStart:disabled {
    background-color: #1A2838;
    border-color: #243548;
    color: #64748B;
}
QPushButton#PrimaryStop {
    background-color: #E11D48;
    border: 1px solid #F43F5E;
    border-radius: 9px;
    color: #FFFFFF;
    font-weight: 600;
    font-size: 13px;
    padding: 8px 20px;
}
QPushButton#PrimaryStop:hover {
    background-color: #BE123C;
}
QPushButton#PrimaryStop:pressed {
    background-color: #9F1239;
}
QPushButton#RecordActive {
    background-color: #2A1219;
    border: 1px solid rgba(244, 63, 94, 150);
    border-radius: 9px;
    color: #FDA4AF;
    font-weight: 600;
    padding: 10px 12px;
    text-align: left;
}
QPushButton#QuitBtn {
    background-color: transparent;
    border: 1px solid #222B3A;
    padding: 7px 12px;
    color: #94A3B8;
    font-weight: 500;
}
QPushButton#QuitBtn:hover {
    background-color: rgba(244, 63, 94, 34);
    border-color: rgba(244, 63, 94, 115);
    color: #FDA4AF;
}
QPushButton#QuitBtn:pressed {
    background-color: rgba(244, 63, 94, 58);
}
QPushButton.ModeBtn {
    background-color: #0D1117;
    border: 1px solid #1E2633;
    border-radius: 9px;
    padding: 10px 10px;
    text-align: center;
    font-size: 12px;
    font-weight: 500;
    color: #8A96A8;
}
QPushButton.ModeBtn:hover {
    background-color: #151C27;
    border-color: #2E3A4E;
    color: #EEF2F7;
}
QPushButton.ModeBtn[active="true"] {
    background-color: #162231;
    border: 1px solid rgba(56, 189, 248, 125);
    color: #F8FAFC;
    font-weight: 600;
}
QPushButton.ModeBtn:disabled {
    color: #465063;
    background-color: #0B0E14;
    border-color: #151B24;
}
QTabWidget::pane {
    border: none;
    background: transparent;
    margin-top: 4px;
}
QTabBar {
    background: transparent;
}
QTabBar::tab {
    background: transparent;
    color: #7C889B;
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 7px 16px;
    margin-right: 6px;
    font-weight: 500;
    font-size: 12.5px;
}
QTabBar::tab:hover {
    color: #E2E8F0;
    background-color: #11161F;
}
QTabBar::tab:selected {
    color: #F8FAFC;
    background-color: #161E2B;
    border: 1px solid #263347;
    font-weight: 600;
}
QPlainTextEdit {
    background-color: #080A0D;
    border: 1px solid #1B2330;
    border-radius: 9px;
    color: #CBD5E1;
    font-family: "Cascadia Mono", "Cascadia Code", "Consolas", monospace;
    font-size: 11px;
    padding: 12px;
}
QScrollBar:vertical {
    background: #080A0D;
    width: 8px;
    margin: 4px 2px;
    border-radius: 4px;
}
QScrollBar::handle:vertical {
    background: #232C3C;
    min-height: 24px;
    border-radius: 4px;
}
QScrollBar::handle:vertical:hover {
    background: #35445C;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
"""


def _default_config() -> dict[str, Any]:
    return {
        "receiver_name": "PC AirPlay Studio",
        "preset_key": "moonlight",
        "transport_mode": "auto",
        "resolution_key": "4k_supersampled",
        "decoder_key": "nvdec",
        "low_latency_audio": True,
        "require_pin": False,
        "h265": True,
        "srgb": False,
        "audio_only": False,
        "ble_beacon": True,
        "restrict_devices": False,
        "server_mac": "",
        "trusted_devices": [],
    }


def load_app_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Load persisted settings and trusted device IDs from config.json."""
    data = _default_config()
    if not path.is_file():
        return data
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key in data:
                if key in raw and key != "trusted_devices":
                    data[key] = raw[key]
            if "transport_mode" not in raw and "transport" in raw:
                data["transport_mode"] = str(raw["transport"])
            raw_devices = raw.get("trusted_devices", [])
            cleaned: list[dict[str, str]] = []
            seen: set[str] = set()
            if isinstance(raw_devices, list):
                for item in raw_devices:
                    if isinstance(item, str) and item.strip():
                        dev_id = item.strip()
                        if dev_id not in seen:
                            seen.add(dev_id)
                            cleaned.append({"id": dev_id, "label": "iOS Device"})
                    elif isinstance(item, dict):
                        dev_id = str(item.get("id", "")).strip()
                        label = str(item.get("label", "iOS Device")).strip() or "iOS Device"
                        if dev_id and dev_id not in seen:
                            seen.add(dev_id)
                            cleaned.append({"id": dev_id, "label": label})
            data["trusted_devices"] = cleaned
    except Exception:
        pass
    return data


def save_app_config(data: dict[str, Any], path: Path = CONFIG_PATH) -> None:
    """Atomically persist settings and trusted device IDs to config.json."""
    tmp_path = path.with_suffix(".json.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass


def parse_track_metadata(path: Path) -> tuple[str, str, str]:
    """Parse UxPlay -md metadata text file into (title, artist, album)."""
    if not path.is_file():
        return ("No track playing", "—", "—")
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        return ("No track playing", "—", "—")
    if not text:
        return ("No track playing", "—", "—")

    title = ""
    artist = ""
    album = ""
    unlabeled: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if ":" in line:
            key, val = line.split(":", 1)
            k = key.strip().lower()
            v = val.strip()
            if k in ("title", "name", "song") and v:
                title = v
            elif k == "artist" and v:
                artist = v
            elif k == "album" and v:
                album = v
        else:
            unlabeled.append(line)

    if not title and unlabeled:
        title = unlabeled[0]
    if not artist and len(unlabeled) > 1:
        artist = unlabeled[1]
    if not album and len(unlabeled) > 2:
        album = unlabeled[2]

    return (
        title or "Unknown Title",
        artist or "Unknown Artist",
        album or "Unknown Album",
    )


class _TallyDot(QWidget):
    """Crisp 6px hardware tally indicator dot."""

    def __init__(self, color: str = "#5C5C62", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._color = QColor(color)
        self.setFixedSize(8, 8)

    def set_color(self, color: str) -> None:
        self._color = QColor(color)
        self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._color)
        painter.drawEllipse(1, 1, 6, 6)
        painter.end()


class StatusTally(QFrame):
    """Quiet recessed readout pairing a 6px tally dot with tabular telemetry text."""

    def __init__(
        self,
        text: str = "",
        dot_color: str = "#5C5C62",
        mono: bool = True,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._dot = _TallyDot(dot_color, self)
        self._lbl = QLabel(text, self)
        if mono:
            self._lbl.setProperty("class", "MonoValue")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 4, 12, 4)
        layout.setSpacing(8)
        layout.addWidget(self._dot, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self._lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        self._last_state: Optional[tuple[str, str, str, str, str]] = None
        self.set_state(dot_color, text)

    def text(self) -> str:
        return self._lbl.text()

    def setText(self, text: str) -> None:
        self._lbl.setText(text)

    def set_state(
        self,
        dot_color: str,
        text: str,
        text_color: str = "#EEF2F7",
        border_color: str = "#222B3A",
        bg_color: str = "#0D1117",
    ) -> None:
        state_key = (dot_color, text, text_color, border_color, bg_color)
        if state_key == self._last_state:
            return
        self._last_state = state_key
        self._dot.set_color(dot_color)
        self._lbl.setText(text)
        self._lbl.setStyleSheet(
            f"color: {text_color}; background: transparent; border: none; padding: 0;"
        )
        self.setStyleSheet(
            f"StatusTally {{ background-color: {bg_color}; border: 1px solid {border_color}; border-radius: 8px; }}"
        )


def _rounded_pixmap(src: QPixmap, size: int = 80, radius: int = 8, dpr: float = 1.0) -> QPixmap:
    dpr = max(1.0, float(dpr))
    target_px = max(1, int(round(size * dpr)))
    scaled = src.scaled(
        target_px,
        target_px,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    x = max(0, (scaled.width() - target_px) // 2)
    y = max(0, (scaled.height() - target_px) // 2)
    cropped = scaled.copy(x, y, target_px, target_px)

    out = QPixmap(target_px, target_px)
    out.fill(Qt.GlobalColor.transparent)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
    clip = QPainterPath()
    r = radius * dpr
    clip.addRoundedRect(0, 0, target_px, target_px, r, r)
    painter.setClipPath(clip)
    painter.drawPixmap(0, 0, cropped)
    painter.end()
    out.setDevicePixelRatio(dpr)
    return out


def _enable_dark_titlebar(hwnd: int) -> None:
    """Apply Windows 11 dark title bar attribute."""
    try:
        dwmapi = ctypes.WinDLL("dwmapi")
        dwmapi.DwmSetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        value = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(
            wintypes.HWND(hwnd), 20, ctypes.byref(value), ctypes.sizeof(value)
        )
    except Exception:
        pass


def _create_app_icon(base_dir: Path) -> QIcon:
    ico_path = base_dir / "bin" / "uxplay" / "icon.ico"
    if ico_path.is_file():
        icon = QIcon(str(ico_path))
        if not icon.isNull():
            return icon

    pix = QPixmap(128, 128)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
    painter.setBrush(QColor("#19191B"))
    painter.setPen(QColor("#2E2E32"))
    painter.drawRoundedRect(8, 8, 112, 112, 24, 24)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#EDEDED"))
    painter.drawRoundedRect(28, 32, 72, 48, 8, 8)
    painter.drawPolygon([QPoint(64, 68), QPoint(44, 96), QPoint(84, 96)])
    painter.setBrush(QColor("#4CC38A"))
    painter.drawEllipse(86, 20, 12, 12)
    painter.end()
    return QIcon(pix)


class ToggleSwitch(QCheckBox):
    """Crisp pill toggle switch rendered in anodized graphite."""

    _TRACK_W = 36
    _TRACK_H = 20
    _GAP = 12

    def __init__(self, text: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def sizeHint(self) -> QSize:
        fm = self.fontMetrics()
        text_w = fm.horizontalAdvance(self.text()) + 8 if self.text() else 0
        h = max(self._TRACK_H + 4, fm.height() + 4)
        return QSize(self._TRACK_W + self._GAP + text_w, h)

    def hitButton(self, pos: QPoint) -> bool:
        return self.rect().contains(pos)

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        enabled = self.isEnabled()
        checked = self.isChecked()

        track_y = (self.height() - self._TRACK_H) // 2
        track_rect = QRect(0, track_y, self._TRACK_W, self._TRACK_H)

        if not enabled:
            track_color = QColor("#1D3342") if checked else QColor("#151A24")
            knob_color = QColor("#0D1117") if checked else QColor("#465063")
            text_color = QColor("#4B5568")
        elif checked:
            track_color = QColor("#38BDF8")
            knob_color = QColor("#06131D")
            text_color = QColor("#EEF2F7")
        else:
            track_color = QColor("#222B3A")
            knob_color = QColor("#94A3B8")
            text_color = QColor("#94A3B8")

        # Draw pill track
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(track_color)
        painter.drawRoundedRect(track_rect, self._TRACK_H / 2, self._TRACK_H / 2)

        # Draw knob
        knob_d = self._TRACK_H - 4
        knob_x = (self._TRACK_W - knob_d - 2) if checked else 2
        knob_y = track_y + 2
        painter.setBrush(knob_color)
        painter.drawEllipse(knob_x, knob_y, knob_d, knob_d)

        # Draw label
        if self.text():
            painter.setPen(text_color)
            text_rect = QRect(
                self._TRACK_W + self._GAP,
                0,
                self.width() - (self._TRACK_W + self._GAP),
                self.height(),
            )
            painter.drawText(
                text_rect,
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                self.text(),
            )

        painter.end()


def _make_vector_icon(kind: str, color: str = "#CBD5E1", size: int = 16) -> QIcon:
    """Paint crisp 2x-DPI minimal 1.5px geometric vector icons with zero external assets."""
    scale = 2
    px = size * scale
    pix = QPixmap(px, px)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.scale(scale, scale)
    c = QColor(color)
    pen = QPen(c, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    if kind == "camera":
        p.drawRoundedRect(QRectF(2.0, 4.0, 12.0, 9.0), 2.2, 2.2)
        p.drawLine(QPointF(5.5, 4.0), QPointF(6.5, 2.5))
        p.drawLine(QPointF(6.5, 2.5), QPointF(9.5, 2.5))
        p.drawLine(QPointF(9.5, 2.5), QPointF(10.5, 4.0))
        p.drawEllipse(QPointF(8.0, 8.5), 2.3, 2.3)
    elif kind == "record":
        p.drawEllipse(QPointF(8.0, 8.0), 5.8, 5.8)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c)
        p.drawEllipse(QPointF(8.0, 8.0), 2.7, 2.7)
    elif kind == "replay":
        p.drawArc(QRectF(2.5, 2.5, 11.0, 11.0), 40 * 16, 275 * 16)
        p.drawLine(QPointF(3.2, 5.2), QPointF(3.2, 2.5))
        p.drawLine(QPointF(3.2, 5.2), QPointF(6.0, 5.2))
    elif kind == "fullscreen":
        p.drawLine(QPointF(2.5, 5.8), QPointF(2.5, 2.5))
        p.drawLine(QPointF(2.5, 2.5), QPointF(5.8, 2.5))
        p.drawLine(QPointF(10.2, 2.5), QPointF(13.5, 2.5))
        p.drawLine(QPointF(13.5, 2.5), QPointF(13.5, 5.8))
        p.drawLine(QPointF(2.5, 10.2), QPointF(2.5, 13.5))
        p.drawLine(QPointF(2.5, 13.5), QPointF(5.8, 13.5))
        p.drawLine(QPointF(10.2, 13.5), QPointF(13.5, 13.5))
        p.drawLine(QPointF(13.5, 13.5), QPointF(13.5, 10.2))
    elif kind == "usb":
        p.drawRoundedRect(QRectF(4.8, 2.0, 6.4, 4.4), 1.0, 1.0)
        p.drawRoundedRect(QRectF(3.6, 6.4, 8.8, 4.2), 1.6, 1.6)
        p.drawLine(QPointF(8.0, 10.6), QPointF(8.0, 14.0))
    elif kind == "folder":
        path = QPainterPath()
        path.moveTo(2.0, 4.5)
        path.lineTo(2.0, 12.5)
        path.lineTo(14.0, 12.5)
        path.lineTo(14.0, 5.2)
        path.lineTo(8.2, 5.2)
        path.lineTo(6.8, 3.5)
        path.lineTo(2.8, 3.5)
        path.closeSubpath()
        p.drawPath(path)
    elif kind == "bolt":
        path = QPainterPath()
        path.moveTo(9.2, 1.8)
        path.lineTo(3.6, 8.6)
        path.lineTo(7.8, 8.6)
        path.lineTo(6.8, 14.2)
        path.lineTo(12.4, 7.4)
        path.lineTo(8.2, 7.4)
        path.closeSubpath()
        p.drawPath(path)

    p.end()
    pix.setDevicePixelRatio(scale)
    return QIcon(pix)


class SegmentedRail(QFrame):
    """Hardware-style recessed segmented selector implementing the QComboBox data API."""

    currentIndexChanged = Signal(int)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("SegmentedRail")
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(3, 3, 3, 3)
        self._layout.setSpacing(3)
        self._items: list[tuple[QPushButton, Any]] = []
        self._current_index: int = -1

    def addItem(self, label: str, data: Any = None, tooltip: str = "") -> None:
        idx = len(self._items)
        btn = QPushButton(label, self)
        btn.setProperty("class", "RailSegment")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        if tooltip:
            btn.setToolTip(tooltip)
        btn.clicked.connect(lambda _checked=False, i=idx: self.setCurrentIndex(i))
        self._layout.addWidget(btn, 1)
        self._items.append((btn, data))
        if self._current_index < 0:
            self._apply_active(0)

    def count(self) -> int:
        return len(self._items)

    def findData(self, value: Any) -> int:
        for i, (_btn, data) in enumerate(self._items):
            if data == value:
                return i
        return -1

    def currentData(self) -> Any:
        if 0 <= self._current_index < len(self._items):
            return self._items[self._current_index][1]
        return None

    def currentIndex(self) -> int:
        return self._current_index

    def _apply_active(self, idx: int) -> None:
        self._current_index = idx
        for i, (btn, _data) in enumerate(self._items):
            btn.setProperty("active", "true" if i == idx else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def setCurrentIndex(self, idx: int) -> None:
        if idx < 0 or idx >= len(self._items) or idx == self._current_index:
            return
        self._apply_active(idx)
        if not self.signalsBlocked():
            self.currentIndexChanged.emit(idx)


class SignalDeckWidget(QFrame):
    """Minimal obsidian live signal telemetry strip with optical link trace & real FPS sparkline."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(96)
        self.setMaximumHeight(104)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._state: str = "Offline"
        self._source_label: str = "iPhone"
        self._link_label: str = "USB-C / Wi-Fi"
        self._pipeline_label: str = "NVDEC · 4K HEVC"
        self._fps: Optional[float] = None
        self._audio_only: bool = False
        self._fps_history: deque[float] = deque(maxlen=48)

    def set_telemetry(
        self,
        *,
        state: Optional[str] = None,
        source_label: Optional[str] = None,
        link_label: Optional[str] = None,
        pipeline_label: Optional[str] = None,
        audio_only: Optional[bool] = None,
    ) -> None:
        changed = False
        if state is not None and state != self._state:
            self._state = state
            if state != "Connected":
                self._fps = None
                self._fps_history.clear()
            changed = True
        if source_label is not None and source_label != self._source_label:
            self._source_label = source_label
            changed = True
        if link_label is not None and link_label != self._link_label:
            self._link_label = link_label
            changed = True
        if pipeline_label is not None and pipeline_label != self._pipeline_label:
            self._pipeline_label = pipeline_label
            changed = True
        if audio_only is not None and audio_only != self._audio_only:
            self._audio_only = audio_only
            changed = True
        if changed:
            self.update()

    def push_fps(self, fps: float) -> None:
        self._fps = float(fps)
        self._fps_history.append(max(0.0, float(fps)))
        self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        w = float(self.width())
        h = float(self.height())
        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)

        is_live = self._state == "Connected"
        is_standby = self._state == "Waiting for iPhone..."
        is_warn = self._state in ("Unlock iPhone & Trust", "Enable Developer Mode")

        if is_live:
            accent = QColor("#34D399")
            border_c = QColor(52, 211, 153, 88)
            status_txt = "ALAC LIVE" if self._audio_only else (
                f"{self._fps:.1f} FPS" if self._fps is not None else "SIGNAL LOCK"
            )
            sub_txt = "Lossless audio stream" if self._audio_only else "Active mirror telemetry"
        elif is_warn:
            accent = QColor("#F59E0B")
            border_c = QColor(245, 158, 11, 95)
            status_txt = "ACTION NEEDED"
            sub_txt = self._state
        elif is_standby:
            accent = QColor("#38BDF8")
            border_c = QColor(56, 189, 248, 82)
            status_txt = "STANDBY"
            sub_txt = "Listening for iPhone signal"
        else:
            accent = QColor("#4B5568")
            border_c = QColor("#1E2633")
            status_txt = "OFFLINE"
            sub_txt = "Press Start Receiver to arm signal path"

        # Panel surface
        bg_grad = QLinearGradient(0.0, 0.0, 0.0, h)
        bg_grad.setColorAt(0.0, QColor("#121721"))
        bg_grad.setColorAt(1.0, QColor("#0C1017"))
        p.setBrush(QBrush(bg_grad))
        p.setPen(QPen(border_c, 1.0))
        p.drawRoundedRect(rect, 12.0, 12.0)

        # Subtle top accent hairline (1px optical beam when armed or live)
        if is_live or is_standby or is_warn:
            beam_grad = QLinearGradient(20.0, 0.0, w - 20.0, 0.0)
            beam_grad.setColorAt(0.0, QColor(accent.red(), accent.green(), accent.blue(), 0))
            beam_grad.setColorAt(0.5, QColor(accent.red(), accent.green(), accent.blue(), 145))
            beam_grad.setColorAt(1.0, QColor(accent.red(), accent.green(), accent.blue(), 0))
            p.setPen(QPen(QBrush(beam_grad), 1.2))
            p.drawLine(QPointF(20.0, 1.0), QPointF(w - 20.0, 1.0))

        pad_x = 20.0
        top_y = 26.0

        mono_font = QFont("Cascadia Mono", 9)
        mono_font.setWeight(QFont.Weight.DemiBold)
        ui_font = QFont("Segoe UI Variable Text", 9)
        ui_font.setWeight(QFont.Weight.Medium)
        big_mono = QFont("Cascadia Mono", 13)
        big_mono.setWeight(QFont.Weight.Bold)

        # Left-to-right 3-node signal path (occupies left ~66% of deck)
        path_right = max(320.0, w - 235.0)
        nodes = [
            (self._source_label, True),
            (self._link_label, is_live or is_standby),
            (self._pipeline_label, is_live),
        ]

        p.setFont(mono_font)
        fm = p.fontMetrics()
        pill_rects: list[QRectF] = []
        avail_w = max(240.0, path_right - pad_x)
        max_pill_w = max(84.0, (avail_w - 48.0) / 3.0)
        pill_widths = [
            min(max_pill_w, max(68.0, float(fm.horizontalAdvance(txt)) + 22.0))
            for txt, _ in nodes
        ]
        gap = max(14.0, (avail_w - sum(pill_widths)) / 2.0)

        cur_x = pad_x
        for pw in pill_widths:
            pill_rects.append(QRectF(cur_x, top_y - 12.0, pw, 24.0))
            cur_x += pw + gap

        # Connecting traces between nodes
        line_color = QColor(accent.red(), accent.green(), accent.blue(), 170 if is_live else 100) if (is_live or is_standby) else QColor("#202938")
        p.setPen(QPen(line_color, 1.2))
        for i in range(len(pill_rects) - 1):
            x1 = pill_rects[i].right() + 2.0
            x2 = pill_rects[i + 1].left() - 2.0
            if x2 > x1 + 4.0:
                p.drawLine(QPointF(x1, top_y), QPointF(x2, top_y))
                # Minimal directional chevron
                p.drawLine(QPointF(x2 - 4.0, top_y - 3.0), QPointF(x2, top_y))
                p.drawLine(QPointF(x2 - 4.0, top_y + 3.0), QPointF(x2, top_y))

        # Draw node pills
        for idx, ((label, active_node), pr) in enumerate(zip(nodes, pill_rects)):
            p.setBrush(QColor("#141B27") if active_node and (is_live or is_standby) else QColor("#0E131B"))
            p.setPen(
                QPen(
                    QColor(accent.red(), accent.green(), accent.blue(), 110)
                    if (active_node and (is_live or is_standby))
                    else QColor("#202938"),
                    1.0,
                )
            )
            p.drawRoundedRect(pr, 6.0, 6.0)
            p.setPen(QColor("#E2E8F0") if (is_live or is_standby or idx == 0) else QColor("#7C889B"))
            elided = fm.elidedText(label, Qt.TextElideMode.ElideRight, int(pr.width() - 12))
            p.drawText(pr, Qt.AlignmentFlag.AlignCenter, elided)

        # Bottom-left status caption
        p.setFont(ui_font)
        p.setPen(QColor("#7C889B"))
        p.drawText(QRectF(pad_x, h - 34.0, path_right - pad_x, 20.0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, sub_txt)

        # Vertical hairline divider before live telemetry column
        div_x = path_right + 16.0
        p.setPen(QPen(QColor("#1D2533"), 1.0))
        p.drawLine(QPointF(div_x, 14.0), QPointF(div_x, h - 14.0))

        # Right column: live numeric readout + real FPS sparkline
        right_x = div_x + 16.0
        right_w = max(80.0, w - right_x - pad_x)

        p.setFont(big_mono)
        p.setPen(accent if (is_live or is_warn) else (QColor("#EEF2F7") if is_standby else QColor("#64748B")))
        p.drawText(
            QRectF(right_x, 13.0, right_w, 26.0),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
            status_txt,
        )

        # Sparkline area
        spark_rect = QRectF(right_x, h - 38.0, right_w, 24.0)
        p.setPen(QPen(QColor("#1D2634"), 1.0))
        p.drawLine(
            QPointF(spark_rect.left(), spark_rect.bottom()),
            QPointF(spark_rect.right(), spark_rect.bottom()),
        )

        if is_live and len(self._fps_history) >= 2 and not self._audio_only:
            samples = list(self._fps_history)
            peak = max(65.0, max(samples) * 1.1)
            step = spark_rect.width() / max(1, len(samples) - 1)
            line_path = QPainterPath()
            fill_path = QPainterPath()
            for i, val in enumerate(samples):
                sx = spark_rect.left() + i * step
                ratio = max(0.0, min(1.0, val / peak))
                sy = spark_rect.bottom() - ratio * (spark_rect.height() - 2.0)
                if i == 0:
                    line_path.moveTo(sx, sy)
                    fill_path.moveTo(sx, spark_rect.bottom())
                    fill_path.lineTo(sx, sy)
                else:
                    line_path.lineTo(sx, sy)
                    fill_path.lineTo(sx, sy)
            fill_path.lineTo(spark_rect.left() + (len(samples) - 1) * step, spark_rect.bottom())
            fill_path.closeSubpath()

            fill_grad = QLinearGradient(0.0, spark_rect.top(), 0.0, spark_rect.bottom())
            fill_grad.setColorAt(0.0, QColor(accent.red(), accent.green(), accent.blue(), 56))
            fill_grad.setColorAt(1.0, QColor(accent.red(), accent.green(), accent.blue(), 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(fill_grad))
            p.drawPath(fill_path)

            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(accent, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.drawPath(line_path)
        else:
            # Quiet flat telemetry baseline
            mid_y = spark_rect.bottom() - 4.0
            p.setPen(QPen(QColor(accent.red(), accent.green(), accent.blue(), 65 if is_standby else 40), 1.2))
            p.drawLine(QPointF(spark_rect.left(), mid_y), QPointF(spark_rect.right(), mid_y))

        p.end()


class BootstrapWorker(QThread):
    """Checks engine binaries, Bonjour/mDNS service, ffmpeg, USB Direct status, and network diagnostics."""

    log_line = Signal(str)
    ready = Signal(object, object, object)
    ffmpeg_ready = Signal(object)

    def run(self) -> None:
        from capture_manager import find_ffmpeg
        from engine_installer import (
            ensure_uxplay_engine,
            get_bonjour_service_status,
            get_usb_direct_status,
            install_bonjour_if_missing,
        )
        from network_doctor import collect_diagnostics

        exe = ensure_uxplay_engine(BASE_DIR, log_cb=self.log_line.emit)
        if self.isInterruptionRequested():
            return
        bonjour = get_bonjour_service_status()
        if bonjour != "Running":
            self.log_line.emit(f"[Bonjour] Service state: {bonjour}. Attempting setup/start...")
            install_bonjour_if_missing(log_cb=self.log_line.emit)
        if self.isInterruptionRequested():
            return
        usb_status = get_usb_direct_status()
        # Emit instant snapshot first (~60ms), then enrich with Windows profile category
        self.ready.emit(exe, collect_diagnostics(include_profile=False), usb_status)
        if self.isInterruptionRequested():
            return
        self.ffmpeg_ready.emit(find_ffmpeg())
        if self.isInterruptionRequested():
            return
        self.ready.emit(exe, collect_diagnostics(include_profile=True), usb_status)


class DiagnosticsWorker(QThread):
    """Collects network, mDNS, and USB Direct diagnostics off the UI thread."""

    finished_diag = Signal(object, object)

    def run(self) -> None:
        from engine_installer import get_usb_direct_status
        from network_doctor import collect_diagnostics

        self.finished_diag.emit(collect_diagnostics(), get_usb_direct_status())


class DoctorFixWorker(QThread):
    """Runs elevated firewall & Bonjour restart task off the UI thread."""

    completed = Signal(bool, str, object, object)

    def __init__(self, exe_path: Optional[Path], parent=None) -> None:
        super().__init__(parent)
        self.exe_path = exe_path

    def run(self) -> None:
        from engine_installer import get_usb_direct_status
        from network_doctor import collect_diagnostics, fix_firewall_and_restart_mdns

        ok, msg = fix_firewall_and_restart_mdns(self.exe_path)
        diag = collect_diagnostics()
        self.completed.emit(ok, msg, diag, get_usb_direct_status())


class FfmpegInstallWorker(QThread):
    """Auto-installs Gyan.FFmpeg via winget when user requests MP4 recording."""

    log_line = Signal(str)
    completed = Signal(object)

    def run(self) -> None:
        from capture_manager import ensure_ffmpeg

        exe = ensure_ffmpeg(log_cb=self.log_line.emit)
        self.completed.emit(exe)


class UsbSilentSnapshotWorker(QThread):
    """Captures a raw PNG directly from the plugged-in iPhone via pymobiledevice3 DVT over USB."""

    finished_snap = Signal(bool, str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._proc_holder: list[Any] = []

    def cancel_process(self) -> None:
        from uxplay_backend import terminate_process_tree

        for proc in list(self._proc_holder):
            terminate_process_tree(proc)

    def run(self) -> None:
        from capture_manager import capture_usb_silent_screenshot

        ok, info = capture_usb_silent_screenshot(
            CAPTURES_DIR,
            timeout_sec=15.0,
            proc_holder=self._proc_holder,
        )
        self.finished_snap.emit(ok, info)


class UsbDirectActionWorker(QThread):
    """Runs legacy libusb0 cleanup or iPhone Developer Mode / DDI preparation off the UI thread."""

    log_line = Signal(str)
    completed = Signal(bool, str)

    def __init__(self, action: str, parent=None) -> None:
        super().__init__(parent)
        self.action = action

    def run(self) -> None:
        if self.action == "clean_libusb0":
            from engine_installer import remove_leftover_libusb0_filter

            ok, msg = remove_leftover_libusb0_filter(BASE_DIR, log_cb=self.log_line.emit)
        else:
            from engine_installer import prepare_iphone_for_usb_direct

            ok, msg = prepare_iphone_for_usb_direct(log_cb=self.log_line.emit)
        self.completed.emit(ok, msg)


class UsbLinkPollWorker(QThread):
    """Polls fast network snapshot off the UI thread for live USB-C Personal Hotspot detection."""

    snapshot_ready = Signal(object)

    def run(self) -> None:
        from network_doctor import get_fast_network_snapshot

        self.snapshot_ready.emit(get_fast_network_snapshot())


class RecordStartWorker(QThread):
    """Probes FFmpeg/DirectShow/NVENC and starts AirPlay MP4 recording off the UI thread."""

    log_line = Signal(str)
    completed = Signal(object, bool, str)

    def __init__(
        self,
        recorder: Any,
        ffmpeg_exe: Path,
        target_pid: Optional[int],
        exclude_hwnd: int,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._recorder = recorder
        self._ffmpeg_exe = ffmpeg_exe
        self._target_pid = target_pid
        self._exclude_hwnd = exclude_hwnd

    def run(self) -> None:
        ok, info = self._recorder.start(
            self._ffmpeg_exe,
            self._target_pid,
            log_cb=self.log_line.emit,
            exclude_hwnd=self._exclude_hwnd,
        )
        self.completed.emit(self._recorder, ok, info)


class RecordStopWorker(QThread):
    """Finalizes MP4 recording off the UI thread."""

    completed = Signal(object, str)

    def __init__(self, recorder: Any, parent=None) -> None:
        super().__init__(parent)
        self._recorder = recorder

    def cancel_remux(self) -> None:
        cancel_fn = getattr(self._recorder, "cancel_remux", None)
        if callable(cancel_fn):
            cancel_fn()

    def run(self) -> None:
        out_path = self._recorder.stop()
        err = self._recorder.last_error if out_path is None else ""
        self.completed.emit(out_path, err)


class SaveReplayWorker(QThread):
    """Remuxes the rolling HEVC + AAC-ELD replay buffer to MP4 with zero video re-encoding."""

    finished_replay = Signal(bool, str)

    def __init__(
        self,
        ffmpeg_exe: Path,
        video_frames: list[tuple[float, bool, bytes]],
        audio_frames: list[tuple[float, bytes]],
        out_path: Path,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._ffmpeg_exe = ffmpeg_exe
        self._video_frames = video_frames
        self._audio_frames = audio_frames
        self._out_path = out_path
        self._proc_holder: list[Any] = []

    def cancel_remux(self) -> None:
        from uxplay_backend import terminate_process_tree

        for proc in list(self._proc_holder):
            terminate_process_tree(proc)

    def run(self) -> None:
        from stream_muxer import mux_replay_to_mp4

        ok, msg = mux_replay_to_mp4(
            self._ffmpeg_exe,
            self._video_frames,
            self._audio_frames,
            self._out_path,
            proc_holder=self._proc_holder,
        )
        self.finished_replay.emit(ok, str(self._out_path) if ok else msg)


class StreamScreenshotWorker(QThread):
    """Extracts the newest native-resolution PNG directly from the latest HEVC GOP."""

    finished_shot = Signal(bool, str)

    def __init__(
        self,
        ffmpeg_exe: Path,
        gop_frames: list[tuple[float, bool, bytes]],
        out_path: Path,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._ffmpeg_exe = ffmpeg_exe
        self._gop_frames = gop_frames
        self._out_path = out_path

    def run(self) -> None:
        from stream_muxer import extract_latest_frame_png

        ok, msg = extract_latest_frame_png(
            self._ffmpeg_exe,
            self._gop_frames,
            self._out_path,
        )
        self.finished_shot.emit(ok, str(self._out_path) if ok else msg)


class AirPlayReceiverWindow(QMainWindow):
    _mdns_status_sig = Signal(bool, str)
    _ble_status_sig = Signal(str)

    def __init__(
        self,
        release_mutex_cb: Optional[Callable[[], None]] = None,
        enable_ipc: bool = True,
    ) -> None:
        super().__init__()
        self.setWindowTitle("PC AirPlay Studio")
        self.setMinimumSize(720, 600)
        self.resize(900, 660)

        self._release_mutex_cb = release_mutex_cb
        self._enable_ipc = enable_ipc
        self._has_hanging_aux = False
        self._ipc_server: Optional[QLocalServer] = None
        self.tray: Optional[QSystemTrayIcon] = None
        self.tray_toggle_action: Optional[QAction] = None
        self._fs_watcher: Optional[QFileSystemWatcher] = None

        self._app_icon = _create_app_icon(BASE_DIR)
        self.setWindowIcon(self._app_icon)

        migrate_legacy_runtime_files()
        self._config = load_app_config(CONFIG_PATH)
        self._uxplay_exe: Optional[Path] = None
        self._ffmpeg_exe: Optional[Path] = None
        self._worker: Optional[QThread] = None
        self._active_transport: str = "auto"
        self._last_usb_link: Optional[UsbLinkInfo] = None
        self._last_net_snap: Any = None
        self._last_net_snap_t: float = 0.0
        self._usb_direct_status: dict[str, object] = {}
        self._engine_logged_once = False
        self._current_pid: Optional[int] = None
        self._server_state = "Offline"
        self._live_fps: Optional[float] = None
        self._recorder: Optional[RecordingSession] = None
        self._active_recorder: Any = None
        self._pending_ffmpeg_action: str = "record"
        self._mdns_booster: Optional[MdnsDiscoveryBooster] = None
        self._ble_beacon: Optional[BleDiscoveryBeacon] = None
        self._active_ip: str = ""
        self._active_ips: list[str] = []
        self._active_airplay_port: int = 0
        self._active_receiver_name: str = ""
        self._record_seconds = 0
        self._recording_ui_active = False
        self._ffmpeg_installing = False
        self._usb_action_busy = False
        self._shutting_down = False
        self._stopping_worker = False
        self._restart_after_stop = False
        self._worker_gen = 0
        self._finalized_worker_gen = -1
        self._discovery_gen = 0
        self._post_init_done = False
        self._last_seen_device: Optional[tuple[str, str]] = None
        self._last_cover_mtime: Optional[float] = None
        self._last_meta_mtime: Optional[float] = None
        self._fullscreen_mgr = WindowFullscreenManager()
        self._fg_hook: Optional[int] = None
        self._fg_hook_cb: Optional[Any] = None
        self._f11_hotkey_registered = False
        self._esc_hotkey_registered = False

        self._mdns_status_sig.connect(self._on_mdns_booster_status)
        self._ble_status_sig.connect(self._on_ble_beacon_status)

        self._bootstrap_worker: Optional[BootstrapWorker] = None
        self._diag_worker: Optional[DiagnosticsWorker] = None
        self._doctor_worker: Optional[DoctorFixWorker] = None
        self._ffmpeg_worker: Optional[FfmpegInstallWorker] = None
        self._usb_action_worker: Optional[UsbDirectActionWorker] = None
        self._usb_snap_worker: Optional[UsbSilentSnapshotWorker] = None
        self._usb_link_poll_worker: Optional[UsbLinkPollWorker] = None
        self._record_start_worker: Optional[RecordStartWorker] = None
        self._record_stop_worker: Optional[RecordStopWorker] = None
        self._replay_worker: Optional[SaveReplayWorker] = None
        self._stream_shot_worker: Optional[StreamScreenshotWorker] = None

        self._record_timer = QTimer(self)
        self._record_timer.setInterval(1000)
        self._record_timer.timeout.connect(self._tick_record_timer)

        self._now_playing_timer = QTimer(self)
        self._now_playing_timer.setInterval(1000)
        self._now_playing_timer.timeout.connect(self._refresh_now_playing)

        self._usb_poll_timer = QTimer(self)
        self._usb_poll_timer.setInterval(2500)
        self._usb_poll_timer.timeout.connect(self._poll_apple_usb_pill)

        self._pending_log_lines: list[str] = []
        self._log_flush_timer = QTimer(self)
        self._log_flush_timer.setSingleShot(True)
        self._log_flush_timer.setInterval(50)
        self._log_flush_timer.timeout.connect(self._flush_pending_logs)

        self._build_ui()
        self._register_shortcuts()
        self._load_ui_from_config(defer_polling=True)
        self.setStyleSheet(STYLESHEET)

        # Defer tray, FS watcher, IPC, USB polling, and engine/network bootstrap until after first paint
        QTimer.singleShot(0, self._post_show_init)

    def _post_show_init(self) -> None:
        if self._shutting_down or self._post_init_done:
            return
        self._post_init_done = True
        _enable_dark_titlebar(int(self.winId()))
        self._build_tray()
        if self._worker and self._worker.isRunning() and self.tray_toggle_action is not None:
            self.tray_toggle_action.setText("Stop Receiver")

        CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
        self._fs_watcher = QFileSystemWatcher(self)
        self._fs_watcher.addPath(str(CAPTURES_DIR))
        if COVER_ART_PATH.exists():
            self._fs_watcher.addPath(str(COVER_ART_PATH))
        if METADATA_PATH.exists():
            self._fs_watcher.addPath(str(METADATA_PATH))
        self._fs_watcher.directoryChanged.connect(self._on_captures_fs_changed)
        self._fs_watcher.fileChanged.connect(self._on_captures_fs_changed)

        if self._enable_ipc:
            self._start_ipc_server()
            self._install_foreground_hook()

        transport = str(self.transport_combo.currentData() or "auto")
        if transport in ("usb_direct", "auto", "usb") and not self._usb_poll_timer.isActive():
            self._usb_poll_timer.start()
        if transport == "usb_direct":
            self._update_usb_pill(self._last_usb_link)

        self._run_bootstrap()

    def _ensure_recorder(self) -> RecordingSession:
        if self._recorder is None:
            from capture_manager import RecordingSession

            self._recorder = RecordingSession(CAPTURES_DIR)
        return self._recorder

    def _active_usb_direct_worker(self) -> Any:
        if (
            self._active_transport == "usb_direct"
            and self._worker is not None
            and self._worker.isRunning()
            and hasattr(self._worker, "snapshot_replay")
        ):
            return self._worker
        return None

    def _is_recording(self) -> bool:
        return bool(self._active_recorder is not None and self._active_recorder.is_recording)

    def _update_replay_btn_state(self) -> None:
        if not hasattr(self, "replay_btn"):
            return
        usb_worker = self._active_usb_direct_worker()
        busy = self._ffmpeg_installing or bool(
            self._replay_worker and self._replay_worker.isRunning()
        )
        can_replay = bool(
            usb_worker is not None
            and (self._server_state == "Connected" or usb_worker.has_buffered_video())
            and not busy
        )
        self.replay_btn.setEnabled(can_replay)

    def _ensure_mdns_booster(self) -> MdnsDiscoveryBooster:
        if self._mdns_booster is None:
            from discovery_helper import MdnsDiscoveryBooster

            self._mdns_booster = MdnsDiscoveryBooster()
        return self._mdns_booster

    def _ensure_ble_beacon(self) -> BleDiscoveryBeacon:
        if self._ble_beacon is None:
            from discovery_helper import BleDiscoveryBeacon

            self._ble_beacon = BleDiscoveryBeacon()
        return self._ble_beacon

    def _attach_worker_cleanup(self, attr_name: str, worker: QThread) -> None:
        def _on_finished() -> None:
            if getattr(self, attr_name, None) is worker:
                setattr(self, attr_name, None)

        worker.finished.connect(_on_finished)
        worker.finished.connect(worker.deleteLater)

    def _emit_mdns_status(self, ok: bool, text: str) -> None:
        if self._shutting_down:
            return
        try:
            self._mdns_status_sig.emit(ok, text)
        except RuntimeError:
            pass

    def _emit_ble_status(self, text: str) -> None:
        if self._shutting_down:
            return
        try:
            self._ble_status_sig.emit(text)
        except RuntimeError:
            pass

    # ── UI Construction ───────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("CentralRoot")
        self.setCentralWidget(root)

        outer_wrap = QHBoxLayout(root)
        outer_wrap.setContentsMargins(20, 16, 20, 16)
        outer_wrap.setSpacing(0)
        outer_wrap.addStretch(0)

        deck = QWidget()
        deck.setObjectName("DeckContainer")
        deck.setMaximumWidth(960)
        deck.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        outer_wrap.addWidget(deck, 1)
        outer_wrap.addStretch(0)

        outer = QVBoxLayout(deck)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)

        # Always-Visible Hero Control Bar
        hero_card = QFrame()
        hero_card.setObjectName("HeroCard")
        hero_layout = QVBoxLayout(hero_card)
        hero_layout.setContentsMargins(20, 14, 20, 14)
        hero_layout.setSpacing(12)

        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title_lbl = QLabel("PC AirPlay Studio")
        title_lbl.setObjectName("Wordmark")
        self.subtitle_lbl = QLabel("iPhone optical mirror & lossless ALAC deck")
        self.subtitle_lbl.setProperty("class", "Muted")
        title_col.addWidget(title_lbl)
        title_col.addWidget(self.subtitle_lbl)
        top_row.addLayout(title_col, 1)

        self.status_pill = StatusTally("Offline", dot_color="#5B6577", mono=True)
        self._apply_status_pill("Offline")
        top_row.addWidget(self.status_pill)

        self.usb_pill = StatusTally("USB-C checking", dot_color="#5B6577", mono=True)
        self.usb_pill.setToolTip(
            "Plug your iPhone in via USB-C and turn on Settings -> Personal Hotspot (USB Only) for wired streaming"
        )
        self._style_usb_pill(False, "USB-C checking")
        top_row.addWidget(self.usb_pill)

        self.tray_btn = QPushButton("Hide")
        self.tray_btn.setProperty("class", "QuietBtn")
        self.tray_btn.setToolTip("Minimize to system tray while receiver stays active")
        self.tray_btn.clicked.connect(self.hide)
        top_row.addWidget(self.tray_btn)

        self.quit_btn = QPushButton("Quit")
        self.quit_btn.setObjectName("QuitBtn")
        self.quit_btn.setToolTip("Stop receiver and exit PC AirPlay Studio")
        self.quit_btn.clicked.connect(self._quit_app)
        top_row.addWidget(self.quit_btn)
        hero_layout.addLayout(top_row)

        action_row = QHBoxLayout()
        action_row.setSpacing(10)
        short_transport_labels = {
            "usb_direct": "USB Direct",
            "auto": "Auto",
            "usb": "USB-C",
            "wifi": "Wi-Fi",
        }
        self.transport_combo = SegmentedRail()
        for key, label in TRANSPORT_MODES.items():
            self.transport_combo.addItem(short_transport_labels.get(key, label), key, tooltip=label)
        self.transport_combo.currentIndexChanged.connect(self._on_transport_changed)

        self.toggle_btn = QPushButton("Start Receiver")
        self.toggle_btn.setObjectName("PrimaryStart")
        self.toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle_btn.setMinimumWidth(156)
        self.toggle_btn.setToolTip("Start or stop the receiver (Ctrl+Enter)")
        self.toggle_btn.clicked.connect(self._toggle_server)

        action_row.addWidget(self.transport_combo, 1)
        action_row.addWidget(self.toggle_btn)
        hero_layout.addLayout(action_row)

        outer.addWidget(hero_card)

        # Clean 3-Tab Workspace (&& escapes Qt mnemonic underline)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_home_tab(), "Home")
        self.tabs.addTab(self._build_settings_tab(), "Video && Access")
        self.tabs.addTab(self._build_diagnostics_tab(), "Diagnostics")
        outer.addWidget(self.tabs, 1)

    def _build_home_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 10, 0, 0)
        layout.setSpacing(12)

        # Centerpiece: Live Optical Signal Telemetry Deck
        self.signal_deck = SignalDeckWidget()
        layout.addWidget(self.signal_deck)

        # Two-Column Command Deck (Left: Receiver & Mode | Right: Capture Deck)
        split_row = QHBoxLayout()
        split_row.setSpacing(12)

        # Left Card: Receiver & Quick Mode
        setup_card = QFrame()
        setup_card.setProperty("class", "Card")
        setup_layout = QVBoxLayout(setup_card)
        setup_layout.setContentsMargins(18, 16, 18, 16)
        setup_layout.setSpacing(12)

        name_hdr = QHBoxLayout()
        name_lbl = QLabel("Receiver")
        name_lbl.setProperty("class", "SectionTitle")
        self.decoder_badge = QLabel("NVDEC 0-Delay · 4K HEVC")
        self.decoder_badge.setStyleSheet(
            "background-color: #0D1117; color: #94A3B8; border: 1px solid #1E2633; "
            'border-radius: 6px; padding: 3px 8px; font-family: "Cascadia Mono", "Consolas", monospace; '
            "font-size: 11px; font-weight: 500;"
        )
        name_hdr.addWidget(name_lbl)
        name_hdr.addStretch()
        name_hdr.addWidget(self.decoder_badge)
        setup_layout.addLayout(name_hdr)

        self.name_input = QLineEdit("PC AirPlay Studio")
        self.name_input.setPlaceholderText("AirPlay receiver name")
        self.name_input.editingFinished.connect(self._persist_ui_settings)
        setup_layout.addWidget(self.name_input)

        mode_lbl = QLabel("Profile")
        mode_lbl.setProperty("class", "Muted")
        setup_layout.addWidget(mode_lbl)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(8)

        self.mode_ultra_btn = QPushButton("Low Latency\nGaming / live")
        self.mode_ultra_btn.setProperty("class", "ModeBtn")
        self.mode_ultra_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mode_ultra_btn.clicked.connect(lambda: self._select_quick_mode("ultra"))

        self.mode_balanced_btn = QPushButton("Balanced\nSmooth 60 FPS")
        self.mode_balanced_btn.setProperty("class", "ModeBtn")
        self.mode_balanced_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mode_balanced_btn.clicked.connect(lambda: self._select_quick_mode("balanced"))

        self.mode_music_btn = QPushButton("Audio Only\nLossless ALAC")
        self.mode_music_btn.setProperty("class", "ModeBtn")
        self.mode_music_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mode_music_btn.clicked.connect(lambda: self._select_quick_mode("music"))

        mode_row.addWidget(self.mode_ultra_btn, 1)
        mode_row.addWidget(self.mode_balanced_btn, 1)
        mode_row.addWidget(self.mode_music_btn, 1)
        setup_layout.addLayout(mode_row)

        # Subtle Silent USB Direct banner (shown when Silent USB Direct mode is selected)
        self.usb_direct_note = QLabel(
            "Silent USB Direct — native iOS 27+ USB HEVC with no AirPlay or Bonjour. Unlock and plug in"
        )
        self.usb_direct_note.setVisible(False)
        self.usb_direct_note.setWordWrap(True)
        self.usb_direct_note.setStyleSheet(
            "background-color: #0D1418; color: #94A3B8; border: 1px solid rgba(52, 211, 153, 80); "
            "border-radius: 8px; padding: 8px 12px; font-size: 12px; font-weight: 400;"
        )
        setup_layout.addWidget(self.usb_direct_note)

        # Prominent Pairing PIN Banner (visible only when iPhone requests PIN)
        self.pin_badge = QLabel("")
        self.pin_badge.setVisible(False)
        self.pin_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pin_badge.setStyleSheet(
            "background-color: #16120B; color: #F59E0B; border: 1px solid rgba(245, 158, 11, 105); "
            'border-radius: 8px; padding: 8px 16px; font-family: "Cascadia Mono", "Consolas", monospace; '
            "font-weight: 600; font-size: 14px;"
        )
        setup_layout.addWidget(self.pin_badge)
        setup_layout.addStretch()

        # Right Card: Capture & Display Deck
        capture_card = QFrame()
        capture_card.setProperty("class", "Card")
        cap_layout = QVBoxLayout(capture_card)
        cap_layout.setContentsMargins(18, 16, 18, 16)
        cap_layout.setSpacing(12)

        cap_hdr = QHBoxLayout()
        cap_title = QLabel("Capture & Display")
        cap_title.setProperty("class", "SectionTitle")
        self.capture_hint_lbl = QLabel("F11 · Ctrl+S · Ctrl+R")
        self.capture_hint_lbl.setStyleSheet(
            'font-family: "Cascadia Mono", "Consolas", monospace; font-size: 11px; color: #64748B;'
        )
        self.record_timer_lbl = StatusTally("REC 00:00", dot_color="#F43F5E", mono=True)
        self.record_timer_lbl.set_state(
            "#F43F5E",
            "REC 00:00",
            text_color="#FDA4AF",
            border_color="rgba(244, 63, 94, 110)",
        )
        self.record_timer_lbl.setVisible(False)
        cap_hdr.addWidget(cap_title)
        cap_hdr.addStretch()
        cap_hdr.addWidget(self.capture_hint_lbl)
        cap_hdr.addWidget(self.record_timer_lbl)
        cap_layout.addLayout(cap_hdr)

        cap_grid = QGridLayout()
        cap_grid.setHorizontalSpacing(8)
        cap_grid.setVerticalSpacing(8)

        self.screenshot_btn = QPushButton(" Screenshot")
        self.screenshot_btn.setProperty("class", "DeckBtn")
        self.screenshot_btn.setIcon(_make_vector_icon("camera", "#CBD5E1"))
        self.screenshot_btn.setIconSize(QSize(15, 15))
        self.screenshot_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.screenshot_btn.setToolTip(
            "Grab an occlusion-free native stream frame (Silent USB Direct) or window PNG (AirPlay) (Ctrl+S)"
        )
        self.screenshot_btn.clicked.connect(self._take_screenshot)

        self.record_btn = QPushButton(" Record MP4")
        self.record_btn.setProperty("class", "DeckBtn")
        self.record_btn.setIcon(_make_vector_icon("record", "#F43F5E"))
        self.record_btn.setIconSize(QSize(15, 15))
        self.record_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.record_btn.setToolTip(
            "Start or stop MP4 recording — zero-CPU direct HEVC copy in Silent USB Direct, GPU NVENC in AirPlay (Ctrl+R)"
        )
        self.record_btn.clicked.connect(self._toggle_recording)

        self.replay_btn = QPushButton(" Save Replay (20s)")
        self.replay_btn.setProperty("class", "DeckBtn")
        self.replay_btn.setIcon(_make_vector_icon("replay", "#38BDF8"))
        self.replay_btn.setIconSize(QSize(15, 15))
        self.replay_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.replay_btn.setToolTip(
            "Save the last 20 seconds of Silent USB Direct video + audio instantaneously with zero re-encoding (Ctrl+Shift+R)"
        )
        self.replay_btn.setEnabled(False)
        self.replay_btn.clicked.connect(self._save_instant_replay)

        self.fullscreen_btn = QPushButton(" Fullscreen (F11)")
        self.fullscreen_btn.setProperty("class", "DeckBtn")
        self.fullscreen_btn.setIcon(_make_vector_icon("fullscreen", "#CBD5E1"))
        self.fullscreen_btn.setIconSize(QSize(15, 15))
        self.fullscreen_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.fullscreen_btn.setToolTip(
            "Toggle borderless fullscreen on the mirrored iPhone window (F11, Esc to exit)"
        )
        self.fullscreen_btn.clicked.connect(self._toggle_mirror_fullscreen)

        self.usb_snap_btn = QPushButton(" USB Snapshot")
        self.usb_snap_btn.setProperty("class", "DeckBtn")
        self.usb_snap_btn.setIcon(_make_vector_icon("usb", "#94A3B8"))
        self.usb_snap_btn.setIconSize(QSize(15, 15))
        self.usb_snap_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.usb_snap_btn.setToolTip(
            "Grab a raw PNG directly from your plugged-in iPhone over USB without starting screen mirroring (Ctrl+Shift+S)"
        )
        self.usb_snap_btn.clicked.connect(self._take_usb_silent_snapshot)

        self.open_captures_btn = QPushButton(" Open Captures")
        self.open_captures_btn.setProperty("class", "DeckBtn")
        self.open_captures_btn.setIcon(_make_vector_icon("folder", "#94A3B8"))
        self.open_captures_btn.setIconSize(QSize(15, 15))
        self.open_captures_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_captures_btn.setToolTip("Open the captures folder (Ctrl+O)")
        self.open_captures_btn.clicked.connect(self._open_captures_folder)

        cap_grid.addWidget(self.screenshot_btn, 0, 0)
        cap_grid.addWidget(self.record_btn, 0, 1)
        cap_grid.addWidget(self.replay_btn, 1, 0)
        cap_grid.addWidget(self.fullscreen_btn, 1, 1)
        cap_grid.addWidget(self.usb_snap_btn, 2, 0)
        cap_grid.addWidget(self.open_captures_btn, 2, 1)
        cap_grid.setColumnStretch(0, 1)
        cap_grid.setColumnStretch(1, 1)
        cap_layout.addLayout(cap_grid)
        cap_layout.addStretch()

        split_row.addWidget(setup_card, 11)
        split_row.addWidget(capture_card, 10)
        layout.addLayout(split_row)

        # Now Playing Card (shown when Apple Music Audio-Only mode is active)
        self.now_playing_card = QFrame()
        self.now_playing_card.setProperty("class", "Card")
        self.now_playing_card.setVisible(False)
        np_layout = QHBoxLayout(self.now_playing_card)
        np_layout.setContentsMargins(18, 14, 18, 14)
        np_layout.setSpacing(16)

        self.cover_art_lbl = QLabel("ALAC")
        self.cover_art_lbl.setFixedSize(80, 80)
        self.cover_art_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cover_art_lbl.setStyleSheet(
            "background-color: #0D1117; border: 1px solid #1E2633; border-radius: 8px; "
            'color: #7C889B; font-family: "Cascadia Mono", "Consolas", monospace; font-weight: 500; font-size: 12px;'
        )
        np_layout.addWidget(self.cover_art_lbl)

        np_meta = QVBoxLayout()
        np_meta.setSpacing(4)
        np_hdr = QLabel("Lossless ALAC")
        np_hdr.setStyleSheet("color: #34D399; font-size: 12px; font-weight: 600;")
        self.track_title_lbl = QLabel("No track playing")
        self.track_title_lbl.setStyleSheet("color: #F8FAFC; font-size: 14px; font-weight: 600;")
        self.track_artist_lbl = QLabel("—")
        self.track_artist_lbl.setStyleSheet("color: #94A3B8; font-size: 13px;")
        self.track_album_lbl = QLabel("—")
        self.track_album_lbl.setProperty("class", "Muted")

        np_meta.addWidget(np_hdr)
        np_meta.addWidget(self.track_title_lbl)
        np_meta.addWidget(self.track_artist_lbl)
        np_meta.addWidget(self.track_album_lbl)
        np_meta.addStretch()
        np_layout.addLayout(np_meta, 1)
        layout.addWidget(self.now_playing_card)

        # Quick Connection Health Strip
        health_card = QFrame()
        health_card.setProperty("class", "Card")
        health_layout = QHBoxLayout(health_card)
        health_layout.setContentsMargins(18, 10, 18, 10)
        health_layout.setSpacing(8)

        self.home_health_lbl = QLabel("Checking network and Bonjour")
        self.home_health_lbl.setProperty("class", "Muted")
        self.home_health_lbl.setWordWrap(True)

        self.home_boost_btn = QPushButton(" Boost Discovery")
        self.home_boost_btn.setIcon(_make_vector_icon("bolt", "#38BDF8", size=14))
        self.home_boost_btn.setIconSize(QSize(14, 14))
        self.home_boost_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.home_boost_btn.setToolTip("Broadcast fresh mDNS announcements on active links (Ctrl+B)")
        self.home_boost_btn.setEnabled(False)
        self.home_boost_btn.clicked.connect(self._boost_discovery)

        self.home_refresh_btn = QPushButton("Refresh")
        self.home_refresh_btn.setProperty("class", "QuietBtn")
        self.home_refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.home_refresh_btn.clicked.connect(self._refresh_diagnostics)

        health_layout.addWidget(self.home_health_lbl, 1)
        health_layout.addWidget(self.home_boost_btn)
        health_layout.addWidget(self.home_refresh_btn)
        layout.addWidget(health_card)

        layout.addStretch()
        return page

    def _build_settings_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 12, 0, 0)
        layout.setSpacing(12)

        # Video & Audio Quality Card
        quality_card = QFrame()
        quality_card.setProperty("class", "Card")
        q_layout = QVBoxLayout(quality_card)
        q_layout.setContentsMargins(20, 16, 20, 16)
        q_layout.setSpacing(12)

        q_hdr = QHBoxLayout()
        q_title = QLabel("Video & Audio Quality")
        q_title.setProperty("class", "SectionTitle")
        self.moonlight_btn = QPushButton("Reset defaults")
        self.moonlight_btn.setProperty("class", "QuietBtn")
        self.moonlight_btn.clicked.connect(self._apply_moonlight_preset)
        q_hdr.addWidget(q_title)
        q_hdr.addStretch()
        q_hdr.addWidget(self.moonlight_btn)
        q_layout.addLayout(q_hdr)

        form = QGridLayout()
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(12)

        lbl_res = QLabel("Sharpness")
        lbl_res.setProperty("class", "Muted")
        lbl_res.setFixedWidth(112)
        self.resolution_combo = QComboBox()
        for key, (label, _res, _req) in RESOLUTION_PROFILES.items():
            self.resolution_combo.addItem(label, key)
        self.resolution_combo.currentIndexChanged.connect(self._on_resolution_changed)

        lbl_dec = QLabel("GPU Decoder")
        lbl_dec.setProperty("class", "Muted")
        lbl_dec.setFixedWidth(112)
        self.decoder_combo = QComboBox()
        for key, (label, _elem) in DECODER_MODES.items():
            self.decoder_combo.addItem(label, key)
        self.decoder_combo.currentIndexChanged.connect(self._on_decoder_changed)

        lbl_sync = QLabel("Latency Preset")
        lbl_sync.setProperty("class", "Muted")
        lbl_sync.setFixedWidth(112)
        self.preset_combo = QComboBox()
        for key, (label, _args) in PERFORMANCE_PRESETS.items():
            self.preset_combo.addItem(label, key)
        self.preset_combo.currentIndexChanged.connect(self._on_preset_combo_changed)

        form.addWidget(lbl_res, 0, 0)
        form.addWidget(self.resolution_combo, 0, 1)
        form.addWidget(lbl_dec, 1, 0)
        form.addWidget(self.decoder_combo, 1, 1)
        form.addWidget(lbl_sync, 2, 0)
        form.addWidget(self.preset_combo, 2, 1)
        form.setColumnStretch(1, 1)
        q_layout.addLayout(form)

        toggles = QGridLayout()
        toggles.setHorizontalSpacing(20)
        toggles.setVerticalSpacing(12)

        self.h265_checkbox = ToggleSwitch("High-Efficiency Video (HEVC / H.265)")
        self.h265_checkbox.toggled.connect(self._on_codec_toggled)

        self.ll_audio_checkbox = ToggleSwitch("Ultra-Low-Latency Audio (WASAPI)")
        self.ll_audio_checkbox.toggled.connect(self._persist_ui_settings)

        self.ble_checkbox = ToggleSwitch("Bluetooth Instant Discovery (BLE)")
        self.ble_checkbox.toggled.connect(self._persist_ui_settings)

        self.audio_only_checkbox = ToggleSwitch("Apple Music Audio-Only Mode (ALAC)")
        self.audio_only_checkbox.toggled.connect(self._on_audio_only_toggled)

        self.srgb_checkbox = ToggleSwitch("Legacy Color Fix (if blacks look washed out)")
        self.srgb_checkbox.toggled.connect(self._persist_ui_settings)

        toggles.addWidget(self.h265_checkbox, 0, 0)
        toggles.addWidget(self.ll_audio_checkbox, 0, 1)
        toggles.addWidget(self.ble_checkbox, 1, 0)
        toggles.addWidget(self.audio_only_checkbox, 1, 1)
        toggles.addWidget(self.srgb_checkbox, 2, 0, 1, 2)
        q_layout.addLayout(toggles)

        layout.addWidget(quality_card)

        # Access & Trusted Devices Card
        sec_card = QFrame()
        sec_card.setProperty("class", "Card")
        sec_layout = QVBoxLayout(sec_card)
        sec_layout.setContentsMargins(20, 16, 20, 16)
        sec_layout.setSpacing(12)

        sec_title = QLabel("Access & Trusted iPhones")
        sec_title.setProperty("class", "SectionTitle")
        sec_layout.addWidget(sec_title)

        sec_toggles = QHBoxLayout()
        sec_toggles.setSpacing(20)
        self.pin_checkbox = ToggleSwitch("Require 4-Digit Pairing PIN")
        self.pin_checkbox.toggled.connect(self._persist_ui_settings)
        self.restrict_checkbox = ToggleSwitch("Only Allow Trusted iPhones")
        self.restrict_checkbox.toggled.connect(self._on_restrict_toggled)
        sec_toggles.addWidget(self.pin_checkbox)
        sec_toggles.addWidget(self.restrict_checkbox)
        sec_toggles.addStretch()
        sec_layout.addLayout(sec_toggles)

        dev_row = QHBoxLayout()
        dev_row.setSpacing(8)
        self.last_device_lbl = QLabel("Last device: None")
        self.last_device_lbl.setProperty("class", "Muted")
        self.trust_btn = QPushButton("Trust Current iPhone")
        self.trust_btn.setEnabled(False)
        self.trust_btn.clicked.connect(self._trust_current_device)
        dev_row.addWidget(self.last_device_lbl, 1)
        dev_row.addWidget(self.trust_btn)
        sec_layout.addLayout(dev_row)

        saved_row = QHBoxLayout()
        saved_row.setSpacing(12)
        saved_lbl = QLabel("Trusted List")
        saved_lbl.setProperty("class", "Muted")
        saved_lbl.setFixedWidth(112)
        self.trusted_combo = QComboBox()
        self.remove_trust_btn = QPushButton("Remove")
        self.remove_trust_btn.setProperty("class", "QuietBtn")
        self.remove_trust_btn.clicked.connect(self._remove_selected_trusted_device)
        saved_row.addWidget(saved_lbl)
        saved_row.addWidget(self.trusted_combo, 1)
        saved_row.addWidget(self.remove_trust_btn)
        sec_layout.addLayout(saved_row)

        layout.addWidget(sec_card)
        layout.addStretch()
        return page

    def _build_diagnostics_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 12, 0, 0)
        layout.setSpacing(12)

        # Network & Diagnostics Card
        doctor_card = QFrame()
        doctor_card.setProperty("class", "Card")
        doc_layout = QVBoxLayout(doctor_card)
        doc_layout.setContentsMargins(20, 16, 20, 16)
        doc_layout.setSpacing(12)

        doc_hdr = QHBoxLayout()
        doc_hdr.setSpacing(8)
        doc_title = QLabel("Network & Diagnostics")
        doc_title.setProperty("class", "SectionTitle")
        self.boost_discovery_btn = QPushButton("Boost")
        self.boost_discovery_btn.setEnabled(False)
        self.boost_discovery_btn.clicked.connect(self._boost_discovery)
        self.refresh_diag_btn = QPushButton("Refresh")
        self.refresh_diag_btn.setProperty("class", "QuietBtn")
        self.refresh_diag_btn.clicked.connect(self._refresh_diagnostics)
        self.fix_doctor_btn = QPushButton("Fix Firewall && mDNS")
        self.fix_doctor_btn.clicked.connect(self._run_doctor_fix)

        doc_hdr.addWidget(doc_title)
        doc_hdr.addStretch()
        doc_hdr.addWidget(self.boost_discovery_btn)
        doc_hdr.addWidget(self.refresh_diag_btn)
        doc_hdr.addWidget(self.fix_doctor_btn)
        doc_layout.addLayout(doc_hdr)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)

        def _tile(title_text: str, default_val: str) -> tuple[QFrame, QLabel]:
            card = QFrame()
            card.setProperty("class", "SubCard")
            box = QVBoxLayout(card)
            box.setContentsMargins(12, 8, 12, 8)
            box.setSpacing(4)
            k = QLabel(title_text)
            k.setProperty("class", "Muted")
            v = QLabel(default_val)
            v.setProperty("class", "MonoValue")
            v.setWordWrap(True)
            box.addWidget(k)
            box.addWidget(v)
            return card, v

        tile_ip, self.diag_ip_val = _tile("Active IPv4", "Checking")
        tile_prof, self.diag_profile_val = _tile("Network Profile", "Checking")
        tile_bonj, self.diag_bonjour_val = _tile("Bonjour", "Checking")
        tile_port, self.diag_port_val = _tile("UDP 5353", "Checking")
        tile_mdns, self.diag_mdns_live_val = _tile("mDNS Discovery", "Idle")
        tile_ble, self.diag_ble_val = _tile("BLE Beacon", "Off")
        tile_usbflt, self.diag_usb_engine_val = _tile("USB Direct", "Checking")
        tile_libusb, self.diag_usb_mode_val = _tile("iPhone USB", "Checking")

        grid.addWidget(tile_ip, 0, 0)
        grid.addWidget(tile_prof, 0, 1)
        grid.addWidget(tile_bonj, 0, 2)
        grid.addWidget(tile_port, 0, 3)
        grid.addWidget(tile_mdns, 1, 0)
        grid.addWidget(tile_ble, 1, 1)
        grid.addWidget(tile_usbflt, 1, 2)
        grid.addWidget(tile_libusb, 1, 3)
        for col in range(4):
            grid.setColumnStretch(col, 1)
        doc_layout.addLayout(grid)

        usb_row = QHBoxLayout()
        usb_row.setSpacing(8)
        usb_hint = QLabel("iPhone USB Direct maintenance")
        usb_hint.setProperty("class", "Muted")
        self.usb_direct_action_btn = QPushButton("Prepare iPhone (Dev Mode / DDI)")
        self.usb_direct_action_btn.setToolTip(
            "Verify iPhone Developer Mode, mount Apple Developer Disk Image, or clean legacy libusb0 filter"
        )
        self.usb_direct_action_btn.clicked.connect(self._run_usb_direct_action)
        usb_row.addWidget(usb_hint)
        usb_row.addStretch()
        usb_row.addWidget(self.usb_direct_action_btn)
        doc_layout.addLayout(usb_row)

        layout.addWidget(doctor_card)

        # Live Engine Log Card
        log_card = QFrame()
        log_card.setProperty("class", "Card")
        log_layout = QVBoxLayout(log_card)
        log_layout.setContentsMargins(20, 16, 20, 16)
        log_layout.setSpacing(12)

        log_hdr = QHBoxLayout()
        log_hdr.setSpacing(8)
        log_title = QLabel("Engine Log")
        log_title.setProperty("class", "SectionTitle")
        self.copy_log_btn = QPushButton("Copy")
        self.copy_log_btn.setProperty("class", "QuietBtn")
        self.copy_log_btn.setToolTip("Copy the full engine log to clipboard")
        self.copy_log_btn.clicked.connect(self._copy_log_to_clipboard)
        clear_log_btn = QPushButton("Clear")
        clear_log_btn.setProperty("class", "QuietBtn")
        clear_log_btn.clicked.connect(lambda: self.log_view.clear())
        log_hdr.addWidget(log_title)
        log_hdr.addStretch()
        log_hdr.addWidget(self.copy_log_btn)
        log_hdr.addWidget(clear_log_btn)
        log_layout.addLayout(log_hdr)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(600)
        self.log_view.setMinimumHeight(180)
        log_layout.addWidget(self.log_view)
        layout.addWidget(log_card, 1)

        return page

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self._app_icon, self)
        self.tray.setToolTip("PC AirPlay Studio")

        menu = QMenu(self)
        show_action = QAction("Show / Hide Window", self)
        show_action.triggered.connect(self._toggle_window_visibility)

        self.tray_toggle_action = QAction("Start Receiver", self)
        self.tray_toggle_action.triggered.connect(self._toggle_server)

        quit_action = QAction("Quit PC AirPlay Studio", self)
        quit_action.triggered.connect(self._quit_app)

        menu.addAction(show_action)
        menu.addAction(self.tray_toggle_action)
        menu.addSeparator()
        menu.addAction(quit_action)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _register_shortcuts(self) -> None:
        shortcuts = [
            ("Ctrl+Return", self._toggle_server),
            ("Ctrl+Enter", self._toggle_server),
            ("F11", self._toggle_mirror_fullscreen),
            ("Ctrl+S", self._take_screenshot),
            ("Ctrl+Shift+S", self._take_usb_silent_snapshot),
            ("Ctrl+R", self._toggle_recording),
            ("Ctrl+Shift+R", self._save_instant_replay),
            ("Ctrl+O", self._open_captures_folder),
            ("Ctrl+B", self._boost_discovery),
        ]
        for seq, handler in shortcuts:
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(handler)

    def _copy_log_to_clipboard(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self.log_view.toPlainText())
            self.copy_log_btn.setText("Copied")
            QTimer.singleShot(
                1500,
                lambda: self.copy_log_btn.setText("Copy") if not self._shutting_down else None,
            )

    # ── Settings & Quick Modes ────────────────────────────────────────────────

    def _load_ui_from_config(self, defer_polling: bool = False) -> None:
        widgets_blocked = [
            self.name_input,
            self.transport_combo,
            self.resolution_combo,
            self.decoder_combo,
            self.preset_combo,
            self.h265_checkbox,
            self.srgb_checkbox,
            self.audio_only_checkbox,
            self.pin_checkbox,
            self.ble_checkbox,
            self.ll_audio_checkbox,
            self.restrict_checkbox,
        ]
        for w in widgets_blocked:
            w.blockSignals(True)

        self.name_input.setText(str(self._config.get("receiver_name", "PC AirPlay Studio")))

        for combo, cfg_key, default_val in (
            (self.transport_combo, "transport_mode", "auto"),
            (self.resolution_combo, "resolution_key", "4k_supersampled"),
            (self.decoder_combo, "decoder_key", "nvdec"),
            (self.preset_combo, "preset_key", "moonlight"),
        ):
            idx = combo.findData(str(self._config.get(cfg_key, default_val)))
            if idx >= 0:
                combo.setCurrentIndex(idx)

        self.pin_checkbox.setChecked(bool(self._config.get("require_pin", False)))
        self.h265_checkbox.setChecked(bool(self._config.get("h265", True)))
        self.srgb_checkbox.setChecked(bool(self._config.get("srgb", False)))
        self.audio_only_checkbox.setChecked(bool(self._config.get("audio_only", False)))
        self.ble_checkbox.setChecked(bool(self._config.get("ble_beacon", True)))
        self.ll_audio_checkbox.setChecked(bool(self._config.get("low_latency_audio", True)))
        self.restrict_checkbox.setChecked(bool(self._config.get("restrict_devices", False)))

        for w in widgets_blocked:
            w.blockSignals(False)

        self._refresh_trusted_combo()
        self._sync_audio_only_ui()
        self._refresh_quick_mode_buttons()
        self._sync_transport_ui(defer_polling=defer_polling)
        self._refresh_usb_direct_ui()

    def _on_transport_changed(self, _idx: int) -> None:
        self._persist_ui_settings()
        self._sync_transport_ui()

    def _sync_transport_ui(self, defer_polling: bool = False) -> None:
        transport = str(self.transport_combo.currentData() or "auto")
        is_direct = transport == "usb_direct"
        running = bool(self._worker and self._worker.isRunning())
        self.usb_direct_note.setVisible(is_direct)
        if is_direct:
            self.usb_direct_note.setText(
                "Silent USB Direct — native iOS 27+ USB HEVC with no AirPlay or Bonjour. Unlock and plug in"
            )
            self.usb_pill.setToolTip(
                "Silent USB Direct detects any plugged-in Apple USB iPhone/iPad (VID 0x05AC) — no Personal Hotspot or AirPlay needed"
            )
        else:
            self.usb_pill.setToolTip(
                "Plug your iPhone in via USB-C and turn on Settings -> Personal Hotspot (USB Only) for wired streaming"
            )
        if not defer_polling:
            if transport in ("usb_direct", "auto", "usb"):
                if not self._usb_poll_timer.isActive():
                    self._usb_poll_timer.start()
            else:
                self._usb_poll_timer.stop()
        self._sync_audio_only_ui()
        if not defer_polling:
            self._update_usb_pill(self._last_usb_link)
        self._update_decoder_badge()

    def _poll_apple_usb_pill(self) -> None:
        transport = str(self.transport_combo.currentData() or "auto")
        if transport == "usb_direct":
            self._update_usb_pill(self._last_usb_link)
            return
        if transport in ("auto", "usb"):
            from network_doctor import get_fast_network_snapshot

            self._on_usb_link_polled(get_fast_network_snapshot())

    @staticmethod
    def _compute_airplay_ips(transport: str, snap: Any) -> list[str]:
        ips: list[str] = []
        usb_link = getattr(snap, "usb_link", None)
        wifi_ip = str(getattr(snap, "wifi_ip", "") or "")
        if usb_link and usb_link.connected and usb_link.ipv4 and transport in ("auto", "usb"):
            ips.append(usb_link.ipv4)
        if wifi_ip and wifi_ip != "Unavailable" and transport in ("auto", "wifi"):
            if wifi_ip not in ips:
                ips.append(wifi_ip)
        return ips

    def _on_usb_link_polled(self, snap: Any) -> None:
        if self._shutting_down:
            return
        self._last_net_snap = snap
        self._last_net_snap_t = time.monotonic()
        usb_link = getattr(snap, "usb_link", None)
        self._update_usb_pill(usb_link)

        if not (self._worker and self._worker.isRunning()):
            return
        if self._active_transport not in ("auto", "usb") or self._active_airplay_port <= 0:
            return

        new_ips = self._compute_airplay_ips(self._active_transport, snap)
        if new_ips == self._active_ips:
            return

        was_usb_connected = bool(
            self._active_ips and usb_link and usb_link.connected and self._active_ips[0] == usb_link.ipv4
        )
        self._active_ips = new_ips
        self._active_ip = new_ips[0] if new_ips else ""

        if new_ips:
            booster = self._ensure_mdns_booster()
            booster.update_ips(new_ips)
            if not booster.is_running:
                booster.start(
                    self._active_receiver_name,
                    new_ips,
                    on_status=lambda ok, _port, text: self._emit_mdns_status(ok, text),
                )
            if self.ble_checkbox.isChecked():
                self._ensure_ble_beacon().start(
                    new_ips[0],
                    self._active_airplay_port,
                    on_status=lambda text: self._emit_ble_status(text),
                )
            if usb_link and usb_link.connected:
                self._append_log(
                    f"[USB-C] Wired Hotspot detected ({usb_link.ipv4}) — boosting AirPlay discovery immediately."
                )
                self.home_health_lbl.setText(f"USB-C ready ({usb_link.ipv4}) — select PC in Screen Mirroring")
            elif not was_usb_connected:
                self._append_log(f"[Discovery] Active AirPlay interface updated: {', '.join(new_ips)}")
        else:
            if self._mdns_booster is not None:
                self._mdns_booster.stop()
            if self._ble_beacon is not None:
                self._ble_beacon.stop()
            self.diag_mdns_live_val.setText("Waiting for USB-C")
            self.diag_mdns_live_val.setStyleSheet("color: #E5A93B; font-weight: 500;")
            self._on_ble_beacon_status("Off")
            self.home_health_lbl.setText("Waiting for USB-C Hotspot (Settings -> Personal Hotspot -> USB Only)")

    def _refresh_usb_direct_ui(self, status: Optional[dict[str, object]] = None) -> None:
        if status is not None:
            self._usb_direct_status = status
        st = self._usb_direct_status
        busy = self._usb_action_busy
        if not st:
            self.diag_usb_engine_val.setText("Checking")
            self.diag_usb_mode_val.setText("Checking")
            self.usb_direct_action_btn.setEnabled(False)
            return

        engine_ready = bool(st.get("engine_ready"))
        self.diag_usb_engine_val.setText(str(st.get("engine_label", "Checking")))
        self.diag_usb_engine_val.setStyleSheet(
            "color: #4CC38A; font-weight: 500;" if engine_ready else "color: #E5484D; font-weight: 500;"
        )

        leftover = bool(st.get("has_leftover_filter"))
        mode_label = str(st.get("usb_mode_label", "Checking"))
        self.diag_usb_mode_val.setText(mode_label)
        if leftover:
            self.diag_usb_mode_val.setStyleSheet("color: #E5A93B; font-weight: 500;")
            self.usb_direct_action_btn.setText("Clean Old libusb0 Filter")
            self.usb_direct_action_btn.setEnabled(not busy)
        elif "Ready" in mode_label:
            self.diag_usb_mode_val.setStyleSheet("color: #4CC38A; font-weight: 500;")
            self.usb_direct_action_btn.setText("Prepare iPhone (Dev Mode / DDI)")
            self.usb_direct_action_btn.setEnabled(not busy)
        else:
            self.diag_usb_mode_val.setStyleSheet("color: #85858B; font-weight: 500;")
            self.usb_direct_action_btn.setText("Prepare iPhone (Dev Mode / DDI)")
            self.usb_direct_action_btn.setEnabled(not busy)

    def _run_usb_direct_action(self) -> None:
        if self._usb_action_busy or (self._usb_action_worker and self._usb_action_worker.isRunning()):
            return
        action = "clean_libusb0" if self._usb_direct_status.get("has_leftover_filter") else "prepare_iphone"
        self._usb_action_busy = True
        self.usb_direct_action_btn.setEnabled(False)
        if action == "clean_libusb0":
            self.usb_direct_action_btn.setText("Cleaning libusb0 Filter...")
            self._append_log("[USB Direct] Removing legacy libusb0 UpperFilter from iPhone...")
        else:
            self.usb_direct_action_btn.setText("Preparing iPhone...")
            self._append_log("[USB Direct] Checking Developer Mode & Developer Disk Image (DDI)...")
        worker = UsbDirectActionWorker(action, self)
        self._usb_action_worker = worker
        self._attach_worker_cleanup("_usb_action_worker", worker)
        worker.log_line.connect(self._append_log)
        worker.completed.connect(self._on_usb_direct_action_done)
        worker.start()

    def _on_usb_direct_action_done(self, ok: bool, msg: str) -> None:
        self._usb_action_busy = False
        if self._shutting_down:
            return
        self._append_log(f"[USB Direct] {msg}")
        self._refresh_usb_direct_ui()
        self._refresh_diagnostics()
        self._update_usb_pill(self._last_usb_link)
        if ok:
            QMessageBox.information(self, "Silent USB Direct", msg)
        else:
            QMessageBox.warning(self, "Silent USB Direct", msg)

    def _persist_ui_settings(self) -> None:
        self._config["receiver_name"] = self.name_input.text().strip() or "PC AirPlay Studio"
        self._config["preset_key"] = str(self.preset_combo.currentData() or "moonlight")
        self._config["transport_mode"] = str(self.transport_combo.currentData() or "auto")
        self._config["resolution_key"] = str(self.resolution_combo.currentData() or "4k_supersampled")
        self._config["decoder_key"] = str(self.decoder_combo.currentData() or "nvdec")
        self._config["low_latency_audio"] = self.ll_audio_checkbox.isChecked()
        self._config["require_pin"] = self.pin_checkbox.isChecked()
        self._config["h265"] = self.h265_checkbox.isChecked()
        self._config["srgb"] = self.srgb_checkbox.isChecked()
        self._config["audio_only"] = self.audio_only_checkbox.isChecked()
        self._config["ble_beacon"] = self.ble_checkbox.isChecked()
        self._config["restrict_devices"] = self.restrict_checkbox.isChecked()
        save_app_config(self._config, CONFIG_PATH)

    def _select_quick_mode(self, mode: str) -> None:
        if self._worker and self._worker.isRunning():
            return
        if mode == "ultra":
            self.audio_only_checkbox.setChecked(False)
            idx = self.preset_combo.findData("moonlight")
            if idx >= 0:
                self.preset_combo.setCurrentIndex(idx)
            self.h265_checkbox.setChecked(True)
            self.ll_audio_checkbox.setChecked(True)
        elif mode == "balanced":
            self.audio_only_checkbox.setChecked(False)
            idx = self.preset_combo.findData("balanced")
            if idx >= 0:
                self.preset_combo.setCurrentIndex(idx)
        elif mode == "music":
            self.audio_only_checkbox.setChecked(True)

        self._persist_ui_settings()
        self._refresh_quick_mode_buttons()
        self._update_decoder_badge()

    def _refresh_quick_mode_buttons(self) -> None:
        audio_only = self.audio_only_checkbox.isChecked()
        preset_key = str(self.preset_combo.currentData() or "moonlight")
        states = {
            self.mode_ultra_btn: (not audio_only and preset_key in ("moonlight", "low_latency")),
            self.mode_balanced_btn: (not audio_only and preset_key in ("balanced", "cinema")),
            self.mode_music_btn: audio_only,
        }
        for btn, active in states.items():
            btn.setProperty("active", "true" if active else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _apply_moonlight_preset(self) -> None:
        if self._worker and self._worker.isRunning():
            return
        for combo, val in (
            (self.resolution_combo, "4k_supersampled"),
            (self.decoder_combo, "nvdec"),
            (self.preset_combo, "moonlight"),
        ):
            idx = combo.findData(val)
            if idx >= 0:
                combo.setCurrentIndex(idx)
        self.audio_only_checkbox.setChecked(False)
        self.h265_checkbox.setChecked(True)
        self.srgb_checkbox.setChecked(False)
        self.ll_audio_checkbox.setChecked(True)
        self._persist_ui_settings()
        self._refresh_quick_mode_buttons()
        self._update_decoder_badge()
        self._append_log("[Quality] Applied best-quality preset (4K HEVC + NVDEC Zero-Delay + WASAPI Low-Latency).")

    def _on_resolution_changed(self, _idx: int) -> None:
        res_key = str(self.resolution_combo.currentData() or "1080p_native")
        _, _, requires_h265 = RESOLUTION_PROFILES.get(res_key, ("", "1920x1080@60", False))
        if requires_h265 and not self.h265_checkbox.isChecked():
            self.h265_checkbox.setChecked(True)
        self._persist_ui_settings()
        self._update_decoder_badge()

    def _on_decoder_changed(self, _idx: int) -> None:
        self._persist_ui_settings()
        self._update_decoder_badge()

    def _on_preset_combo_changed(self, _idx: int) -> None:
        self._persist_ui_settings()
        self._refresh_quick_mode_buttons()

    def _on_codec_toggled(self, _checked: bool) -> None:
        self._persist_ui_settings()
        self._update_decoder_badge()

    def _on_audio_only_toggled(self, _checked: bool) -> None:
        self._sync_audio_only_ui()
        self._persist_ui_settings()
        self._refresh_quick_mode_buttons()

    def _is_airplay_audio_only(self) -> bool:
        return (
            self.audio_only_checkbox.isChecked()
            and str(self.transport_combo.currentData() or "auto") != "usb_direct"
        )

    def _sync_audio_only_ui(self) -> None:
        airplay_audio_only = self._is_airplay_audio_only()
        running = bool(self._worker and self._worker.isRunning())
        self.resolution_combo.setEnabled(not running and not airplay_audio_only)
        self.decoder_combo.setEnabled(not running and not airplay_audio_only)
        self.moonlight_btn.setEnabled(not running)
        self.h265_checkbox.setEnabled(not running and not airplay_audio_only)
        self.srgb_checkbox.setEnabled(not running and not airplay_audio_only)
        self.screenshot_btn.setEnabled(not airplay_audio_only)
        if hasattr(self, "fullscreen_btn"):
            self.fullscreen_btn.setEnabled(not airplay_audio_only)
        stop_busy = bool(self._record_stop_worker and self._record_stop_worker.isRunning())
        self.record_btn.setEnabled(
            (not airplay_audio_only or self._is_recording() or self._recording_ui_active)
            and not self._ffmpeg_installing
            and not stop_busy
        )

        self.now_playing_card.setVisible(airplay_audio_only)
        if airplay_audio_only:
            self._refresh_now_playing()
            if not self._now_playing_timer.isActive():
                self._now_playing_timer.start()
        else:
            self._now_playing_timer.stop()

        if not running:
            self._update_decoder_badge()

    def _update_decoder_badge(self, software_fallback: bool = False) -> None:
        is_direct = str(self.transport_combo.currentData() or "auto") == "usb_direct"
        if self.audio_only_checkbox.isChecked() and not is_direct:
            badge_txt = "Lossless ALAC"
            self.decoder_badge.setText(badge_txt)
            self.decoder_badge.setStyleSheet(
                "background-color: #0D1117; color: #34D399; border: 1px solid rgba(52, 211, 153, 85); "
                'border-radius: 6px; padding: 3px 8px; font-family: "Cascadia Mono", "Consolas", monospace; '
                "font-size: 11px; font-weight: 500;"
            )
            if hasattr(self, "signal_deck"):
                self.signal_deck.set_telemetry(pipeline_label=badge_txt, audio_only=True)
            return
        if software_fallback:
            badge_txt = "SW Decode (avdec)"
            self.decoder_badge.setText(badge_txt)
            self.decoder_badge.setStyleSheet(
                "background-color: #0D1117; color: #F59E0B; border: 1px solid rgba(245, 158, 11, 90); "
                'border-radius: 6px; padding: 3px 8px; font-family: "Cascadia Mono", "Consolas", monospace; '
                "font-size: 11px; font-weight: 500;"
            )
            if hasattr(self, "signal_deck"):
                self.signal_deck.set_telemetry(pipeline_label=badge_txt, audio_only=False)
            return
        dec_key = str(self.decoder_combo.currentData() or "nvdec")
        res_key = str(self.resolution_combo.currentData() or "4k_supersampled")
        dec_short = {"nvdec": "NVDEC", "d3d11": "D3D11", "auto": "Auto HW"}.get(dec_key, "HW")
        if is_direct:
            badge_txt = f"{dec_short} · USB HEVC"
            self.decoder_badge.setText(badge_txt)
            self.decoder_badge.setStyleSheet(
                "background-color: #0D1117; color: #34D399; border: 1px solid rgba(52, 211, 153, 85); "
                'border-radius: 6px; padding: 3px 8px; font-family: "Cascadia Mono", "Consolas", monospace; '
                "font-size: 11px; font-weight: 500;"
            )
            if hasattr(self, "signal_deck"):
                self.signal_deck.set_telemetry(pipeline_label=badge_txt, audio_only=False)
            return
        res_short = {"4k_supersampled": "4K", "1440p_crisp": "1440p", "1080p_native": "1080p"}.get(res_key, "1080p")
        codec = "HEVC" if self.h265_checkbox.isChecked() else "H.264"
        badge_txt = f"{dec_short} · {res_short} {codec}"
        self.decoder_badge.setText(badge_txt)
        self.decoder_badge.setStyleSheet(
            "background-color: #0D1117; color: #94A3B8; border: 1px solid #1E2633; "
            'border-radius: 6px; padding: 3px 8px; font-family: "Cascadia Mono", "Consolas", monospace; '
            "font-size: 11px; font-weight: 500;"
        )
        if hasattr(self, "signal_deck"):
            self.signal_deck.set_telemetry(pipeline_label=badge_txt, audio_only=False)

    # ── Now Playing (ALAC) ────────────────────────────────────────────────────

    def _on_captures_fs_changed(self, _path: str) -> None:
        if self._fs_watcher is not None:
            if COVER_ART_PATH.exists() and str(COVER_ART_PATH) not in self._fs_watcher.files():
                self._fs_watcher.addPath(str(COVER_ART_PATH))
            if METADATA_PATH.exists() and str(METADATA_PATH) not in self._fs_watcher.files():
                self._fs_watcher.addPath(str(METADATA_PATH))
        if self.audio_only_checkbox.isChecked():
            self._refresh_now_playing()

    def _refresh_now_playing(self) -> None:
        if METADATA_PATH.is_file():
            try:
                mtime = METADATA_PATH.stat().st_mtime
            except OSError:
                mtime = None
            if mtime != self._last_meta_mtime:
                self._last_meta_mtime = mtime
                title, artist, album = parse_track_metadata(METADATA_PATH)
                self.track_title_lbl.setText(title)
                self.track_artist_lbl.setText(artist)
                self.track_album_lbl.setText(album)
        elif self._last_meta_mtime is not None:
            self._last_meta_mtime = None
            self.track_title_lbl.setText("No track playing")
            self.track_artist_lbl.setText("—")
            self.track_album_lbl.setText("—")

        if COVER_ART_PATH.is_file():
            try:
                mtime = COVER_ART_PATH.stat().st_mtime
            except OSError:
                mtime = None
            if mtime != self._last_cover_mtime:
                pix = QPixmap(str(COVER_ART_PATH))
                if not pix.isNull():
                    self._last_cover_mtime = mtime
                    self.cover_art_lbl.setPixmap(
                        _rounded_pixmap(pix, size=80, radius=8, dpr=self.devicePixelRatioF())
                    )
                    self.cover_art_lbl.setText("")
        elif self._last_cover_mtime is not None:
            self._last_cover_mtime = None
            self.cover_art_lbl.setPixmap(QPixmap())
            self.cover_art_lbl.setText("ALAC")

    # ── Trusted Device Whitelist ──────────────────────────────────────────────

    def _refresh_trusted_combo(self) -> None:
        self.trusted_combo.clear()
        devices = self._config.get("trusted_devices", [])
        if not devices:
            self.trusted_combo.addItem("No trusted devices", "")
            self.trusted_combo.setEnabled(False)
            self.remove_trust_btn.setEnabled(False)
        else:
            for entry in devices:
                dev_id = entry["id"]
                label = entry.get("label", "iOS Device")
                self.trusted_combo.addItem(f"{label}  [{dev_id}]", dev_id)
            self.trusted_combo.setEnabled(True)
            self.remove_trust_btn.setEnabled(not (self._worker and self._worker.isRunning()))

    def _on_device_seen(self, dev_id: str, label: str) -> None:
        self._last_seen_device = (dev_id, label)
        trusted_ids = {d["id"] for d in self._config.get("trusted_devices", [])}
        status_tag = "Trusted" if dev_id in trusted_ids else "Untrusted"
        self.last_device_lbl.setText(f"Last device: {label} ({dev_id}) · {status_tag}")
        self.trust_btn.setEnabled(dev_id not in trusted_ids)
        if hasattr(self, "signal_deck") and label:
            self.signal_deck.set_telemetry(source_label=label)

    def _trust_current_device(self) -> None:
        if not self._last_seen_device:
            return
        dev_id, label = self._last_seen_device
        devices = list(self._config.get("trusted_devices", []))
        if not any(d["id"] == dev_id for d in devices):
            devices.append({"id": dev_id, "label": label})
            self._config["trusted_devices"] = devices
            save_app_config(self._config, CONFIG_PATH)
            self._refresh_trusted_combo()
            self._append_log(f"[Whitelist] Trusted iPhone added: {label} ({dev_id})")
        self._on_device_seen(dev_id, label)

    def _remove_selected_trusted_device(self) -> None:
        dev_id = self.trusted_combo.currentData()
        if not dev_id:
            return
        devices = [d for d in self._config.get("trusted_devices", []) if d["id"] != dev_id]
        self._config["trusted_devices"] = devices
        save_app_config(self._config, CONFIG_PATH)
        self._refresh_trusted_combo()
        self._append_log(f"[Whitelist] Removed trusted iPhone: {dev_id}")
        if self._last_seen_device:
            self._on_device_seen(*self._last_seen_device)

    def _on_restrict_toggled(self, checked: bool) -> None:
        self._persist_ui_settings()
        if checked and not self._config.get("trusted_devices"):
            self._append_log(
                "[Whitelist] No trusted iPhones saved yet — connect once and click 'Trust Current iPhone'."
            )

    # ── Single-Instance IPC & Window Visibility ───────────────────────────────

    def _start_ipc_server(self) -> None:
        try:
            QLocalServer.removeServer(IPC_SERVER_NAME)
            server = QLocalServer(self)
            server.newConnection.connect(self._on_ipc_connection)
            if server.listen(IPC_SERVER_NAME):
                self._ipc_server = server
        except Exception:
            self._ipc_server = None

    def _on_ipc_connection(self) -> None:
        while self._ipc_server and self._ipc_server.hasPendingConnections():
            sock = self._ipc_server.nextPendingConnection()
            if sock is None:
                continue
            try:
                sock.waitForReadyRead(200)
                cmd = bytes(sock.readAll()).decode("utf-8", errors="ignore").strip().upper()
                if cmd in ("", "SHOW"):
                    self._bring_to_front()
            except Exception:
                pass
            finally:
                sock.disconnectFromServer()
                sock.deleteLater()

    def _bring_to_front(self) -> None:
        self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()
        try:
            hwnd = int(self.winId())
            user32 = get_user32()
            user32.ShowWindow(wintypes.HWND(hwnd), 9)  # SW_RESTORE
            user32.SetForegroundWindow(wintypes.HWND(hwnd))
        except Exception:
            pass

    def _toggle_window_visibility(self) -> None:
        if self.isVisible() and not self.isMinimized():
            self.hide()
        else:
            self._bring_to_front()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._bring_to_front()

    def _append_log(self, text: str) -> None:
        if self._shutting_down:
            return
        self._pending_log_lines.append(text)
        if not self._log_flush_timer.isActive():
            self._log_flush_timer.start()

    def _flush_pending_logs(self) -> None:
        if self._shutting_down or not self._pending_log_lines:
            self._pending_log_lines.clear()
            return
        batch = "\n".join(self._pending_log_lines)
        self._pending_log_lines.clear()
        self.log_view.appendPlainText(batch)

    def _style_usb_pill(self, connected: bool, text: str) -> None:
        if connected:
            self.usb_pill.set_state(
                "#34D399",
                text,
                text_color="#EEF2F7",
                border_color="rgba(52, 211, 153, 85)",
            )
        else:
            self.usb_pill.set_state(
                "#5B6577",
                text,
                text_color="#7C889B",
                border_color="#1E2633",
            )
        if hasattr(self, "signal_deck"):
            transport = str(self.transport_combo.currentData() or "auto")
            if transport == "usb_direct":
                link_lbl = "USB Direct" if connected else "USB Direct (plug in)"
            elif transport == "wifi":
                link_lbl = f"Wi-Fi · {self._active_ip}" if self._active_ip else "Wi-Fi LAN"
            elif connected:
                link_lbl = text
            elif transport == "usb":
                link_lbl = "USB-C (unplugged)"
            else:
                link_lbl = f"Wi-Fi · {self._active_ip}" if self._active_ip else "Auto (USB-C / Wi-Fi)"
            self.signal_deck.set_telemetry(link_label=link_lbl)

    def _update_usb_pill(self, usb: Optional[UsbLinkInfo]) -> None:
        self._last_usb_link = usb
        if str(self.transport_combo.currentData() or "auto") == "usb_direct":
            if (
                self._active_transport == "usb_direct"
                and self._worker
                and self._worker.isRunning()
                and self._server_state == "Connected"
            ):
                self._style_usb_pill(True, "USB Direct live")
                return
            from engine_installer import detect_apple_usb_devices

            apple_devs = detect_apple_usb_devices()
            if apple_devs:
                first = apple_devs[0]
                self._style_usb_pill(True, f"{first['label']} USB · 05AC:{first['pid']}")
            else:
                self._style_usb_pill(False, "USB-C unplugged")
            return

        if usb and usb.connected:
            self._style_usb_pill(True, f"USB-C · {usb.ipv4}")
        else:
            self._style_usb_pill(False, "USB-C unplugged")

    def _apply_status_pill(self, state: str, fps: Optional[float] = None) -> None:
        self._server_state = state
        is_audio_only = bool(
            hasattr(self, "audio_only_checkbox")
            and self.audio_only_checkbox.isChecked()
            and self._active_transport != "usb_direct"
        )
        if state == "Offline":
            self.status_pill.set_state(
                "#5B6577",
                "Offline",
                text_color="#7C889B",
                border_color="#1E2633",
            )
        elif state == "Waiting for iPhone...":
            self.status_pill.set_state(
                "#38BDF8",
                "Standby",
                text_color="#E2E8F0",
                border_color="rgba(56, 189, 248, 85)",
            )
        elif state in ("Unlock iPhone & Trust", "Enable Developer Mode"):
            label = "Trust required" if state == "Unlock iPhone & Trust" else "Dev Mode off"
            self.status_pill.set_state(
                "#F59E0B",
                label,
                text_color="#F59E0B",
                border_color="rgba(245, 158, 11, 100)",
            )
        else:
            if is_audio_only:
                suffix = "ALAC"
            else:
                suffix = f"{fps:.0f} FPS" if fps is not None else "Signal"
            self.status_pill.set_state(
                "#34D399",
                f"Live · {suffix}",
                text_color="#EEF2F7",
                border_color="rgba(52, 211, 153, 95)",
            )
        if hasattr(self, "signal_deck"):
            self.signal_deck.set_telemetry(state=state, audio_only=is_audio_only)

    def _set_controls_locked(self, running: bool) -> None:
        audio_only = self._is_airplay_audio_only()
        for w in (
            self.name_input,
            self.transport_combo,
            self.preset_combo,
            self.pin_checkbox,
            self.ble_checkbox,
            self.ll_audio_checkbox,
            self.audio_only_checkbox,
            self.restrict_checkbox,
            self.mode_ultra_btn,
            self.mode_balanced_btn,
            self.mode_music_btn,
            self.moonlight_btn,
        ):
            w.setEnabled(not running)

        self.resolution_combo.setEnabled(not running and not audio_only)
        self.decoder_combo.setEnabled(not running and not audio_only)
        self.h265_checkbox.setEnabled(not running and not audio_only)
        self.srgb_checkbox.setEnabled(not running and not audio_only)
        self.remove_trust_btn.setEnabled(
            not running and bool(self._config.get("trusted_devices"))
        )
        airplay_running = running and self._active_transport != "usb_direct"
        self.boost_discovery_btn.setEnabled(airplay_running)
        self.home_boost_btn.setEnabled(airplay_running)
        self._update_replay_btn_state()

        if running:
            self.toggle_btn.setText("Stop Receiver")
            self.toggle_btn.setObjectName("PrimaryStop")
            if self.tray_toggle_action is not None:
                self.tray_toggle_action.setText("Stop Receiver")
        else:
            self.toggle_btn.setText("Start Receiver")
            self.toggle_btn.setObjectName("PrimaryStart")
            if self.tray_toggle_action is not None:
                self.tray_toggle_action.setText("Start Receiver")

        self.toggle_btn.style().unpolish(self.toggle_btn)
        self.toggle_btn.style().polish(self.toggle_btn)

    def _run_bootstrap(self) -> None:
        self._append_log("[Init] Checking UxPlay engine and Bonjour/mDNS status...")
        worker = BootstrapWorker(self)
        self._bootstrap_worker = worker
        self._attach_worker_cleanup("_bootstrap_worker", worker)
        worker.log_line.connect(self._append_log)
        worker.ready.connect(self._on_bootstrap_ready)
        worker.ffmpeg_ready.connect(self._on_bootstrap_ffmpeg_ready)
        worker.start()

    def _on_bootstrap_ffmpeg_ready(self, exe: Optional[Path]) -> None:
        if self._shutting_down:
            return
        if exe and not self._ffmpeg_exe:
            self._ffmpeg_exe = exe

    def _on_bootstrap_ready(
        self, exe: Optional[Path], diag: NetworkDiagnostics, usb_status: dict[str, object]
    ) -> None:
        if self._shutting_down:
            return
        self._uxplay_exe = exe
        self._update_diagnostics_ui(diag, usb_status)
        if not self._engine_logged_once:
            self._engine_logged_once = True
            if exe:
                self._append_log(f"[Init] Ready. Engine: {exe}")
            else:
                self._append_log("[Init] ERROR: UxPlay engine binary could not be located or downloaded.")

    def _refresh_diagnostics(self) -> None:
        if self._diag_worker and self._diag_worker.isRunning():
            return
        worker = DiagnosticsWorker(self)
        self._diag_worker = worker
        self._attach_worker_cleanup("_diag_worker", worker)
        worker.finished_diag.connect(self._update_diagnostics_ui)
        worker.start()

    def _update_diagnostics_ui(
        self, diag: NetworkDiagnostics, usb_status: Optional[dict[str, object]] = None
    ) -> None:
        if self._shutting_down:
            return
        self._update_usb_pill(diag.usb_link)
        self._refresh_usb_direct_ui(usb_status)

        ip_text = diag.ipv4_address
        if diag.usb_link and diag.usb_link.connected:
            ip_text = f"{diag.usb_link.ipv4} (USB-C)"
        self.diag_ip_val.setText(ip_text)

        prof_txt = diag.wifi_profile
        if diag.wifi_alias:
            prof_txt = f"{diag.wifi_profile} ({diag.wifi_alias})"
        if diag.wifi_profile == "Public":
            self.diag_profile_val.setText(f"{prof_txt} (Private required)")
            self.diag_profile_val.setStyleSheet("color: #E5A93B; font-weight: 500;")
        elif diag.wifi_profile in ("Private", "DomainAuthenticated"):
            self.diag_profile_val.setText(prof_txt)
            self.diag_profile_val.setStyleSheet("color: #4CC38A; font-weight: 500;")
        else:
            self.diag_profile_val.setText(prof_txt)
            self.diag_profile_val.setStyleSheet("color: #85858B; font-weight: 500;")

        self.diag_bonjour_val.setText(diag.bonjour_state)
        self.diag_bonjour_val.setStyleSheet(
            "color: #4CC38A; font-weight: 500;"
            if diag.bonjour_state == "Running"
            else "color: #E5484D; font-weight: 500;"
        )

        port_txt = diag.udp_5353_status
        if diag.tailscale_active:
            port_txt = f"{port_txt} · Tailscale"
        self.diag_port_val.setText(port_txt)
        self.diag_port_val.setStyleSheet(
            "color: #4CC38A; font-weight: 500;"
            if diag.udp_5353_status.startswith("Listening")
            else "color: #E5A93B; font-weight: 500;"
        )

        # Plain-English summary on Home tab
        link_desc = (
            f"USB-C {diag.usb_link.ipv4}"
            if (diag.usb_link and diag.usb_link.connected)
            else f"Wi-Fi {diag.ipv4_address}"
        )
        bonj_desc = "Bonjour running" if diag.bonjour_state == "Running" else "Bonjour stopped"
        if diag.wifi_profile == "Public":
            self.home_health_lbl.setText(
                f"{link_desc} · Public network blocks discovery — run Fix Firewall & mDNS"
            )
        else:
            self.home_health_lbl.setText(f"{link_desc} · {bonj_desc}")

    def _on_mdns_booster_status(self, verified: bool, text: str) -> None:
        if self._shutting_down:
            return
        self.diag_mdns_live_val.setText(text)
        self.diag_mdns_live_val.setStyleSheet(
            "color: #4CC38A; font-weight: 500;" if verified else "color: #E5484D; font-weight: 500;"
        )
        self.home_health_lbl.setText(text)
        self._append_log(f"[Discovery] {text}")

    def _on_ble_beacon_status(self, text: str) -> None:
        if self._shutting_down:
            return
        self.diag_ble_val.setText(text)
        if text.startswith("Broadcasting"):
            self.diag_ble_val.setStyleSheet("color: #4CC38A; font-weight: 500;")
        elif text.startswith(("Busy", "Aborted", "Unavailable")):
            self.diag_ble_val.setStyleSheet("color: #E5A93B; font-weight: 500;")
        else:
            self.diag_ble_val.setStyleSheet("color: #85858B; font-weight: 500;")

    def _boost_discovery(self) -> None:
        if not (self._worker and self._worker.isRunning()) or self._active_transport == "usb_direct":
            return
        if self._mdns_booster is not None:
            self._mdns_booster.trigger_burst()
        self._append_log("[Discovery] Bursting fresh mDNS announcements so iPhone finds this PC immediately...")

    def _run_doctor_fix(self) -> None:
        if self._doctor_worker and self._doctor_worker.isRunning():
            return
        self.fix_doctor_btn.setEnabled(False)
        self._append_log("[Doctor] Applying Private network profiles, Firewall rules, and restarting Bonjour...")
        worker = DoctorFixWorker(self._uxplay_exe, self)
        self._doctor_worker = worker
        self._attach_worker_cleanup("_doctor_worker", worker)
        worker.completed.connect(self._on_doctor_fix_done)
        worker.start()

    def _on_doctor_fix_done(
        self, ok: bool, msg: str, diag: NetworkDiagnostics, usb_status: dict[str, object]
    ) -> None:
        if self._shutting_down:
            return
        self.fix_doctor_btn.setEnabled(True)
        self._append_log(f"[Doctor] {msg}")
        self._update_diagnostics_ui(diag, usb_status)
        if ok and self._worker and self._worker.isRunning() and self._active_transport != "usb_direct":
            self._append_log("[Doctor] Restarting receiver to re-register with Bonjour...")
            self._restart_after_stop = True
            self._stop_server()

    # ── Receiver Lifecycle ────────────────────────────────────────────────────

    def _toggle_server(self) -> None:
        if self._stopping_worker:
            return
        if self._worker and self._worker.isRunning():
            self._stop_server()
        else:
            self._start_server()

    def _resolve_stable_server_mac(self, snap: Any) -> Optional[str]:
        saved = str(self._config.get("server_mac", "") or "").strip().upper()
        if re.fullmatch(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}", saved):
            return saved
        usb_mac = snap.usb_link.mac if (snap.usb_link and snap.usb_link.connected) else ""
        wifi_mac = snap.wifi_mac
        if not wifi_mac:
            from discovery_helper import get_wifi_mac

            wifi_mac = get_wifi_mac()
        chosen = (wifi_mac or usb_mac or "").strip().upper()
        if re.fullmatch(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}", chosen):
            self._config["server_mac"] = chosen
            save_app_config(self._config, CONFIG_PATH)
            return chosen
        return None

    def _start_server(self) -> None:
        if self._shutting_down:
            return
        if self._worker is not None:
            if self._worker.isRunning():
                self._append_log("[Receiver] Previous worker is still stopping — please wait before restarting.")
                return
            self._worker.deleteLater()
            self._worker = None
        if not self._uxplay_exe or not self._uxplay_exe.is_file():
            from engine_installer import find_uxplay_executable

            self._uxplay_exe = find_uxplay_executable(BASE_DIR)

        self._persist_ui_settings()
        self.pin_badge.setVisible(False)
        self.pin_badge.setText("")
        self._live_fps = None
        self._update_decoder_badge(software_fallback=False)

        transport = str(self.transport_combo.currentData() or "auto")
        self._active_transport = transport
        trusted_entries = self._config.get("trusted_devices", [])
        restrict = self.restrict_checkbox.isChecked()

        # ── Silent USB Direct Mode (NO AirPlay, NO UxPlay, NO Bonjour, NO BLE) ──
        if transport == "usb_direct":
            if not self._uxplay_exe:
                QMessageBox.warning(
                    self,
                    "GStreamer Runtime Missing",
                    "Bundled GStreamer runtime was not found under ./bin/uxplay/. Check Diagnostics & Log.",
                )
                return

            if self._usb_direct_status.get("has_leftover_filter"):
                self._append_log(
                    "[USB Direct] Note: legacy libusb0 filter detected on iPhone — you can remove it anytime via Diagnostics & Log → 'Clean Old libusb0 Filter'."
                )

            usb_trusted_ids = [d["id"] for d in trusted_entries if not is_mac_device_id(d["id"])]
            if restrict and not usb_trusted_ids:
                ans = QMessageBox.question(
                    self,
                    "No Trusted USB iPhones Saved",
                    "'Only Allow Trusted iPhones' is enabled, but no USB UDIDs are saved in your Trusted List yet "
                    "(AirPlay MAC addresses do not apply to Silent USB Direct).\n\n"
                    "Allow an untrusted iPhone to connect ONCE so you can click 'Trust Current iPhone'?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                if ans != QMessageBox.StandardButton.Yes:
                    self._append_log(
                        "[Whitelist] Start cancelled — no trusted USB UDIDs saved for Silent USB Direct."
                    )
                    return
                self._append_log(
                    "[Whitelist] User confirmed one-time open start so current USB iPhone can be trusted."
                )

            from usb_quicktime_backend import UsbQuickTimeConfig, UsbQuickTimeWorker

            qcfg = UsbQuickTimeConfig(
                base_dir=BASE_DIR,
                uxplay_exe=self._uxplay_exe,
                resolution_key=str(self.resolution_combo.currentData() or "4k_supersampled"),
                decoder_key=str(self.decoder_combo.currentData() or "nvdec"),
                enable_audio=True,
                low_latency_audio=self.ll_audio_checkbox.isChecked(),
                restrict_devices=restrict and bool(usb_trusted_ids),
                allowed_device_ids=usb_trusted_ids,
            )
            worker = UsbQuickTimeWorker(qcfg, self)
            self._worker_gen += 1
            self._restart_after_stop = False
            self._worker = worker
            self._attach_worker_cleanup("_worker", worker)
            worker.log_line.connect(self._append_log)
            worker.status_changed.connect(self._on_worker_status)
            worker.fps_updated.connect(self._on_fps_updated)
            worker.error_occurred.connect(self._on_usb_direct_error)
            worker.device_seen.connect(self._on_device_seen)
            worker.process_started.connect(self._on_process_started)
            worker.avdec_fallback_triggered.connect(self._on_avdec_fallback)
            worker.stopped.connect(self._on_worker_stopped)

            # Hard rule: zero mDNS/Bonjour and zero BLE beacons in Silent USB Direct mode
            if self._ble_beacon is not None:
                self._ble_beacon.stop()
            if self._mdns_booster is not None:
                self._mdns_booster.stop()
            self.diag_mdns_live_val.setText("Disabled (Silent USB Direct)")
            self.diag_mdns_live_val.setStyleSheet("color: #85858B; font-weight: 500;")
            self._on_ble_beacon_status("Disabled (Silent USB Direct)")
            self.usb_direct_note.setText(
                "Silent USB Direct active — native iOS 27+ USB HEVC with no AirPlay or Bonjour. Unlock and plug in"
            )
            self.usb_direct_note.setVisible(True)
            self.home_health_lbl.setText("Silent USB Direct active — unlock iPhone and plug in USB-C")
            self.screenshot_btn.setEnabled(True)
            self.record_btn.setEnabled(
                not self._ffmpeg_installing
                and not (self._record_stop_worker and self._record_stop_worker.isRunning())
            )
            self._set_controls_locked(True)
            self._apply_status_pill("Waiting for iPhone...")
            worker.start()
            return

        # ── Existing AirPlay / UxPlay Modes (Auto, USB-C Ethernet, Wi-Fi, ALAC) ──
        if not self._uxplay_exe:
            QMessageBox.warning(
                self,
                "Engine Missing",
                "UxPlay binary was not found under ./bin/uxplay/. Check the Diagnostics & Log tab.",
            )
            return

        airplay_trusted_ids = [d["id"] for d in trusted_entries if is_mac_device_id(d["id"])]
        if restrict and not airplay_trusted_ids:
            ans = QMessageBox.question(
                self,
                "No Trusted AirPlay iPhones Saved",
                "'Only Allow Trusted iPhones' is enabled, but no AirPlay MAC device IDs are saved in your Trusted List yet "
                "(USB UDIDs do not apply to AirPlay mode).\n\n"
                "Allow an untrusted iPhone to connect ONCE so you can click 'Trust Current iPhone'?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if ans != QMessageBox.StandardButton.Yes:
                self._append_log(
                    "[Whitelist] Start cancelled — no trusted AirPlay device IDs saved."
                )
                return
            self._append_log(
                "[Whitelist] User confirmed one-time open start so current AirPlay iPhone can be trusted."
            )

        receiver_name = self.name_input.text().strip() or "PC AirPlay Studio"
        if self._last_net_snap is not None and (time.monotonic() - self._last_net_snap_t) < 3.0:
            snap = self._last_net_snap
        else:
            from network_doctor import get_fast_network_snapshot

            snap = get_fast_network_snapshot()
            self._last_net_snap = snap
            self._last_net_snap_t = time.monotonic()
        usb_link = snap.usb_link
        self._update_usb_pill(usb_link)

        active_ips = self._compute_airplay_ips(transport, snap)
        if transport == "usb" and not (usb_link and usb_link.connected):
            self._append_log(
                "[USB-C] Waiting for iPhone USB-C Ethernet link — turn ON Settings -> Personal Hotspot (USB Only); will boost automatically once detected."
            )
            self.home_health_lbl.setText("Waiting for USB-C Hotspot (Settings -> Personal Hotspot -> USB Only)")
        elif usb_link.connected and transport in ("auto", "usb"):
            self._append_log(
                f"[USB-C] Wired link active ({usb_link.alias}: {usb_link.ipv4}) — streaming over USB-C."
            )

        from discovery_helper import pick_fixed_port_triple
        from uxplay_backend import UxPlayConfig, UxPlayWorker

        base_port = pick_fixed_port_triple(7100)
        self._active_ips = active_ips
        self._active_ip = active_ips[0] if active_ips else ""
        self._active_airplay_port = 0
        self._active_receiver_name = receiver_name
        active_mac = self._resolve_stable_server_mac(snap)

        cfg = UxPlayConfig(
            exe_path=self._uxplay_exe,
            receiver_name=receiver_name,
            preset_key=str(self.preset_combo.currentData() or "moonlight"),
            resolution_key=str(self.resolution_combo.currentData() or "4k_supersampled"),
            decoder_key=str(self.decoder_combo.currentData() or "nvdec"),
            low_latency_audio=self.ll_audio_checkbox.isChecked(),
            require_pin=self.pin_checkbox.isChecked(),
            h265=self.h265_checkbox.isChecked(),
            srgb=self.srgb_checkbox.isChecked(),
            audio_only=self.audio_only_checkbox.isChecked(),
            cover_art_path=COVER_ART_PATH,
            metadata_path=METADATA_PATH,
            restrict_devices=restrict and bool(airplay_trusted_ids),
            allowed_device_ids=airplay_trusted_ids,
            base_port=base_port,
            mac_address=active_mac,
            key_path=KEY_PATH,
        )

        worker = UxPlayWorker(cfg, self)
        self._worker_gen += 1
        self._restart_after_stop = False
        self._worker = worker
        self._attach_worker_cleanup("_worker", worker)
        worker.log_line.connect(self._append_log)
        worker.status_changed.connect(self._on_worker_status)
        worker.fps_updated.connect(self._on_fps_updated)
        worker.pin_detected.connect(self._on_pin_detected)
        worker.device_seen.connect(self._on_device_seen)
        worker.process_started.connect(self._on_process_started)
        worker.server_ready.connect(self._on_server_ready)
        worker.avdec_fallback_triggered.connect(self._on_avdec_fallback)
        worker.stopped.connect(self._on_worker_stopped)

        if self.audio_only_checkbox.isChecked():
            self._append_log(
                "[Audio-Only] Video mirroring is OFF (-vs 0) — select this PC in iPhone Control Center Audio / Apple Music (not Screen Mirroring)."
            )
            self.home_health_lbl.setText("Audio-Only ALAC active — select PC from Apple Music or Control Center")
        else:
            self.home_health_lbl.setText("Starting AirPlay receiver")
        self.diag_mdns_live_val.setText("Registering")
        self.diag_mdns_live_val.setStyleSheet("color: #A1A1A6; font-weight: 500;")
        self._set_controls_locked(True)
        self._apply_status_pill("Waiting for iPhone...")
        worker.start()

    def _on_usb_direct_error(self, msg: str) -> None:
        if self._shutting_down:
            return
        self._refresh_usb_direct_ui()
        QMessageBox.warning(self, "Silent USB Direct", msg)

    def _is_current_worker_sender(self) -> bool:
        sender = self.sender()
        return sender is None or sender is self._worker

    def _on_server_ready(self, airplay_port: int) -> None:
        if self._shutting_down or not self._is_current_worker_sender():
            return
        if not (self._worker and self._worker.isRunning()) or self._active_transport == "usb_direct":
            return
        self._active_airplay_port = airplay_port
        ips = list(self._active_ips)
        if not ips and self._active_transport != "usb":
            fallback_ip = self._active_ip
            if not fallback_ip:
                from network_doctor import get_wifi_ipv4

                fallback_ip = get_wifi_ipv4()
            if fallback_ip and fallback_ip != "Unavailable":
                ips = [fallback_ip]
                self._active_ips = ips
                self._active_ip = fallback_ip

        if not ips:
            if self._active_transport == "usb":
                self.diag_mdns_live_val.setText("Waiting for USB-C")
            else:
                self.diag_mdns_live_val.setText("No Wi-Fi / LAN")
                self.home_health_lbl.setText(
                    "PC Wi-Fi / Ethernet is disconnected — connect PC to Wi-Fi (same router as iPhone) or use Silent USB Direct"
                )
                self._append_log(
                    "[Discovery] No active Wi-Fi or Ethernet IPv4 detected — connect your PC to Wi-Fi (same network as your iPhone) or use Silent USB Direct."
                )
            self.diag_mdns_live_val.setStyleSheet("color: #E5A93B; font-weight: 500;")
            self._on_ble_beacon_status("Off")
            return

        self._discovery_gen += 1
        self._ensure_mdns_booster().start(
            self._active_receiver_name,
            ips,
            on_status=lambda ok, _port, text: self._emit_mdns_status(ok, text),
        )
        if self.ble_checkbox.isChecked():
            self._ensure_ble_beacon().start(
                ips[0],
                airplay_port,
                on_status=lambda text: self._emit_ble_status(text),
            )
        else:
            self._on_ble_beacon_status("Off")

    def _stop_discovery(self, send_goodbye: bool = True) -> None:
        """Stop BLE on the GUI thread (WinRT-safe) and detach+stop mDNS booster off-thread."""
        if self._ble_beacon is not None:
            try:
                self._ble_beacon.stop()
            except Exception as exc:
                self._append_log(f"[BLE] Stop warning: {exc}")
        booster = self._mdns_booster
        self._mdns_booster = None
        if booster is not None:
            import threading

            gen = self._discovery_gen

            def _stop_mdns() -> None:
                try:
                    booster.stop(
                        send_goodbye=send_goodbye,
                        should_send_goodbye=lambda g=gen: (
                            self._discovery_gen == g and not self._restart_after_stop
                        ),
                    )
                except Exception as exc:
                    print(f"[Discovery] mDNS booster stop warning: {exc}", file=sys.stderr)

            threading.Thread(target=_stop_mdns, daemon=True).start()

    def _stop_server(self) -> None:
        if self._stopping_worker:
            return
        self._stop_discovery(send_goodbye=not self._restart_after_stop)
        self.diag_mdns_live_val.setText("Idle")
        self.diag_mdns_live_val.setStyleSheet("color: #85858B; font-weight: 500;")
        self._on_ble_beacon_status("Off")
        if self._is_recording() or self._recording_ui_active:
            self._stop_recording(sync=False)
        worker = self._worker
        gen = self._worker_gen
        if worker and worker.isRunning():
            tag = "[USB Direct]" if self._active_transport == "usb_direct" else "[UxPlay]"
            self._append_log(f"{tag} Stopping receiver...")
            self._stopping_worker = True
            self.toggle_btn.setEnabled(False)
            self.toggle_btn.setText("Stopping...")
            worker.request_stop()
            QTimer.singleShot(4500, lambda w=worker, g=gen: self._on_worker_stop_timeout(w, g))
            return
        self._finalize_stopped_state(gen)

    def _on_worker_stop_timeout(self, worker: Any, gen: int) -> None:
        if self._shutting_down or not self._stopping_worker or self._worker is not worker:
            return
        tag = "[USB Direct]" if self._active_transport == "usb_direct" else "[UxPlay]"
        self._append_log(f"{tag} Worker is still shutting down in background...")
        # Detach self._worker without blocking `finished` so _attach_worker_cleanup still runs deleteLater.
        self._worker = None
        self._finalize_stopped_state(gen)

    def _finalize_stopped_state(self, expected_gen: Optional[int] = None) -> None:
        gen = self._worker_gen if expected_gen is None else expected_gen
        if self._finalized_worker_gen == gen:
            return
        self._finalized_worker_gen = gen
        self._stopping_worker = False
        self.toggle_btn.setEnabled(True)
        self._current_pid = None
        self._fullscreen_mgr.clear()
        self._unregister_video_hotkeys()
        self._update_fullscreen_btn_ui()
        self._live_fps = None
        self._active_ips = []
        self._active_airplay_port = 0
        self._set_controls_locked(False)
        self._apply_status_pill("Offline")
        self._sync_transport_ui()
        self._refresh_diagnostics()
        if self._restart_after_stop:
            QTimer.singleShot(300, self._start_server)

    def _on_process_started(self, pid: int) -> None:
        if not self._is_current_worker_sender():
            return
        self._current_pid = pid
        self._sync_video_hotkeys()

    def _on_worker_status(self, state: str) -> None:
        if not self._is_current_worker_sender():
            return
        if state == "Waiting for iPhone...":
            self._live_fps = None
            if self._active_transport != "usb_direct" and self._mdns_booster is not None:
                self._mdns_booster.set_paused(False)
                self._mdns_booster.trigger_burst()
            self._apply_status_pill("Waiting for iPhone...")
        elif state == "Unlock iPhone & Trust":
            self._live_fps = None
            self._apply_status_pill("Unlock iPhone & Trust")
            self.home_health_lbl.setText("Unlock iPhone & tap 'Trust This Computer'")
        elif state == "Enable Developer Mode":
            self._live_fps = None
            self._apply_status_pill("Enable Developer Mode")
            self.home_health_lbl.setText("Turn ON Settings → Privacy & Security → Developer Mode on iPhone & reboot")
            self.usb_direct_note.setText(
                "Developer Mode required: enable Settings → Privacy & Security → Developer Mode on your iPhone."
            )
        elif state == "Connected":
            if self._active_transport != "usb_direct":
                if self._mdns_booster is not None:
                    self._mdns_booster.set_paused(True)
            else:
                self.home_health_lbl.setText("Silent USB Direct live — native USB-C HEVC stream")
                self.usb_direct_note.setText(
                    "Silent USB Direct active — native iOS 27+ USB HEVC with no AirPlay or Bonjour"
                )
                self._style_usb_pill(True, "USB Direct live")
            self._apply_status_pill("Connected", self._live_fps)
        elif state == "Offline":
            self._live_fps = None
            self._apply_status_pill("Offline")
        self._update_replay_btn_state()
        self._sync_video_hotkeys()
        self._update_fullscreen_btn_ui()

    def _on_fps_updated(self, fps: float) -> None:
        if not self._is_current_worker_sender():
            return
        self._live_fps = fps
        self._apply_status_pill("Connected", fps)
        if hasattr(self, "signal_deck"):
            self.signal_deck.push_fps(fps)

    def _on_pin_detected(self, pin: str) -> None:
        if not self._is_current_worker_sender():
            return
        self.pin_badge.setText(f"Pairing PIN   {pin}")
        self.pin_badge.setVisible(True)
        self.tabs.setCurrentIndex(0)

    def _on_avdec_fallback(self) -> None:
        if not self._is_current_worker_sender():
            return
        self._update_decoder_badge(software_fallback=True)

    def _on_worker_stopped(self) -> None:
        if self._shutting_down or not self._is_current_worker_sender():
            return
        if self._is_recording() or self._recording_ui_active:
            self._stop_recording(sync=False)
        if self._worker and not self._worker.isRunning():
            self._worker = None
        self._stop_discovery(send_goodbye=not self._restart_after_stop)
        self.diag_mdns_live_val.setText("Idle")
        self.diag_mdns_live_val.setStyleSheet("color: #85858B; font-weight: 500;")
        self._on_ble_beacon_status("Off")
        self._finalize_stopped_state(self._worker_gen)

    # ── Mirrored Video Fullscreen (F11 / Esc) ─────────────────────────────────

    def _install_foreground_hook(self) -> None:
        """Listen for foreground focus changes so F11/Esc only bind when the mirrored video is active."""
        if self._fg_hook is not None:
            return
        try:
            user32 = get_user32()

            def _on_fg_event(
                _hook: int,
                _event: int,
                hwnd: int,
                _id_object: int,
                _id_child: int,
                _thread: int,
                _time: int,
            ) -> None:
                if self._shutting_down:
                    return
                try:
                    self._sync_video_hotkeys(int(hwnd or 0))
                except Exception:
                    pass

            cb = WINEVENTPROC(_on_fg_event)
            hook = user32.SetWinEventHook(
                EVENT_SYSTEM_FOREGROUND,
                EVENT_SYSTEM_FOREGROUND,
                None,
                cb,
                0,
                0,
                WINEVENT_OUTOFCONTEXT,
            )
            if hook:
                self._fg_hook_cb = cb
                self._fg_hook = int(hook)
                self._sync_video_hotkeys()
        except Exception:
            self._fg_hook = None
            self._fg_hook_cb = None

    def _uninstall_foreground_hook(self) -> None:
        self._unregister_video_hotkeys()
        hook = self._fg_hook
        self._fg_hook = None
        if hook:
            try:
                get_user32().UnhookWinEvent(wintypes.HANDLE(hook))
            except Exception:
                pass
        self._fg_hook_cb = None

    def _unregister_video_hotkeys(self) -> None:
        if not self._f11_hotkey_registered and not self._esc_hotkey_registered:
            return
        try:
            user32 = get_user32()
            wh = wintypes.HWND(int(self.winId()))
            if self._f11_hotkey_registered:
                user32.UnregisterHotKey(wh, _HOTKEY_ID_F11)
            if self._esc_hotkey_registered:
                user32.UnregisterHotKey(wh, _HOTKEY_ID_ESC)
        except Exception:
            pass
        self._f11_hotkey_registered = False
        self._esc_hotkey_registered = False

    def _sync_video_hotkeys(self, fg_hwnd: Optional[int] = None) -> None:
        """Bind F11 (and Esc while fullscreen) only when the mirrored iPhone window has focus."""
        if self._shutting_down or not self._current_pid or self._is_airplay_audio_only():
            self._unregister_video_hotkeys()
            return
        try:
            user32 = get_user32()
            main_hwnd = int(self.winId())
            if fg_hwnd is None:
                fg_hwnd = int(user32.GetForegroundWindow() or 0)
            on_video = bool(
                fg_hwnd
                and is_mirrored_video_hwnd(fg_hwnd, self._current_pid, exclude_hwnd=main_hwnd)
            )
            if not on_video:
                self._unregister_video_hotkeys()
                return

            wh = wintypes.HWND(main_hwnd)
            if not self._f11_hotkey_registered:
                if user32.RegisterHotKey(wh, _HOTKEY_ID_F11, MOD_NOREPEAT, VK_F11):
                    self._f11_hotkey_registered = True

            root_hwnd = int(user32.GetAncestor(wintypes.HWND(fg_hwnd), GA_ROOT) or fg_hwnd)
            want_esc = self._fullscreen_mgr.is_fullscreen(root_hwnd)
            if want_esc and not self._esc_hotkey_registered:
                if user32.RegisterHotKey(wh, _HOTKEY_ID_ESC, MOD_NOREPEAT, VK_ESCAPE):
                    self._esc_hotkey_registered = True
            elif not want_esc and self._esc_hotkey_registered:
                user32.UnregisterHotKey(wh, _HOTKEY_ID_ESC)
                self._esc_hotkey_registered = False
        except Exception:
            self._unregister_video_hotkeys()

    def nativeEvent(self, eventType: Any, message: Any) -> Any:
        try:
            if bytes(eventType) == b"windows_generic_MSG" and message:
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == WM_HOTKEY:
                    hk_id = int(msg.wParam)
                    if hk_id == _HOTKEY_ID_F11:
                        QTimer.singleShot(0, self._toggle_mirror_fullscreen)
                        return True, 0
                    if hk_id == _HOTKEY_ID_ESC:
                        QTimer.singleShot(0, self._exit_mirror_fullscreen)
                        return True, 0
        except Exception:
            pass
        return super().nativeEvent(eventType, message)

    def _update_fullscreen_btn_ui(self) -> None:
        if not hasattr(self, "fullscreen_btn"):
            return
        if self._fullscreen_mgr.is_fullscreen():
            self.fullscreen_btn.setText(" Exit Fullscreen (F11)")
        else:
            self.fullscreen_btn.setText(" Fullscreen (F11)")

    def _find_active_video_hwnd(self) -> Optional[int]:
        if not self._current_pid or self._is_airplay_audio_only():
            return None
        from capture_manager import find_airplay_window

        win = find_airplay_window(self._current_pid, exclude_hwnd=int(self.winId()))
        return int(win.hwnd) if win is not None else None

    def _toggle_mirror_fullscreen(self) -> None:
        if self._shutting_down or self._is_airplay_audio_only():
            return
        hwnd = self._find_active_video_hwnd()
        if not hwnd:
            self._fullscreen_mgr.prune_dead()
            self._update_fullscreen_btn_ui()
            if self.isActiveWindow():
                self.home_health_lbl.setText(
                    "Start screen mirroring on your iPhone first, then press F11 for fullscreen"
                )
            return
        ok, is_fs = self._fullscreen_mgr.toggle(hwnd)
        if ok:
            self._append_log(
                "[Display] Mirrored screen: Fullscreen (F11 or Esc to exit)"
                if is_fs
                else "[Display] Mirrored screen: Windowed"
            )
            self._update_fullscreen_btn_ui()
            self._sync_video_hotkeys()

    def _exit_mirror_fullscreen(self) -> None:
        if self._shutting_down:
            return
        hwnd = self._find_active_video_hwnd()
        if not hwnd or not self._fullscreen_mgr.is_fullscreen(hwnd):
            self._sync_video_hotkeys()
            self._update_fullscreen_btn_ui()
            return
        if self._fullscreen_mgr.exit_fullscreen(hwnd):
            self._append_log("[Display] Mirrored screen: Windowed")
            self._update_fullscreen_btn_ui()
            self._sync_video_hotkeys()

    # ── Capture (Screenshot & MP4 Record) ─────────────────────────────────────

    def _take_screenshot(self) -> None:
        if self._is_airplay_audio_only():
            return
        usb_worker = self._active_usb_direct_worker()
        if usb_worker is not None and usb_worker.has_buffered_video():
            if self._stream_shot_worker and self._stream_shot_worker.isRunning():
                return
            if not self._ffmpeg_exe:
                from capture_manager import find_ffmpeg

                self._ffmpeg_exe = find_ffmpeg()
            if self._ffmpeg_exe:
                gop = usb_worker.snapshot_latest_gop()
                if gop:
                    CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
                    ts_str = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
                    out_path = CAPTURES_DIR / f"screenshot_{ts_str}.png"
                    self.screenshot_btn.setEnabled(False)
                    self.screenshot_btn.setText(" Grabbing...")
                    worker = StreamScreenshotWorker(self._ffmpeg_exe, gop, out_path, self)
                    self._stream_shot_worker = worker
                    self._attach_worker_cleanup("_stream_shot_worker", worker)
                    worker.finished_shot.connect(self._on_stream_screenshot_done)
                    worker.start()
                    return

        self._take_window_screenshot()

    def _take_window_screenshot(self) -> None:
        from capture_manager import capture_screenshot

        ok, info = capture_screenshot(
            CAPTURES_DIR, self._current_pid, exclude_hwnd=int(self.winId())
        )
        if ok:
            self._append_log(f"[Capture] Screenshot saved: {info}")
            self.home_health_lbl.setText(f"Saved screenshot: {Path(info).name}")
        else:
            self._append_log(f"[Capture] {info}")
            QMessageBox.information(self, "Screenshot", info)

    def _on_stream_screenshot_done(self, ok: bool, info: str) -> None:
        if self._shutting_down:
            return
        self.screenshot_btn.setEnabled(not self._is_airplay_audio_only())
        self.screenshot_btn.setText(" Screenshot")
        if ok:
            self._append_log(f"[Capture] Native stream screenshot saved (occlusion-free): {info}")
            self.home_health_lbl.setText(f"Saved native frame: {Path(info).name}")
        else:
            self._append_log(f"[Capture] {info} — falling back to window capture.")
            self._take_window_screenshot()

    def _save_instant_replay(self) -> None:
        if self._replay_worker and self._replay_worker.isRunning():
            return
        if self._ffmpeg_installing:
            return
        usb_worker = self._active_usb_direct_worker()
        if usb_worker is None:
            msg = "Save Replay (20s) is available while Silent USB Direct is running."
            self._append_log(f"[Replay] {msg}")
            QMessageBox.information(self, "Save Replay", msg)
            return

        if not self._ffmpeg_exe:
            from capture_manager import find_ffmpeg

            self._ffmpeg_exe = find_ffmpeg()

        if not self._ffmpeg_exe:
            self._pending_ffmpeg_action = "replay"
            self._ffmpeg_installing = True
            self.record_btn.setEnabled(False)
            self.replay_btn.setEnabled(False)
            self.replay_btn.setText(" Installing ffmpeg...")
            self._append_log("[Replay] ffmpeg not found. Installing Gyan.FFmpeg via winget...")
            worker = FfmpegInstallWorker(self)
            self._ffmpeg_worker = worker
            self._attach_worker_cleanup("_ffmpeg_worker", worker)
            worker.log_line.connect(self._append_log)
            worker.completed.connect(self._on_ffmpeg_ready)
            worker.start()
            return

        video_frames, audio_frames = usb_worker.snapshot_replay(20.0)
        if not video_frames:
            msg = "No video frames buffered yet — wait for the iPhone screen to appear."
            self._append_log(f"[Replay] {msg}")
            QMessageBox.information(self, "Save Replay", msg)
            return

        CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
        ts_str = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        out_path = CAPTURES_DIR / f"replay_{ts_str}.mp4"
        dur = max(0.0, video_frames[-1][0] - video_frames[0][0])
        self.replay_btn.setEnabled(False)
        self.replay_btn.setText(" Saving Replay...")
        self._append_log(
            f"[Replay] Remuxing last {dur:.1f}s ({len(video_frames)} HEVC frames, {len(audio_frames)} audio pkts)..."
        )
        worker = SaveReplayWorker(
            self._ffmpeg_exe, video_frames, audio_frames, out_path, self
        )
        self._replay_worker = worker
        self._attach_worker_cleanup("_replay_worker", worker)
        worker.finished_replay.connect(self._on_replay_saved)
        worker.finished.connect(self._update_replay_btn_state)
        worker.start()

    def _on_replay_saved(self, ok: bool, info: str) -> None:
        if self._shutting_down:
            return
        self.replay_btn.setText(" Save Replay (20s)")
        self._update_replay_btn_state()
        if ok:
            self._append_log(f"[Replay] Saved instant replay (zero-copy HEVC): {info}")
            self.home_health_lbl.setText(f"Saved replay: {Path(info).name}")
        else:
            self._append_log(f"[Replay] {info}")
            QMessageBox.warning(self, "Save Replay", info)

    def _take_usb_silent_snapshot(self) -> None:
        if self._usb_snap_worker and self._usb_snap_worker.isRunning():
            return
        self.usb_snap_btn.setEnabled(False)
        self.usb_snap_btn.setText(" Taking Snapshot...")
        self._append_log("[Capture] Taking USB Silent Snapshot (DVT)...")
        worker = UsbSilentSnapshotWorker(self)
        self._usb_snap_worker = worker
        self._attach_worker_cleanup("_usb_snap_worker", worker)
        worker.finished_snap.connect(self._on_usb_silent_snapshot_done)
        worker.start()

    def _on_usb_silent_snapshot_done(self, ok: bool, info: str) -> None:
        if self._shutting_down:
            return
        self.usb_snap_btn.setEnabled(True)
        self.usb_snap_btn.setText(" USB Snapshot")
        if ok:
            self._append_log(f"[Capture] USB Silent Snapshot saved: {info}")
            self.home_health_lbl.setText(f"Saved USB snapshot: {Path(info).name}")
        else:
            self._append_log(f"[Capture] {info}")
            QMessageBox.information(self, "USB Silent Snapshot", info)

    def _toggle_recording(self) -> None:
        if (self._record_start_worker and self._record_start_worker.isRunning()) or (
            self._record_stop_worker and self._record_stop_worker.isRunning()
        ):
            return
        if self._is_recording() or self._recording_ui_active:
            self._stop_recording()
            return
        if self._is_airplay_audio_only() or self._ffmpeg_installing:
            return
        if not self._ffmpeg_exe:
            from capture_manager import find_ffmpeg

            self._ffmpeg_exe = find_ffmpeg()

        if not self._ffmpeg_exe:
            self._pending_ffmpeg_action = "record"
            self._ffmpeg_installing = True
            self.record_btn.setEnabled(False)
            self.replay_btn.setEnabled(False)
            self.record_btn.setText(" Installing ffmpeg...")
            self._append_log("[Record] ffmpeg not found. Installing Gyan.FFmpeg via winget...")
            worker = FfmpegInstallWorker(self)
            self._ffmpeg_worker = worker
            self._attach_worker_cleanup("_ffmpeg_worker", worker)
            worker.log_line.connect(self._append_log)
            worker.completed.connect(self._on_ffmpeg_ready)
            worker.start()
            return

        self._start_recording()

    def _on_ffmpeg_ready(self, exe: Optional[Path]) -> None:
        if self._shutting_down:
            return
        self._ffmpeg_installing = False
        action = self._pending_ffmpeg_action
        self._pending_ffmpeg_action = "record"
        self.record_btn.setEnabled(not self._is_airplay_audio_only())
        self.record_btn.setText(" Record MP4")
        self.replay_btn.setText(" Save Replay (20s)")
        self._update_replay_btn_state()
        self._ffmpeg_exe = exe
        if not exe:
            msg = "Failed to auto-install ffmpeg via winget. Please install Gyan.FFmpeg manually."
            self._append_log(f"[Record] {msg}")
            QMessageBox.warning(self, "FFmpeg Unavailable", msg)
            return
        self._append_log(f"[Record] ffmpeg ready: {exe}")
        if action == "replay":
            self._save_instant_replay()
            return
        if self._is_airplay_audio_only():
            self._append_log("[Record] Skipped starting recording because Audio-Only mode is active.")
            return
        self._start_recording()

    def _start_recording(self) -> None:
        if not self._ffmpeg_exe:
            return
        if self._record_start_worker and self._record_start_worker.isRunning():
            return
        usb_worker = self._active_usb_direct_worker()
        if usb_worker is not None:
            ok, info = usb_worker.start_direct_recording(CAPTURES_DIR, self._ffmpeg_exe)
            if not ok:
                self._append_log(f"[Record] {info}")
                QMessageBox.information(self, "Record MP4", info)
                return
            self._begin_recording_ui(usb_worker.direct_recorder, info)
            return

        rec = self._ensure_recorder()
        self.record_btn.setEnabled(False)
        self.record_btn.setText(" Starting...")
        worker = RecordStartWorker(
            rec,
            self._ffmpeg_exe,
            self._current_pid,
            int(self.winId()),
            self,
        )
        self._record_start_worker = worker
        self._attach_worker_cleanup("_record_start_worker", worker)
        worker.log_line.connect(self._append_log)
        worker.completed.connect(self._on_record_start_done)
        worker.start()

    def _on_record_start_done(self, rec: Any, ok: bool, info: str) -> None:
        receiver_gone = (
            self._shutting_down
            or self._stopping_worker
            or not (self._worker and self._worker.isRunning())
        )
        if receiver_gone:
            if ok and rec is not None:
                if self._shutting_down:
                    rec.stop()
                else:
                    self.record_btn.setEnabled(False)
                    self.record_btn.setText(" Stopping...")
                    worker = RecordStopWorker(rec, self)
                    self._record_stop_worker = worker
                    self._attach_worker_cleanup("_record_stop_worker", worker)
                    worker.completed.connect(self._on_record_stop_done)
                    worker.start()
                    return
            if not self._shutting_down:
                self._reset_recording_ui()
            return
        if not ok:
            self._reset_recording_ui()
            self._append_log(f"[Record] {info}")
            QMessageBox.information(self, "Record MP4", info)
            return
        self.record_btn.setEnabled(True)
        self._begin_recording_ui(rec, info)

    def _begin_recording_ui(self, rec: Any, info: str) -> None:
        self._active_recorder = rec
        self._recording_ui_active = True
        self._record_seconds = 0
        self.capture_hint_lbl.setVisible(False)
        self.record_timer_lbl.set_state(
            "#F43F5E",
            "REC 00:00",
            text_color="#FDA4AF",
            border_color="rgba(244, 63, 94, 110)",
        )
        self.record_timer_lbl.setVisible(True)
        self._record_timer.start()

        self.record_btn.setText(" Stop Recording")
        self.record_btn.setIcon(_make_vector_icon("record", "#FDA4AF"))
        self.record_btn.setObjectName("RecordActive")
        self.record_btn.style().unpolish(self.record_btn)
        self.record_btn.style().polish(self.record_btn)
        self._append_log(f"[Record] Started: {info}")

    def _reset_recording_ui(self) -> None:
        self._recording_ui_active = False
        self._record_timer.stop()
        self.record_timer_lbl.setVisible(False)
        self.capture_hint_lbl.setVisible(True)
        self.record_btn.setText(" Record MP4")
        self.record_btn.setIcon(_make_vector_icon("record", "#F43F5E"))
        self.record_btn.setObjectName("")
        self.record_btn.setEnabled(not self._is_airplay_audio_only() and not self._ffmpeg_installing)
        self.record_btn.style().unpolish(self.record_btn)
        self.record_btn.style().polish(self.record_btn)

    def _report_recording_result(self, out_path: Optional[Path], err: str) -> None:
        if out_path:
            self._append_log(f"[Record] Saved MP4: {out_path}")
            self.home_health_lbl.setText(f"Saved recording: {out_path.name}")
        else:
            detail = f": {err}" if err else " (empty or aborted output)."
            self._append_log(f"[Record] Recording failed{detail}")
            self.home_health_lbl.setText("Recording failed")

    def _handle_unexpected_recording_exit(self) -> None:
        self._record_timer.stop()
        self._recording_ui_active = False
        rec = self._active_recorder
        self._active_recorder = None
        if rec is None:
            self._reset_recording_ui()
            return
        self.record_timer_lbl.setVisible(False)
        self.capture_hint_lbl.setVisible(True)
        self.record_btn.setEnabled(False)
        self.record_btn.setText(" Finalizing...")
        worker = RecordStopWorker(rec, self)
        self._record_stop_worker = worker
        self._attach_worker_cleanup("_record_stop_worker", worker)
        worker.completed.connect(self._on_unexpected_record_stop_done)
        worker.start()

    def _on_unexpected_record_stop_done(self, out_path: Optional[Path], err: str) -> None:
        if self._shutting_down:
            return
        self._reset_recording_ui()
        msg = f"[Record] Recording stopped unexpectedly: {err}" if err else "[Record] Recording stopped unexpectedly."
        self._append_log(msg)
        if out_path:
            self._append_log(f"[Record] Saved partial MP4: {out_path}")
        self.home_health_lbl.setText("Recording stopped unexpectedly")

    def _stop_recording(self, sync: bool = False) -> None:
        if not sync and self._record_stop_worker and self._record_stop_worker.isRunning():
            return
        if sync and self._record_stop_worker and self._record_stop_worker.isRunning():
            self._record_stop_worker.wait(10000)

        self._record_timer.stop()
        self._recording_ui_active = False
        rec = self._active_recorder
        self._active_recorder = None
        if rec is None:
            self._reset_recording_ui()
            return
        if sync:
            out_path = rec.stop()
            err = rec.last_error if out_path is None else ""
            self._reset_recording_ui()
            self._report_recording_result(out_path, err)
            return

        self.record_timer_lbl.setVisible(False)
        self.capture_hint_lbl.setVisible(True)
        self.record_btn.setEnabled(False)
        self.record_btn.setText(" Stopping...")
        worker = RecordStopWorker(rec, self)
        self._record_stop_worker = worker
        self._attach_worker_cleanup("_record_stop_worker", worker)
        worker.completed.connect(self._on_record_stop_done)
        worker.start()

    def _on_record_stop_done(self, out_path: Optional[Path], err: str) -> None:
        if self._shutting_down:
            return
        self._reset_recording_ui()
        self._report_recording_result(out_path, err)

    def _tick_record_timer(self) -> None:
        if not self._is_recording():
            self._handle_unexpected_recording_exit()
            return
        self._record_seconds += 1
        mins, secs = divmod(self._record_seconds, 60)
        self.record_timer_lbl.setText(f"REC {mins:02d}:{secs:02d}")

    def _open_captures_folder(self) -> None:
        CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(CAPTURES_DIR))

    # ── Clean Shutdown ────────────────────────────────────────────────────────

    def _release_single_instance_mutex(self) -> None:
        cb = self._release_mutex_cb
        self._release_mutex_cb = None
        if cb:
            try:
                cb()
            except Exception:
                pass

    def shutdown_all(self) -> None:
        """Terminate all child ffmpeg, uxplay, and USB Direct workers cleanly and release lock."""
        if self._shutting_down:
            return
        self._shutting_down = True
        self._now_playing_timer.stop()
        self._record_timer.stop()
        self._usb_poll_timer.stop()
        self._log_flush_timer.stop()
        self._pending_log_lines.clear()
        self._uninstall_foreground_hook()
        self._fullscreen_mgr.clear()
        if self._ipc_server:
            try:
                self._ipc_server.close()
            except Exception:
                pass
            self._ipc_server = None
        if self._ble_beacon is not None:
            self._ble_beacon.stop()
        if self._mdns_booster is not None:
            self._mdns_booster.stop()
        if self._fs_watcher is not None:
            if self._fs_watcher.directories():
                self._fs_watcher.removePaths(self._fs_watcher.directories())
            if self._fs_watcher.files():
                self._fs_watcher.removePaths(self._fs_watcher.files())
        if self._is_recording() or self._recording_ui_active:
            self._stop_recording(sync=False)
        if self._worker is not None:
            try:
                self._worker.blockSignals(True)
                if self._worker.isRunning():
                    self._worker.request_stop()
                    if not self._worker.wait(3000):
                        self._has_hanging_aux = True
            except RuntimeError:
                pass
        if self.tray is not None:
            self.tray.hide()
        self._release_single_instance_mutex()
        try:
            if self._usb_snap_worker and self._usb_snap_worker.isRunning():
                self._usb_snap_worker.cancel_process()
        except RuntimeError:
            pass
        # Give MP4 finalization & record-start probe workers extra time so no ffmpeg child is orphaned.
        for remux_aux in (self._record_stop_worker, self._replay_worker, self._record_start_worker):
            if remux_aux is None:
                continue
            try:
                remux_aux.blockSignals(True)
                remux_aux.requestInterruption()
                if remux_aux.isRunning() and not remux_aux.wait(10000):
                    cancel_fn = getattr(remux_aux, "cancel_remux", None)
                    if callable(cancel_fn):
                        cancel_fn()
                    if not remux_aux.wait(1500):
                        self._has_hanging_aux = True
            except RuntimeError:
                pass
        for aux in (
            self._bootstrap_worker,
            self._diag_worker,
            self._doctor_worker,
            self._ffmpeg_worker,
            self._usb_action_worker,
            self._usb_snap_worker,
            self._usb_link_poll_worker,
            self._stream_shot_worker,
        ):
            if aux is None:
                continue
            try:
                aux.blockSignals(True)
                aux.requestInterruption()
                if aux.isRunning():
                    if not aux.wait(2500):
                        self._has_hanging_aux = True
            except RuntimeError:
                pass

    def _quit_app(self) -> None:
        self.shutdown_all()
        self.close()
        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.quit()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.shutdown_all()
        event.accept()
        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.quit()


def _acquire_single_instance_mutex() -> Optional[int]:
    """Ensure only one receiver GUI runs at a time to prevent Bonjour collisions."""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.CreateMutexW(None, False, "Local\\PCAirPlayStudio_SingleInstance")
        if handle and ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return None
        return int(handle) if handle else 0
    except Exception:
        return 0


def _notify_existing_instance(command: str = "SHOW") -> bool:
    """Ask an already-running instance via local IPC to show itself (or quit)."""
    try:
        sock = QLocalSocket()
        sock.connectToServer(IPC_SERVER_NAME)
        if not sock.waitForConnected(400):
            return False
        sock.write(command.encode("utf-8"))
        sock.flush()
        sock.waitForBytesWritten(300)
        sock.disconnectFromServer()
        return True
    except Exception:
        return False


def _bring_existing_window_win32() -> bool:
    """Fallback Win32 lookup to bring an existing PC AirPlay Studio window to the front."""
    try:
        user32 = get_user32()
        hwnd = user32.FindWindowW(None, "PC AirPlay Studio")
        if hwnd:
            user32.ShowWindow(hwnd, 5)  # SW_SHOW
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            return True
    except Exception:
        pass
    return False


def main() -> int:
    migrate_legacy_runtime_files()
    CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
    app = QApplication(sys.argv)
    app.setApplicationName("PC AirPlay Studio")
    app.setQuitOnLastWindowClosed(False)

    smoke_test = "--smoke-test" in sys.argv
    mutex_box: list[int] = [0]

    def release_mutex() -> None:
        handle = mutex_box[0]
        mutex_box[0] = 0
        if handle:
            try:
                k32 = ctypes.WinDLL("kernel32")
                k32.CloseHandle.argtypes = [wintypes.HANDLE]
                k32.CloseHandle.restype = wintypes.BOOL
                k32.CloseHandle(wintypes.HANDLE(handle))
            except Exception:
                pass

    if not smoke_test:
        mutex_handle = _acquire_single_instance_mutex()
        if mutex_handle is None:
            # If the app is already running (even hidden in the tray), bring it to the front!
            if _notify_existing_instance("SHOW"):
                return 0
            # Otherwise it may have just been closing — retry briefly before giving up.
            for _ in range(5):
                time.sleep(0.2)
                mutex_handle = _acquire_single_instance_mutex()
                if mutex_handle is not None:
                    break
            if mutex_handle is None:
                if _bring_existing_window_win32():
                    return 0
                QMessageBox.information(
                    None,
                    "PC AirPlay Studio Already Running",
                    "PC AirPlay Studio is already running in the background (check your system tray).",
                )
                return 0
        mutex_box[0] = mutex_handle

    window = AirPlayReceiverWindow(release_mutex_cb=release_mutex, enable_ipc=not smoke_test)
    app.aboutToQuit.connect(window.shutdown_all)

    if smoke_test:
        QTimer.singleShot(1500, window._quit_app)

    window.show()
    rc = app.exec()
    window.shutdown_all()
    has_hanging = window._has_hanging_aux
    if not has_hanging:
        del window
    release_mutex()
    if has_hanging:
        os._exit(rc)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
