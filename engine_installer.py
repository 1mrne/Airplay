"""Engine and Bonjour/mDNS installation & verification helpers."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import hashlib
import importlib.util
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlparse
import winreg
import zipfile
from pathlib import Path
from typing import Callable, Optional

from win32_helpers import get_user_data_dir, run_elevated

GITHUB_RELEASES_API = "https://api.github.com/repos/leapbtw/uxplay-windows/releases"
BONJOUR_MSI_FALLBACK_URL = (
    "https://github.com/leapbtw/uxplay-windows/releases/download/1.72-1/Bonjour64.msi"
)
INNOUNP_ZIP_URL = (
    "https://raw.githubusercontent.com/jrathlev/InnoUnpacker-Windows-GUI/"
    "07ee3b1a05a26fa27a0efe110fe78dfa72c06c71/innounp-2/bin/innounp-270.zip"
)
INNOUNP_ZIP_SHA256 = "d5514cac741f12ca94f642eacd30d514d820dce016e4d016325413df472c34ea"
UXPLAY_172_INSTALLER_SHA256 = "cb45de36d960b27d60dfe16a2a45489bd287d4335d37967f109d8cc4b5372986"
_ALLOWED_DOWNLOAD_HOSTS = {
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "raw.githubusercontent.com",
}

_APPLE_USB_ID_RE = re.compile(
    r"^USB\\VID_05AC&PID_([0-9A-F]{4})\\([^\\]+)$",
    re.IGNORECASE,
)


def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_uxplay_executable(base_dir: Path) -> Optional[Path]:
    """Locate uxplay.exe (preferred CLI engine) or uxplay-windows.exe under ./bin/uxplay/."""
    bin_root = base_dir / "bin" / "uxplay"
    candidates = [
        bin_root / "bin" / "uxplay.exe",
        bin_root / "uxplay.exe",
        bin_root / "uxplay-windows.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate

    if bin_root.is_dir():
        for exe_name in ("uxplay.exe", "uxplay-windows.exe"):
            for found in bin_root.rglob(exe_name):
                if found.is_file():
                    return found
    return None


def find_winget_installed_uxplay() -> Optional[Path]:
    """Locate uxplay.exe / uxplay-windows.exe if installed via winget."""
    roots = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "uxplay-windows",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "uxplay-windows",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "uxplay-windows",
    ]
    for root in roots:
        if not root.is_dir():
            continue
        for exe_name in ("uxplay.exe", "uxplay-windows.exe"):
            for found in root.rglob(exe_name):
                if found.is_file():
                    return found
    return None


_PLUGIN_STAMP_CACHE: dict[str, tuple[int, str]] = {}


def build_uxplay_env(exe_path: Path) -> dict[str, str]:
    """Build environment variables so uxplay.exe finds its bundled GStreamer plugins and DLLs."""
    env = os.environ.copy()
    exe_dir = exe_path.parent
    # Handle either ./bin/uxplay/bin/uxplay.exe or ./bin/uxplay/uxplay.exe
    root_dir = exe_dir.parent if exe_dir.name.lower() == "bin" else exe_dir
    plugin_dir = root_dir / "lib" / "gstreamer-1.0"

    path_parts = [str(exe_dir)]
    if root_dir != exe_dir:
        path_parts.append(str(root_dir))
    if env.get("PATH"):
        path_parts.append(env["PATH"])
    env["PATH"] = os.pathsep.join(path_parts)

    if plugin_dir.is_dir():
        plugin_str = str(plugin_dir)
        env["GST_PLUGIN_PATH"] = plugin_str
        env["GST_PLUGIN_PATH_1_0"] = plugin_str
        env["GST_PLUGIN_SYSTEM_PATH"] = plugin_str
        env["GST_PLUGIN_SYSTEM_PATH_1_0"] = plugin_str

    registry_path = root_dir / "gst-registry.bin"
    stamp_path = root_dir / "gst-registry.path"
    if plugin_dir.is_dir():
        resolved_plugin = str(plugin_dir.resolve())
        try:
            dir_mtime_ns = plugin_dir.stat().st_mtime_ns
        except OSError:
            dir_mtime_ns = -1
        cached = _PLUGIN_STAMP_CACHE.get(resolved_plugin)
        if cached is not None and cached[0] == dir_mtime_ns and dir_mtime_ns >= 0:
            plugin_stamp = cached[1]
        else:
            dll_count = 0
            max_mtime_ns = 0
            try:
                with os.scandir(plugin_dir) as it:
                    for entry in it:
                        if entry.name.lower().endswith(".dll") and entry.is_file():
                            dll_count += 1
                            try:
                                max_mtime_ns = max(max_mtime_ns, entry.stat().st_mtime_ns)
                            except OSError:
                                pass
            except OSError:
                pass
            plugin_stamp = f"{resolved_plugin}|{dll_count}|{max_mtime_ns}"
            if dir_mtime_ns >= 0:
                _PLUGIN_STAMP_CACHE[resolved_plugin] = (dir_mtime_ns, plugin_stamp)
    else:
        plugin_stamp = str(root_dir.resolve())
    env["GST_REGISTRY"] = str(registry_path)
    env["GST_REGISTRY_1_0"] = str(registry_path)

    stamp_ok = False
    if stamp_path.is_file():
        try:
            stamp_ok = stamp_path.read_text(encoding="utf-8").strip() == plugin_stamp
        except OSError:
            stamp_ok = False

    if stamp_ok and registry_path.is_file() and registry_path.stat().st_size > 10000:
        env["GST_REGISTRY_UPDATE"] = "no"
    else:
        env["GST_REGISTRY_UPDATE"] = "yes"
        if registry_path.is_file():
            try:
                registry_path.unlink()
            except OSError:
                pass
        try:
            stamp_path.write_text(plugin_stamp, encoding="utf-8")
        except OSError:
            pass

    return env


def verify_uxplay_binary(exe_path: Path) -> tuple[bool, str]:
    """Run `uxplay.exe -v` to confirm zero missing DLLs and valid CLI execution."""
    if not exe_path.is_file():
        return False, f"Executable not found: {exe_path}"
    if exe_path.name.lower() == "uxplay-windows.exe":
        return False, f"GUI wrapper {exe_path.name} does not support UxPlay CLI flags; require uxplay.exe"

    try:
        proc = subprocess.run(
            [str(exe_path), "-v"],
            env=build_uxplay_env(exe_path),
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=_no_window_flags(),
        )
        output = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode == 0 and output:
            return True, output
        return False, f"Exit code {proc.returncode}: {output or 'no output'}"
    except Exception as exc:
        return False, str(exc)


def _validate_download_url(url: str) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or host not in _ALLOWED_DOWNLOAD_HOSTS:
        raise ValueError(f"Blocked untrusted download URL: {url}")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 256)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _verify_authenticode_signature(
    path: Path, required_subject_substr: Optional[str] = None
) -> tuple[bool, str]:
    """Verify Windows Authenticode signature and optional signer subject substring."""
    if not path.is_file():
        return False, f"File not found: {path}"
    b64_path = base64.b64encode(str(path).encode("utf-8")).decode("ascii")
    ps_cmd = (
        f"$p = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{b64_path}')); "
        "$sig = Get-AuthenticodeSignature -LiteralPath $p; "
        "$subj = if ($sig.SignerCertificate) { $sig.SignerCertificate.Subject } else { '' }; "
        "Write-Output ($sig.Status.ToString() + '|' + $subj)"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=_no_window_flags(),
        )
        out = (res.stdout or "").strip().splitlines()
        line = out[-1] if out else ""
        status, _, subject = line.partition("|")
        status_clean = status.strip()
        subject_clean = subject.strip()
        if status_clean != "Valid":
            return False, f"Signature status '{status_clean or 'unknown'}' for {path.name}"
        if required_subject_substr and required_subject_substr.lower() not in subject_clean.lower():
            return False, f"Unexpected signer '{subject_clean}' for {path.name}"
        return True, subject_clean
    except Exception as exc:
        return False, f"Signature check failed: {exc}"


def _download_file(
    url: str,
    dest: Path,
    log_cb: Optional[Callable[[str], None]] = None,
    expected_sha256: Optional[str] = None,
    *,
    require_sha256: bool = True,
) -> None:
    import requests

    _validate_download_url(url)
    if require_sha256 and not (expected_sha256 and expected_sha256.strip()):
        raise RuntimeError(f"Refusing unverified download (missing SHA-256 digest): {url}")
    if log_cb:
        log_cb(f"Downloading {url} ...")
    with requests.get(url, stream=True, timeout=60) as resp:
        resp.raise_for_status()
        if resp.url:
            _validate_download_url(resp.url)
        with dest.open("wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 256):
                if chunk:
                    f.write(chunk)

    if expected_sha256:
        expected = expected_sha256.strip().lower()
        if expected.startswith("sha256:"):
            expected = expected[len("sha256:") :]
        actual = _sha256_file(dest)
        if actual != expected:
            dest.unlink(missing_ok=True)
            raise RuntimeError(
                f"SHA-256 verification failed for {dest.name} (expected {expected}, got {actual})"
            )


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    """Safely extract a zip archive while rejecting path-traversal entries."""
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            target = (dest_resolved / info.filename).resolve()
            if not target.is_relative_to(dest_resolved):
                raise RuntimeError(f"Blocked unsafe zip entry: {info.filename}")
        zf.extractall(dest_resolved)


def _extract_172_installer(
    installer_url: str,
    target_dir: Path,
    log_cb: Optional[Callable[[str], None]] = None,
    expected_sha256: Optional[str] = None,
) -> Optional[Path]:
    """Download leapbtw/uxplay-windows 1.72.1-3 installer and extract uxplay.exe cleanly via innounp."""
    with tempfile.TemporaryDirectory(prefix="uxplay_dl_") as tmp:
        tmp_path = Path(tmp)
        innounp_zip = tmp_path / "innounp.zip"
        innounp_dir = tmp_path / "innounp"
        installer_exe = tmp_path / "uxplay-setup.exe"
        extracted_dir = tmp_path / "extracted"

        _download_file(
            INNOUNP_ZIP_URL,
            innounp_zip,
            log_cb,
            expected_sha256=INNOUNP_ZIP_SHA256,
        )
        innounp_dir.mkdir(parents=True, exist_ok=True)
        _safe_extract_zip(innounp_zip, innounp_dir)

        innounp_exe = next(innounp_dir.rglob("innounp.exe"), None)
        if not innounp_exe:
            return None

        _download_file(installer_url, installer_exe, log_cb, expected_sha256=expected_sha256)
        if log_cb:
            log_cb("Extracting precompiled uxplay.exe and GStreamer runtime...")
        res = subprocess.run(
            [str(innounp_exe), "-x", "-q", f"-d{extracted_dir}", str(installer_exe)],
            capture_output=True,
            text=True,
            timeout=120,
            creationflags=_no_window_flags(),
        )
        if res.returncode != 0:
            if log_cb:
                log_cb(f"innounp extraction failed: {res.stderr or res.stdout}")
            return None

        ux_exe = next(extracted_dir.rglob("uxplay.exe"), None)
        if not ux_exe:
            return None

        # Copy _internal/bin and _internal/lib into ./bin/uxplay/
        internal_root = ux_exe.parent.parent
        target_dir.mkdir(parents=True, exist_ok=True)
        for sub in ("bin", "lib"):
            src_sub = internal_root / sub
            if src_sub.is_dir():
                shutil.copytree(src_sub, target_dir / sub, dirs_exist_ok=True)
        icon_src = internal_root / "icon.ico"
        if icon_src.is_file():
            shutil.copy2(icon_src, target_dir / "icon.ico")

        return find_uxplay_executable(target_dir.parent.parent)


def _write_engine_verified_marker(base_dir: Path, exe_path: Path, info: str) -> None:
    if exe_path.name.lower() != "uxplay.exe":
        return
    marker = base_dir / "bin" / "uxplay" / ".engine_verified"
    try:
        expected_sig = f"{exe_path.resolve()}|{exe_path.stat().st_mtime_ns}"
        marker.write_text(f"{expected_sig}\n{info}", encoding="utf-8")
    except Exception:
        pass


def ensure_uxplay_engine(
    base_dir: Path,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Optional[Path]:
    """Ensure precompiled x64 UxPlay engine is present under ./bin/uxplay/ (fast cached check)."""
    existing = find_uxplay_executable(base_dir)
    if existing and existing.name.lower() == "uxplay.exe":
        marker = base_dir / "bin" / "uxplay" / ".engine_verified"
        try:
            expected_sig = f"{existing.resolve()}|{existing.stat().st_mtime_ns}"
        except OSError:
            expected_sig = str(existing.resolve())
        if marker.is_file():
            try:
                first_line = marker.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            except Exception:
                first_line = ""
            if first_line == expected_sig:
                if log_cb:
                    log_cb(f"Engine ready: {existing}")
                return existing
        ok, info = verify_uxplay_binary(existing)
        if ok:
            try:
                marker.write_text(f"{expected_sig}\n{info}", encoding="utf-8")
            except Exception:
                pass
            if log_cb:
                log_cb(f"Engine verified: {info} ({existing})")
            return existing

    target_dir = base_dir / "bin" / "uxplay"
    target_dir.mkdir(parents=True, exist_ok=True)

    # 1. Query GitHub Releases API for leapbtw/uxplay-windows
    try:
        import requests

        if log_cb:
            log_cb("Querying GitHub Releases API for leapbtw/uxplay-windows...")
        resp = requests.get(GITHUB_RELEASES_API, timeout=20)
        resp.raise_for_status()
        releases = resp.json()

        # Prefer release containing CLI uxplay.exe (1.72.1-3) for full CLI + stdout pipeline support
        cli_installer_url = None
        cli_installer_digest = None
        latest_zip_url = None
        latest_zip_digest = None
        for rel in releases:
            for asset in rel.get("assets", []):
                name = asset.get("name", "")
                url = asset.get("browser_download_url", "")
                digest = asset.get("digest") or None
                if name == "uxplay-windows-installer-v1.72.1-3.exe" and not cli_installer_url:
                    cli_installer_url = url
                    cli_installer_digest = digest
                if name == "uxplay-windows.zip" and not latest_zip_url:
                    latest_zip_url = url
                    latest_zip_digest = digest

        if cli_installer_url:
            extracted = _extract_172_installer(
                cli_installer_url,
                target_dir,
                log_cb,
                expected_sha256=cli_installer_digest or UXPLAY_172_INSTALLER_SHA256,
            )
            if extracted:
                ok, info = verify_uxplay_binary(extracted)
                if ok:
                    _write_engine_verified_marker(base_dir, extracted, info)
                    if log_cb:
                        log_cb(f"Engine ready: {info}")
                    return extracted

        if latest_zip_url:
            if not latest_zip_digest:
                if log_cb:
                    log_cb("Skipping uxplay-windows.zip: GitHub release asset missing SHA-256 digest.")
            else:
                with tempfile.TemporaryDirectory(prefix="uxplay_zip_") as tmp:
                    zip_path = Path(tmp) / "uxplay-windows.zip"
                    _download_file(latest_zip_url, zip_path, log_cb, expected_sha256=latest_zip_digest)
                    _safe_extract_zip(zip_path, target_dir)
                found = find_uxplay_executable(base_dir)
                if found:
                    ok, info = verify_uxplay_binary(found)
                    if ok:
                        _write_engine_verified_marker(base_dir, found, info)
                        if log_cb:
                            log_cb(f"Engine ready: {info}")
                        return found
    except Exception as exc:
        if log_cb:
            log_cb(f"GitHub Releases download failed: {exc}")

    # 2. Fallback: winget install -e --id leapbtw.uxplay
    if log_cb:
        log_cb("Attempting fallback installation via winget (leapbtw.uxplay)...")
    try:
        subprocess.run(
            [
                "winget",
                "install",
                "-e",
                "--id",
                "leapbtw.uxplay",
                "--accept-package-agreements",
                "--accept-source-agreements",
            ],
            capture_output=True,
            text=True,
            timeout=180,
            creationflags=_no_window_flags(),
        )
        installed = find_winget_installed_uxplay()
        if installed:
            return installed
    except Exception as exc:
        if log_cb:
            log_cb(f"winget fallback failed: {exc}")

    return find_uxplay_executable(base_dir)


class _SERVICE_STATUS(ctypes.Structure):
    _fields_ = [
        ("dwServiceType", ctypes.c_uint32),
        ("dwCurrentState", ctypes.c_uint32),
        ("dwControlsAccepted", ctypes.c_uint32),
        ("dwWin32ExitCode", ctypes.c_uint32),
        ("dwServiceSpecificExitCode", ctypes.c_uint32),
        ("dwCheckPoint", ctypes.c_uint32),
        ("dwWaitHint", ctypes.c_uint32),
    ]


def _query_bonjour_scm() -> tuple[Optional[str], str]:
    """Return (service_name, status) via isolated Win32 SCM (<1ms, zero subprocess)."""
    try:
        advapi = ctypes.WinDLL("advapi32")
        advapi.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
        advapi.OpenSCManagerW.restype = ctypes.c_void_p
        advapi.OpenServiceW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.DWORD]
        advapi.OpenServiceW.restype = ctypes.c_void_p
        advapi.QueryServiceStatus.argtypes = [ctypes.c_void_p, ctypes.POINTER(_SERVICE_STATUS)]
        advapi.QueryServiceStatus.restype = wintypes.BOOL
        advapi.CloseServiceHandle.argtypes = [ctypes.c_void_p]
        advapi.CloseServiceHandle.restype = wintypes.BOOL
        scm = advapi.OpenSCManagerW(None, None, 0x0001)  # SC_MANAGER_CONNECT
        if scm:
            try:
                for svc_name in ("Bonjour Service", "mDNSResponder"):
                    svc = advapi.OpenServiceW(scm, svc_name, 0x0004)  # SERVICE_QUERY_STATUS
                    if not svc:
                        continue
                    try:
                        st = _SERVICE_STATUS()
                        if advapi.QueryServiceStatus(svc, ctypes.byref(st)):
                            return svc_name, ("Running" if st.dwCurrentState == 4 else "Stopped")
                    finally:
                        advapi.CloseServiceHandle(svc)
                return None, "Not Installed"
            finally:
                advapi.CloseServiceHandle(scm)
    except Exception:
        pass

    for svc_name in ("Bonjour Service", "mDNSResponder"):
        try:
            res = subprocess.run(
                ["sc", "query", svc_name],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=_no_window_flags(),
            )
            out = res.stdout or ""
            if "RUNNING" in out:
                return svc_name, "Running"
            if "STOPPED" in out or "START_PENDING" in out or "PAUSED" in out:
                return svc_name, "Stopped"
        except Exception:
            continue
    return None, "Not Installed"


def get_bonjour_service_name() -> Optional[str]:
    """Return the installed Bonjour service name ('Bonjour Service' or 'mDNSResponder')."""
    return _query_bonjour_scm()[0]


def get_bonjour_service_status() -> str:
    """Return 'Running', 'Stopped', or 'Not Installed' via direct Win32 SCM (<1ms, zero subprocess)."""
    return _query_bonjour_scm()[1]


def install_bonjour_if_missing(log_cb: Optional[Callable[[str], None]] = None) -> bool:
    """Install Bonjour Print Services via winget or official MSI if absent."""
    svc_name, status = _query_bonjour_scm()
    if status == "Running":
        return True

    if status == "Stopped":
        target_svc = svc_name or "Bonjour Service"
        if log_cb:
            log_cb(f"{target_svc} is installed but stopped; attempting to start...")
        try:
            res = subprocess.run(
                ["sc", "start", target_svc],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=_no_window_flags(),
            )
            if res.returncode != 0:
                launched, _rc, _to = run_elevated(
                    "sc.exe", f'start "{target_svc}"', timeout_ms=15_000, n_show=0
                )
                if not launched and log_cb:
                    log_cb(f"Elevated start for '{target_svc}' was cancelled or failed to launch.")
            for _ in range(20):
                if get_bonjour_service_status() == "Running":
                    return True
                time.sleep(0.25)
        except Exception as exc:
            if log_cb:
                log_cb(f"Failed to start '{target_svc}': {exc}")
        if log_cb:
            log_cb(f"'{target_svc}' is installed but could not be started; skipping reinstallation.")
        return False

    if log_cb:
        log_cb("Bonjour Service not active. Installing Apple.Bonjour via winget...")
    try:
        res = subprocess.run(
            [
                "winget",
                "install",
                "-e",
                "--id",
                "Apple.Bonjour",
                "--accept-package-agreements",
                "--accept-source-agreements",
            ],
            capture_output=True,
            text=True,
            timeout=180,
            creationflags=_no_window_flags(),
        )
        if res.returncode == 0 and get_bonjour_service_status() == "Running":
            return True
    except Exception as exc:
        if log_cb:
            log_cb(f"winget Apple.Bonjour failed: {exc}")

    # Fallback: download Bonjour64.msi, verify Apple Authenticode signature, and wait for elevated msiexec
    try:
        with tempfile.TemporaryDirectory(prefix="bonjour_") as tmp:
            msi_path = Path(tmp) / "Bonjour64.msi"
            _download_file(BONJOUR_MSI_FALLBACK_URL, msi_path, log_cb, require_sha256=False)
            sig_ok, sig_info = _verify_authenticode_signature(msi_path, "Apple Inc.")
            if not sig_ok:
                if log_cb:
                    log_cb(f"Aborted Bonjour MSI execution: {sig_info}")
                return False
            launched, _rc, timed_out = run_elevated(
                "msiexec.exe",
                f'/i "{msi_path}" /passive /norestart',
                timeout_ms=180_000,
                n_show=1,
            )
            if not launched and log_cb:
                log_cb("Bonjour MSI elevation was cancelled or failed to launch.")
            elif timed_out and log_cb:
                log_cb("Bonjour MSI installation timed out.")
    except Exception as exc:
        if log_cb:
            log_cb(f"Bonjour MSI fallback failed: {exc}")

    return get_bonjour_service_status() == "Running"


# ── Silent USB Direct (CoreDevice DisplayService + Legacy Cleanup) Helpers ────


def detect_apple_usb_devices() -> list[dict[str, str]]:
    """Fast (~1-3ms) passive Win32 PnP detection of plugged-in Apple USB iOS devices (VID 0x05AC)."""
    devices: list[dict[str, str]] = []
    seen_serials: set[str] = set()
    try:
        cfg = ctypes.WinDLL("cfgmgr32")
        cfg.CM_Get_Device_ID_List_SizeW.argtypes = [
            ctypes.POINTER(wintypes.ULONG),
            wintypes.LPCWSTR,
            wintypes.ULONG,
        ]
        cfg.CM_Get_Device_ID_List_SizeW.restype = wintypes.ULONG
        cfg.CM_Get_Device_ID_ListW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.ULONG,
            wintypes.ULONG,
        ]
        cfg.CM_Get_Device_ID_ListW.restype = wintypes.ULONG
        size = ctypes.c_ulong(0)
        # CM_GETIDLIST_FILTER_PRESENT (0x100) | CM_GETIDLIST_FILTER_ENUMERATOR (0x01)
        flags = 0x00000101
        if cfg.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), "USB", flags) != 0 or size.value == 0:
            return devices
        buf = ctypes.create_unicode_buffer(size.value)
        if cfg.CM_Get_Device_ID_ListW("USB", buf, size.value, flags) != 0:
            return devices
        raw = ctypes.wstring_at(buf, size.value)
        for entry in raw.split("\x00"):
            if not entry or "VID_05AC" not in entry.upper():
                continue
            m = _APPLE_USB_ID_RE.match(entry)
            if not m:
                continue
            pid_hex = m.group(1).upper()
            serial = m.group(2).strip()
            pid_val = int(pid_hex, 16)
            # Filter for iPhone/iPad/iPod Mobile Device PIDs (0x1290..0x12AF + newer 0x12xx iOS USB-C PIDs)
            if not (0x1290 <= pid_val <= 0x12FF):
                continue
            if serial in seen_serials:
                continue
            seen_serials.add(serial)
            kind = "iPad" if pid_val in (0x129A, 0x129F, 0x12A2, 0x12A3, 0x12A4, 0x12A5, 0x12A6, 0x12A9, 0x12AB) else "iPhone"
            devices.append(
                {
                    "vid": "05AC",
                    "pid": pid_hex,
                    "serial": serial,
                    "label": kind,
                    "instance_id": entry,
                }
            )
    except Exception:
        pass
    return devices


def _instance_has_libusb0_filter(instance_id: str) -> bool:
    r"""Check if HKLM\SYSTEM\CurrentControlSet\Enum\<instance_id> has 'libusb0' in UpperFilters."""
    reg_path = rf"SYSTEM\CurrentControlSet\Enum\{instance_id}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path) as key:
            vals, _ = winreg.QueryValueEx(key, "UpperFilters")
            if isinstance(vals, list):
                return any(str(v).strip().lower() == "libusb0" for v in vals)
            if isinstance(vals, str):
                return "libusb0" in vals.lower()
    except OSError:
        return False
    return False


def find_libusb0_filtered_apple_instances() -> list[str]:
    r"""Return all Enum\USB\VID_05AC&PID_12*\* instance IDs with a leftover libusb0 UpperFilter."""
    found: list[str] = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Enum\USB") as usb_key:
            idx = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(usb_key, idx)
                except OSError:
                    break
                idx += 1
                upper = sub_name.upper()
                if not upper.startswith("VID_05AC&PID_12") or "&MI_" in upper:
                    continue
                try:
                    with winreg.OpenKey(usb_key, sub_name) as dev_key:
                        j = 0
                        while True:
                            try:
                                inst = winreg.EnumKey(dev_key, j)
                            except OSError:
                                break
                            j += 1
                            inst_id = rf"USB\{sub_name}\{inst}"
                            if _instance_has_libusb0_filter(inst_id):
                                found.append(inst_id)
                except OSError:
                    continue
    except OSError:
        pass
    return found


def has_leftover_libusb0_filter() -> bool:
    """True when any Apple iOS USB device still has a legacy libusb0 UpperFilter."""
    return bool(find_libusb0_filtered_apple_instances())


_PM3_AVAILABLE: Optional[bool] = None


def _is_pymobiledevice3_available() -> bool:
    global _PM3_AVAILABLE
    if _PM3_AVAILABLE is None:
        _PM3_AVAILABLE = importlib.util.find_spec("pymobiledevice3") is not None
    return _PM3_AVAILABLE


def get_usb_direct_status() -> dict[str, object]:
    """Return status summary for native iOS 27+ CoreDevice USB Direct streaming."""
    engine_ready = _is_pymobiledevice3_available()
    engine_label = "Ready (CoreDevice HEVC)" if engine_ready else "pymobiledevice3 Missing"

    leftover = has_leftover_libusb0_filter()
    plugged = detect_apple_usb_devices()
    if leftover:
        usb_mode_label = "Leftover libusb0 Filter"
    elif plugged:
        usb_mode_label = "Stock Apple USB (Ready)"
    else:
        usb_mode_label = "Stock Apple USB (Plug iPhone)"

    return {
        "engine_ready": engine_ready,
        "engine_label": engine_label,
        "has_leftover_filter": leftover,
        "usb_mode_label": usb_mode_label,
    }


_APPLE_PARENT_INST_RE = re.compile(
    r"^USB\\VID_05AC&PID_12[0-9A-F]{2}\\[A-Za-z0-9][A-Za-z0-9_&-]{4,64}$",
    re.IGNORECASE,
)


def _is_valid_apple_parent_instance(instance_id: str) -> bool:
    """Allow stock/port-based Apple USB parent instance IDs while rejecting child MI interfaces."""
    return bool(_APPLE_PARENT_INST_RE.match(instance_id)) and "&mi_" not in instance_id.lower()


class _SP_DEVINFO_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("ClassGuid", ctypes.c_ubyte * 16),
        ("DevInst", wintypes.DWORD),
        ("Reserved", ctypes.c_void_p),
    ]


def _remove_libusb0_upper_filter_setupapi(instance_id: str) -> list[str]:
    """Safely remove 'libusb0' from SPDRP_UPPERFILTERS on ONE exact device instance via SetupAPI."""
    setupapi = ctypes.WinDLL("setupapi.dll", use_last_error=True)
    setupapi.SetupDiCreateDeviceInfoList.argtypes = [ctypes.c_void_p, wintypes.HWND]
    setupapi.SetupDiCreateDeviceInfoList.restype = ctypes.c_void_p
    setupapi.SetupDiOpenDeviceInfoW.argtypes = [
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.POINTER(_SP_DEVINFO_DATA),
    ]
    setupapi.SetupDiOpenDeviceInfoW.restype = wintypes.BOOL
    setupapi.SetupDiGetDeviceRegistryPropertyW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_SP_DEVINFO_DATA),
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    setupapi.SetupDiGetDeviceRegistryPropertyW.restype = wintypes.BOOL
    setupapi.SetupDiSetDeviceRegistryPropertyW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_SP_DEVINFO_DATA),
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    setupapi.SetupDiSetDeviceRegistryPropertyW.restype = wintypes.BOOL
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

    SPDRP_UPPERFILTERS = 0x00000011
    INVALID_HANDLE = ctypes.c_void_p(-1).value

    hdev = setupapi.SetupDiCreateDeviceInfoList(None, None)
    if not hdev or hdev == INVALID_HANDLE:
        raise OSError(f"SetupDiCreateDeviceInfoList failed (win32={ctypes.get_last_error()})")

    try:
        dev_data = _SP_DEVINFO_DATA()
        dev_data.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
        if not setupapi.SetupDiOpenDeviceInfoW(hdev, instance_id, None, 0, ctypes.byref(dev_data)):
            raise OSError(
                f"SetupDiOpenDeviceInfoW('{instance_id}') failed (win32={ctypes.get_last_error()})"
            )

        reg_type = wintypes.DWORD(0)
        req_size = wintypes.DWORD(0)
        existing: list[str] = []
        setupapi.SetupDiGetDeviceRegistryPropertyW(
            hdev, ctypes.byref(dev_data), SPDRP_UPPERFILTERS, ctypes.byref(reg_type), None, 0, ctypes.byref(req_size)
        )
        if req_size.value > 0:
            raw_buf = (ctypes.c_ubyte * req_size.value)()
            if setupapi.SetupDiGetDeviceRegistryPropertyW(
                hdev,
                ctypes.byref(dev_data),
                SPDRP_UPPERFILTERS,
                ctypes.byref(reg_type),
                raw_buf,
                req_size.value,
                ctypes.byref(req_size),
            ):
                decoded = bytes(raw_buf).decode("utf-16-le", errors="ignore")
                existing = [s.strip() for s in decoded.split("\x00") if s.strip()]

        updated = [f for f in existing if f.lower() != "libusb0"]

        if updated:
            payload = ("\x00".join(updated) + "\x00\x00").encode("utf-16-le")
            buf = ctypes.create_string_buffer(payload, len(payload))
            ok = setupapi.SetupDiSetDeviceRegistryPropertyW(
                hdev, ctypes.byref(dev_data), SPDRP_UPPERFILTERS, buf, len(payload)
            )
        else:
            ok = setupapi.SetupDiSetDeviceRegistryPropertyW(
                hdev, ctypes.byref(dev_data), SPDRP_UPPERFILTERS, None, 0
            )
        if not ok:
            raise OSError(
                f"SetupDiSetDeviceRegistryPropertyW(SPDRP_UPPERFILTERS) failed (win32={ctypes.get_last_error()})"
            )
        return updated
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(hdev)


def _elevated_remove_libusb0_filter(
    instance_id: str,
    log_path: Optional[Path] = None,
) -> int:
    """Runs inside an elevated UAC child process to remove leftover libusb0 from one Apple device."""
    target_log = log_path or (get_user_data_dir() / "logs" / "uninstall_libusb0_iphone_filter.log")
    lines: list[str] = []

    def _log(msg: str) -> None:
        lines.append(msg)

    try:
        if not _is_valid_apple_parent_instance(instance_id):
            raise ValueError(f"Refusing non-Apple or child interface instance ID: {instance_id}")

        filters = _remove_libusb0_upper_filter_setupapi(instance_id)
        _log(f"Removed libusb0 from UpperFilters on {instance_id}: {filters}")

        pnp = subprocess.run(
            ["pnputil.exe", "/restart-device", instance_id],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=_no_window_flags(),
        )
        _log(f"pnputil /restart-device rc={pnp.returncode}: {(pnp.stdout or pnp.stderr or '').strip()}")
        return 0
    except Exception as exc:
        _log(f"ERROR: {exc}")
        return 1
    finally:
        try:
            target_log.parent.mkdir(parents=True, exist_ok=True)
            if not target_log.parent.is_symlink() and not target_log.is_symlink():
                target_log.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except Exception:
            pass


def remove_leftover_libusb0_filter(
    base_dir: Path,
    log_cb: Optional[Callable[[str], None]] = None,
) -> tuple[bool, str]:
    """Remove any leftover libusb0 UpperFilter from Apple iOS USB devices via UAC-elevated SetupAPI."""
    instances = find_libusb0_filtered_apple_instances()
    if not instances:
        return True, "No leftover libusb0 filter found — Apple USB drivers are already stock."

    script_self = Path(__file__).resolve()
    log_dir = get_user_data_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    attempted = 0
    for inst_id in instances:
        if not _is_valid_apple_parent_instance(inst_id):
            continue
        attempted += 1
        if log_cb:
            log_cb(f"[USB Direct] Removing leftover libusb0 UpperFilter from {inst_id}...")
        log_path = log_dir / f"libusb0_cleanup_{secrets.token_hex(8)}.log"
        try:
            params = f'"{script_self}" --uninstall-libusb0-filter "{inst_id}" --log-file "{log_path}"'
            launched, exit_code, timed_out = run_elevated(
                sys.executable, params, timeout_ms=60_000, n_show=0
            )
            if not launched:
                return False, "UAC prompt was declined or elevated cleanup failed to launch."
            if timed_out:
                return False, "Elevated libusb0 cleanup timed out after 60s."

            detail = ""
            if log_path.is_file() and not log_path.is_symlink():
                detail = log_path.read_text(encoding="utf-8", errors="replace").strip()
                if log_cb and detail:
                    for ln in detail.splitlines():
                        log_cb(f"[USB Direct] {ln}")
            if exit_code != 0:
                return False, f"Cleanup failed (code {exit_code}): {detail}"
        finally:
            try:
                log_path.unlink(missing_ok=True)
            except Exception:
                pass

    if attempted == 0:
        return (
            False,
            f"Detected libusb0 filter only on unsupported/child USB instance ID(s): {', '.join(instances)}",
        )

    if has_leftover_libusb0_filter():
        return False, "Cleanup finished, but libusb0 is still present in UpperFilters (a reboot may be needed)."
    return True, "Leftover libusb0 filter removed cleanly. Windows is back on 100% stock Apple USB drivers."


def prepare_iphone_for_usb_direct(
    log_cb: Optional[Callable[[str], None]] = None,
) -> tuple[bool, str]:
    """Check Developer Mode, mount Developer Disk Image if needed, and verify CoreDevice DisplayService."""
    import asyncio
    from pymobiledevice3 import usbmux
    from pymobiledevice3.exceptions import (
        AlreadyMountedError,
        ConnectionFailedToUsbmuxdError,
        DeveloperModeIsNotEnabledError,
    )
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.remote.core_device.display_service import DisplayService
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
    from pymobiledevice3.services.amfi import AmfiService
    from pymobiledevice3.services.mobile_image_mounter import auto_mount

    def _emit(msg: str) -> None:
        if log_cb:
            log_cb(f"[USB Direct] {msg}")

    async def _run() -> tuple[bool, str]:
        try:
            devices = await usbmux.list_devices()
        except ConnectionFailedToUsbmuxdError:
            return False, "Apple Mobile Device Service (usbmuxd) is not running."

        usb_devs = [d for d in devices if getattr(d, "connection_type", "") == "USB"]
        if not usb_devs:
            return False, "No iPhone detected over USB-C. Unlock your iPhone and plug in the cable first."

        serial = usb_devs[0].serial
        lockdown = await create_using_usbmux(serial=serial, connection_type="USB", autopair=True)
        try:
            dev_name = str(lockdown.all_values.get("DeviceName") or "iPhone")
            if lockdown.has_developer_mode and not await lockdown.get_developer_mode_status():
                try:
                    await AmfiService(lockdown).reveal_developer_mode_option_in_ui()
                except Exception:
                    pass
                return (
                    False,
                    f"Developer Mode is OFF on {dev_name}.\n\n"
                    "On your iPhone, open Settings → Privacy & Security → Developer Mode, turn it ON, and reboot.",
                )
        finally:
            await lockdown.close()

        _emit(f"Checking CoreDevice DisplayService on {dev_name} ({serial})...")
        tunnel = UserspaceRsdTunnel(serial=serial, autopair=True, remotepairing_fallback=False)
        try:
            rsd = await tunnel.aopen()
            services = (rsd.peer_info or {}).get("Services", {})
            if DisplayService.SERVICE_NAME not in services:
                _emit("Mounting Developer Disk Image (DDI)...")
                try:
                    await auto_mount(rsd)
                except AlreadyMountedError:
                    pass
                except DeveloperModeIsNotEnabledError:
                    return False, "Developer Mode must be enabled on your iPhone before mounting DDI."

                await tunnel.aclose()
                tunnel = UserspaceRsdTunnel(serial=serial, autopair=True, remotepairing_fallback=False)
                rsd = await tunnel.aopen()
                services = (rsd.peer_info or {}).get("Services", {})

            if DisplayService.SERVICE_NAME in services:
                return True, f"{dev_name} is ready for Silent USB Direct (Developer Mode ON, DDI mounted)."
            return False, f"DDI mounted on {dev_name}, but CoreDevice DisplayService was not advertised."
        finally:
            await tunnel.aclose()

    try:
        return asyncio.run(_run())
    except Exception as exc:
        return False, f"iPhone preparation failed: {exc}"


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--uninstall-libusb0-filter":
        cli_log_path: Optional[Path] = None
        if "--log-file" in sys.argv:
            idx = sys.argv.index("--log-file")
            if idx + 1 < len(sys.argv):
                cli_log_path = Path(sys.argv[idx + 1])
        raise SystemExit(_elevated_remove_libusb0_filter(sys.argv[2], log_path=cli_log_path))
