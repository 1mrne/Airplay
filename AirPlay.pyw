"""Console-free Windows (.pyw) launcher for PC AirPlay Studio with crash logging."""

from __future__ import annotations

from datetime import datetime
import io
import os
from pathlib import Path
import sys
import threading
import traceback
from typing import Optional

_MAX_LOG_BYTES = 500 * 1024  # ~500 KB
_LOG_LOCK = threading.Lock()
_QT_HANDLER_REF = None


def _rotate_if_oversized(log_path: Path) -> None:
    try:
        if log_path.is_file() and log_path.stat().st_size > _MAX_LOG_BYTES:
            backup = log_path.with_suffix(".log.1")
            try:
                os.replace(log_path, backup)
            except OSError:
                log_path.write_text("", encoding="utf-8")
    except OSError:
        pass


def _append_raw(log_path: Path, text: str) -> None:
    if not text:
        return
    with _LOG_LOCK:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            _rotate_if_oversized(log_path)
            with log_path.open("a", encoding="utf-8", errors="replace") as f:
                f.write(text)
                f.flush()
        except OSError:
            pass


def _write_crash(log_path: Path, header: str, body: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    entry = f"\n=== [{ts}] {header} ===\n{body.rstrip()}\n"
    _append_raw(log_path, entry)


class _LazyCrashBuffer:
    """Binary buffer shim for _LazyCrashStream so libraries writing to .buffer don't raise."""

    def __init__(self, log_path: Path) -> None:
        self._log_path = log_path

    def write(self, data: bytes) -> int:
        if not data:
            return 0
        _append_raw(self._log_path, bytes(data).decode("utf-8", errors="replace"))
        return len(data)

    def flush(self) -> None:
        pass


class _LazyCrashStream:
    """File-like stream for pythonw.exe that only touches disk when output is actually written."""

    closed = False
    encoding = "utf-8"

    def __init__(self, log_path: Path) -> None:
        self._log_path = log_path
        self.buffer = _LazyCrashBuffer(log_path)

    def write(self, data: str) -> int:
        if not data:
            return 0
        _append_raw(self._log_path, data)
        return len(data)

    def writelines(self, lines) -> None:
        chunk = "".join(lines)
        if chunk:
            _append_raw(self._log_path, chunk)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def fileno(self) -> int:
        raise io.UnsupportedOperation("fileno")

    def close(self) -> None:
        self.closed = True


def _install_exception_hooks(log_path: Path) -> None:
    orig_sys_hook = sys.excepthook

    def _sys_excepthook(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            orig_sys_hook(exc_type, exc_value, exc_tb)
            return
        tb_txt = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        _write_crash(log_path, "Unhandled Exception", tb_txt)
        if not isinstance(sys.stderr, _LazyCrashStream):
            try:
                orig_sys_hook(exc_type, exc_value, exc_tb)
            except Exception:
                pass

    sys.excepthook = _sys_excepthook

    orig_thread_hook = getattr(threading, "excepthook", None)

    def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        tname = getattr(args.thread, "name", "unknown")
        tb_txt = "".join(
            traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)
        )
        _write_crash(log_path, f"Unhandled Thread Exception ({tname})", tb_txt)
        if orig_thread_hook is not None and not isinstance(sys.stderr, _LazyCrashStream):
            try:
                orig_thread_hook(args)
            except Exception:
                pass

    threading.excepthook = _thread_excepthook


def _install_qt_message_handler(log_path: Path) -> None:
    global _QT_HANDLER_REF
    try:
        from PySide6.QtCore import QtMsgType, qInstallMessageHandler
    except Exception:
        return

    def _qt_handler(mode, context, message: str) -> None:
        if mode in (QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
            level = "Qt Fatal" if mode == QtMsgType.QtFatalMsg else "Qt Critical"
            loc = ""
            if context is not None and getattr(context, "file", None):
                func = getattr(context, "function", "") or ""
                loc = f" ({context.file}:{context.line} {func})".rstrip()
            _write_crash(log_path, f"{level}{loc}", str(message))

    _QT_HANDLER_REF = _qt_handler
    qInstallMessageHandler(_qt_handler)


def _bootstrap_runtime() -> Path:
    project_dir = Path(__file__).resolve().parent
    project_str = str(project_dir)
    if project_str not in sys.path:
        sys.path.insert(0, project_str)
    try:
        os.chdir(project_dir)
    except OSError:
        pass

    log_path = project_dir / "logs" / "airplay_crash.log"
    if sys.stdout is None:
        sys.stdout = _LazyCrashStream(log_path)
    if sys.stderr is None:
        sys.stderr = _LazyCrashStream(log_path)

    _install_exception_hooks(log_path)
    return log_path


def _run() -> int:
    log_path: Optional[Path] = None
    try:
        log_path = _bootstrap_runtime()
        import app

        _install_qt_message_handler(log_path)
        return int(app.main())
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 0
    except KeyboardInterrupt:
        return 0
    except BaseException:
        if log_path is not None:
            _write_crash(log_path, "Startup / Runtime Crash", traceback.format_exc())
        return 1


if __name__ == "__main__":
    raise SystemExit(_run())
