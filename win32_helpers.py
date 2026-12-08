"""Isolated, 64-bit-safe Win32 ctypes helpers and user data path utilities."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
from pathlib import Path
import socket
import struct
import subprocess
from typing import Optional

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
WAIT_TIMEOUT = 0x00000102
SEE_MASK_NOCLOSEPROCESS = 0x00000040
TH32CS_SNAPPROCESS = 0x00000002
PROCESS_TERMINATE = 0x0001

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", wintypes.ULONG),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIconOrMonitor", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class _MIB_TCPROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("dwState", wintypes.DWORD),
        ("dwLocalAddr", wintypes.DWORD),
        ("dwLocalPort", wintypes.DWORD),
        ("dwRemoteAddr", wintypes.DWORD),
        ("dwRemotePort", wintypes.DWORD),
        ("dwOwningPid", wintypes.DWORD),
    ]


class _MIB_TCP6ROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("ucLocalAddr", ctypes.c_ubyte * 16),
        ("dwLocalScopeId", wintypes.DWORD),
        ("dwLocalPort", wintypes.DWORD),
        ("ucRemoteAddr", ctypes.c_ubyte * 16),
        ("dwRemoteScopeId", wintypes.DWORD),
        ("dwRemotePort", wintypes.DWORD),
        ("dwState", wintypes.DWORD),
        ("dwOwningPid", wintypes.DWORD),
    ]


class _MIB_UDPROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("dwLocalAddr", wintypes.DWORD),
        ("dwLocalPort", wintypes.DWORD),
        ("dwOwningPid", wintypes.DWORD),
    ]


class _MIB_UDP6ROW_OWNER_PID(ctypes.Structure):
    _fields_ = [
        ("ucLocalAddr", ctypes.c_ubyte * 16),
        ("dwLocalScopeId", wintypes.DWORD),
        ("dwLocalPort", wintypes.DWORD),
        ("dwOwningPid", wintypes.DWORD),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class _SOCKET_ADDRESS(ctypes.Structure):
    _fields_ = [
        ("lpSockaddr", ctypes.c_void_p),
        ("iSockaddrLength", ctypes.c_int),
    ]


class _SOCKADDR_IN(ctypes.Structure):
    _fields_ = [
        ("sin_family", ctypes.c_ushort),
        ("sin_port", ctypes.c_ushort),
        ("sin_addr", ctypes.c_ubyte * 4),
        ("sin_zero", ctypes.c_char * 8),
    ]


class _IP_ADAPTER_UNICAST_ADDRESS_LH(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_ulong),
        ("Flags", wintypes.DWORD),
        ("Next", ctypes.c_void_p),
        ("Address", _SOCKET_ADDRESS),
    ]


class _IP_ADAPTER_ADDRESSES_LH(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_ulong),
        ("IfIndex", wintypes.DWORD),
        ("Next", ctypes.c_void_p),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.c_void_p),
        ("FirstAnycastAddress", ctypes.c_void_p),
        ("FirstMulticastAddress", ctypes.c_void_p),
        ("FirstDnsServerAddress", ctypes.c_void_p),
        ("DnsSuffix", ctypes.c_wchar_p),
        ("Description", ctypes.c_wchar_p),
        ("FriendlyName", ctypes.c_wchar_p),
        ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", wintypes.DWORD),
        ("Flags", wintypes.DWORD),
        ("Mtu", wintypes.DWORD),
        ("IfType", wintypes.DWORD),
        ("OperStatus", ctypes.c_int),
    ]


@dataclass
class AdapterInfo:
    """Snapshot of one Windows network adapter returned by GetAdaptersAddresses."""

    alias: str
    description: str
    ipv4_addresses: list[str]
    mac: str
    if_type: int
    oper_up: bool


def _make_kernel32(use_last_error: bool = False) -> ctypes.WinDLL:
    k32 = ctypes.WinDLL("kernel32", use_last_error=use_last_error)
    k32.GetCurrentThread.argtypes = []
    k32.GetCurrentThread.restype = wintypes.HANDLE
    k32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
    k32.SetThreadPriority.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    return k32


def get_user32() -> ctypes.WinDLL:
    """Return an isolated user32 WinDLL instance with complete 64-bit signatures."""
    user32 = ctypes.WinDLL("user32")
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetClientRect.restype = wintypes.BOOL
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    user32.ClientToScreen.restype = wintypes.BOOL
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HANDLE
    user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFO)]
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    return user32


def get_window_monitor_rect(hwnd: int) -> Optional[tuple[int, int, int, int, bool]]:
    """Return ``(left, top, right, bottom, is_primary)`` for the monitor hosting *hwnd*."""
    if not hwnd:
        return None
    try:
        user32 = get_user32()
        monitor = user32.MonitorFromWindow(wintypes.HWND(hwnd), 2)  # MONITOR_DEFAULTTONEAREST
        if not monitor:
            return None
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not user32.GetMonitorInfoW(monitor, ctypes.byref(mi)):
            return None
        rc = mi.rcMonitor
        is_primary = bool(mi.dwFlags & 1)  # MONITORINFOF_PRIMARY
        return int(rc.left), int(rc.top), int(rc.right), int(rc.bottom), is_primary
    except Exception:
        return None


def run_elevated(
    file: str,
    parameters: str,
    timeout_ms: int = 30_000,
    n_show: int = 0,
) -> tuple[bool, Optional[int], bool]:
    """Launch an elevated (runas) process via ShellExecuteExW and wait for completion.

    Returns (launched, exit_code, timed_out).
    """
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    k32 = _make_kernel32(use_last_error=True)

    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    sei.hwnd = None
    sei.lpVerb = "runas"
    sei.lpFile = file
    sei.lpParameters = parameters
    sei.lpDirectory = None
    sei.nShow = n_show

    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        return False, None, False

    if not sei.hProcess:
        return True, 0, False

    try:
        wait_rc = k32.WaitForSingleObject(sei.hProcess, timeout_ms)
        if wait_rc == WAIT_TIMEOUT:
            return True, None, True
        if wait_rc != 0:
            return True, None, False
        exit_code = wintypes.DWORD(0)
        if not k32.GetExitCodeProcess(sei.hProcess, ctypes.byref(exit_code)):
            return True, None, False
        return True, int(exit_code.value), False
    finally:
        k32.CloseHandle(sei.hProcess)


def boost_current_thread_priority(priority: int = 1) -> bool:
    """Set the current Win32 thread priority (default THREAD_PRIORITY_ABOVE_NORMAL=1)."""
    try:
        k32 = _make_kernel32()
        handle = k32.GetCurrentThread()
        return bool(k32.SetThreadPriority(handle, priority))
    except Exception:
        return False


def terminate_processes_by_name(exe_name: str) -> int:
    """Terminate all running processes matching *exe_name* (case-insensitive) via Toolhelp32."""
    target = exe_name.strip().lower()
    if not target:
        return 0
    killed = 0
    try:
        k32 = _make_kernel32()
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return 0
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                if entry.szExeFile.lower() == target:
                    hproc = k32.OpenProcess(PROCESS_TERMINATE, False, entry.th32ProcessID)
                    if hproc and hproc != INVALID_HANDLE_VALUE:
                        try:
                            if k32.TerminateProcess(hproc, 0):
                                killed += 1
                        finally:
                            k32.CloseHandle(hproc)
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
    except Exception:
        pass
    return killed


def is_tcp_port_listening(port: int, pid: Optional[int] = None) -> bool:
    """Passively query Windows IPv4 and IPv6 listening TCP tables without binding the port."""
    if not (1 <= port <= 65535):
        return False
    try:
        iphlp = ctypes.WinDLL("iphlpapi")
        iphlp.GetExtendedTcpTable.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.BOOL,
            wintypes.ULONG,
            ctypes.c_int,
            wintypes.ULONG,
        ]
        iphlp.GetExtendedTcpTable.restype = wintypes.DWORD
    except Exception:
        return False

    # AF_INET=2, AF_INET6=23; TCP_TABLE_OWNER_PID_LISTENER=3; ERROR_INSUFFICIENT_BUFFER=122
    for af, row_cls in ((2, _MIB_TCPROW_OWNER_PID), (23, _MIB_TCP6ROW_OWNER_PID)):
        try:
            size = wintypes.DWORD(0)
            iphlp.GetExtendedTcpTable(None, ctypes.byref(size), False, af, 3, 0)
            if size.value < 4:
                continue
            buf = None
            rc = 122
            for _ in range(3):
                buf = (ctypes.c_ubyte * size.value)()
                rc = iphlp.GetExtendedTcpTable(buf, ctypes.byref(size), False, af, 3, 0)
                if rc == 0:
                    break
                if rc != 122 or size.value < 4:
                    break
            if rc != 0 or buf is None:
                continue
            count = struct.unpack_from("<I", buf, 0)[0]
            row_size = ctypes.sizeof(row_cls)
            offset = 4
            for _ in range(count):
                if offset + row_size > size.value:
                    break
                row = row_cls.from_buffer_copy(buf, offset)
                offset += row_size
                local_port = socket.ntohs(row.dwLocalPort & 0xFFFF)
                if local_port == port and (pid is None or int(row.dwOwningPid) == int(pid)):
                    return True
        except Exception:
            continue
    return False


def get_udp_port_pids(port: int) -> list[int]:
    """Return unique owning PIDs listening on UDP *port* (IPv4 + IPv6) via iphlpapi."""
    if not (1 <= port <= 65535):
        return []
    try:
        iphlp = ctypes.WinDLL("iphlpapi")
        iphlp.GetExtendedUdpTable.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.BOOL,
            wintypes.ULONG,
            ctypes.c_int,
            wintypes.ULONG,
        ]
        iphlp.GetExtendedUdpTable.restype = wintypes.DWORD
    except Exception:
        return []

    pids: list[int] = []
    # AF_INET=2, AF_INET6=23; UDP_TABLE_OWNER_PID=1; ERROR_INSUFFICIENT_BUFFER=122
    for af, row_cls in ((2, _MIB_UDPROW_OWNER_PID), (23, _MIB_UDP6ROW_OWNER_PID)):
        try:
            size = wintypes.DWORD(0)
            iphlp.GetExtendedUdpTable(None, ctypes.byref(size), False, af, 1, 0)
            if size.value < 4:
                continue
            buf = None
            rc = 122
            for _ in range(3):
                buf = (ctypes.c_ubyte * size.value)()
                rc = iphlp.GetExtendedUdpTable(buf, ctypes.byref(size), False, af, 1, 0)
                if rc == 0:
                    break
                if rc != 122 or size.value < 4:
                    break
            if rc != 0 or buf is None:
                continue
            count = struct.unpack_from("<I", buf, 0)[0]
            row_size = ctypes.sizeof(row_cls)
            offset = 4
            for _ in range(count):
                if offset + row_size > size.value:
                    break
                row = row_cls.from_buffer_copy(buf, offset)
                offset += row_size
                local_port = socket.ntohs(row.dwLocalPort & 0xFFFF)
                if local_port == port:
                    pid_val = int(row.dwOwningPid)
                    if pid_val not in pids:
                        pids.append(pid_val)
        except Exception:
            continue
    return pids


def enumerate_ipv4_adapters() -> Optional[list[AdapterInfo]]:
    """Enumerate Windows IPv4 network adapters via native ``iphlpapi.GetAdaptersAddresses``."""
    try:
        iphlp = ctypes.WinDLL("iphlpapi")
        iphlp.GetAdaptersAddresses.argtypes = [
            wintypes.ULONG,
            wintypes.ULONG,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.ULONG),
        ]
        iphlp.GetAdaptersAddresses.restype = wintypes.ULONG
    except Exception:
        return None

    AF_INET = 2
    GAA_FLAG_INCLUDE_PREFIX = 0x0010
    ERROR_BUFFER_OVERFLOW = 111

    buf_size = wintypes.ULONG(16384)
    buf = None
    for _ in range(3):
        buf = (ctypes.c_ubyte * buf_size.value)()
        rc = iphlp.GetAdaptersAddresses(
            AF_INET, GAA_FLAG_INCLUDE_PREFIX, None, buf, ctypes.byref(buf_size)
        )
        if rc == 0:
            break
        if rc != ERROR_BUFFER_OVERFLOW or buf_size.value == 0:
            return None
    else:
        return None

    adapters: list[AdapterInfo] = []
    if buf is None or buf_size.value == 0:
        return adapters

    ptr: Optional[int] = ctypes.addressof(buf)
    min_sa_in = ctypes.sizeof(_SOCKADDR_IN)
    while ptr:
        aa = ctypes.cast(ptr, ctypes.POINTER(_IP_ADAPTER_ADDRESSES_LH)).contents
        alias = (aa.FriendlyName or "").strip()
        desc = (aa.Description or "").strip()
        mac_len = min(int(aa.PhysicalAddressLength), 8)
        mac = (
            ":".join(f"{aa.PhysicalAddress[i]:02X}" for i in range(mac_len))
            if mac_len > 0
            else ""
        )

        ipv4s: list[str] = []
        uc_ptr = aa.FirstUnicastAddress
        while uc_ptr:
            uc = ctypes.cast(uc_ptr, ctypes.POINTER(_IP_ADAPTER_UNICAST_ADDRESS_LH)).contents
            if uc.Address.lpSockaddr and uc.Address.iSockaddrLength >= min_sa_in:
                sa = ctypes.cast(uc.Address.lpSockaddr, ctypes.POINTER(_SOCKADDR_IN)).contents
                if sa.sin_family == AF_INET:
                    ip_str = socket.inet_ntoa(bytes(sa.sin_addr))
                    if ip_str and ip_str not in ipv4s:
                        ipv4s.append(ip_str)
            uc_ptr = uc.Next

        adapters.append(
            AdapterInfo(
                alias=alias,
                description=desc,
                ipv4_addresses=ipv4s,
                mac=mac,
                if_type=int(aa.IfType),
                oper_up=(int(aa.OperStatus) == 1),
            )
        )
        ptr = aa.Next

    return adapters


def get_user_data_dir() -> Path:
    """Return the per-user AppData directory for persistent config and keys."""
    local_app = os.environ.get("LOCALAPPDATA")
    base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
    return base / "PCAirPlayStudio"


def set_owner_only_acl(path: Path) -> None:
    """Best-effort restriction of *path* permissions to the current Windows user."""
    if not path.is_file():
        return
    user = os.environ.get("USERNAME", "").strip()
    if not user:
        return
    domain = os.environ.get("USERDOMAIN", "").strip()
    principal = f"{domain}\\{user}" if domain else user
    try:
        subprocess.run(
            [
                "icacls",
                str(path),
                "/inheritance:r",
                "/grant:r",
                f"{principal}:(R,W)",
            ],
            capture_output=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass
