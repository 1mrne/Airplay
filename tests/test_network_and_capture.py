"""Tests for native iphlpapi adapter classification and ddagrab/NVENC command builder."""

from __future__ import annotations

from pathlib import Path

from capture_manager import WindowInfo, build_recording_command
from network_doctor import _classify_adapters
from win32_helpers import AdapterInfo, enumerate_ipv4_adapters, get_udp_port_pids


def test_classify_adapters_handles_english_and_french_locales() -> None:
    adapters = [
        AdapterInfo(
            alias="Loopback Pseudo-Interface 1",
            description="Software Loopback Interface 1",
            ipv4_addresses=["127.0.0.1"],
            mac="",
            if_type=24,
            oper_up=True,
        ),
        AdapterInfo(
            alias="vEthernet (WSL)",
            description="Hyper-V Virtual Ethernet Adapter",
            ipv4_addresses=["172.25.16.1"],
            mac="00:15:5D:01:02:03",
            if_type=6,
            oper_up=True,
        ),
        AdapterInfo(
            alias="Tailscale",
            description="Tailscale Tunnel",
            ipv4_addresses=["100.88.12.34"],
            mac="",
            if_type=53,
            oper_up=True,
        ),
        AdapterInfo(
            alias="Carte réseau sans fil",  # Non-English alias with IEEE80211 IANA type 71
            description="Intel(R) Wi-Fi 6 AX201 160MHz",
            ipv4_addresses=["192.168.1.42"],
            mac="A1:B2:C3:D4:E5:F6",
            if_type=71,
            oper_up=True,
        ),
        AdapterInfo(
            alias="Ethernet 3",
            description="Apple Mobile Device Ethernet",
            ipv4_addresses=["172.20.10.2"],
            mac="02:AA:BB:CC:DD:EE",
            if_type=6,
            oper_up=True,
        ),
    ]

    parsed = _classify_adapters(adapters, allow_socket_probe=False)
    assert parsed.wifi_ip == "192.168.1.42"
    assert parsed.wifi_mac == "A1:B2:C3:D4:E5:F6"
    assert parsed.wifi_alias == "Carte réseau sans fil"
    assert parsed.tailscale_active is True
    assert parsed.usb_link.connected is True
    assert parsed.usb_link.ipv4 == "172.20.10.2"
    assert parsed.usb_link.alias == "Ethernet 3"


def test_classify_adapters_iftype_71_works_even_with_opaque_names() -> None:
    adapters = [
        AdapterInfo(
            alias="Réseau local 4",
            description="Custom Wireless Hardware",
            ipv4_addresses=["10.0.0.15"],
            mac="11:22:33:44:55:66",
            if_type=71,  # IF_TYPE_IEEE80211
            oper_up=True,
        )
    ]
    parsed = _classify_adapters(adapters, allow_socket_probe=False)
    assert parsed.wifi_ip == "10.0.0.15"
    assert parsed.wifi_alias == "Réseau local 4"


def test_live_windows_iphlpapi_smoke() -> None:
    adapters = enumerate_ipv4_adapters()
    assert isinstance(adapters, list)
    assert len(adapters) >= 1
    assert all(isinstance(a, AdapterInfo) for a in adapters)

    pids = get_udp_port_pids(5353)
    assert isinstance(pids, list)
    assert all(isinstance(p, int) for p in pids)


def test_build_recording_command_all_tiers() -> None:
    ff = Path("ffmpeg.exe")
    out = Path("captures/out.mp4")
    win = WindowInfo(hwnd=1, title="UxPlay", left=100, top=50, width=1080, height=1920)

    cmd_hw = build_recording_command(
        ff, out, win, 1080, 1920, "Stereo Mix", "ddagrab_nvenc_hw", dda_offset=(100, 50)
    )
    assert "-init_hw_device" in cmd_hw and "d3d11va" in cmd_hw
    assert any("ddagrab=" in part and "hwdownload" not in part for part in cmd_hw)
    assert "h264_nvenc" in cmd_hw
    assert "-pix_fmt" not in cmd_hw  # Zero-copy GPU path keeps D3D11 textures in VRAM
    assert "audio=Stereo Mix" in cmd_hw

    cmd_dl = build_recording_command(
        ff, out, win, 1080, 1920, None, "ddagrab_nvenc_dl", dda_offset=(100, 50)
    )
    assert any("ddagrab=" in part and "hwdownload,format=bgra" in part for part in cmd_dl)
    assert "h264_nvenc" in cmd_dl
    assert "-pix_fmt" in cmd_dl and "yuv420p" in cmd_dl

    cmd_g_nv = build_recording_command(ff, out, win, 1080, 1920, None, "gdigrab_nvenc")
    assert "gdigrab" in cmd_g_nv and "h264_nvenc" in cmd_g_nv

    cmd_g_x264 = build_recording_command(ff, out, win, 1080, 1920, None, "gdigrab_x264")
    assert "gdigrab" in cmd_g_x264 and "libx264" in cmd_g_x264


def test_doctor_script_handles_non_english_aliases_and_ethernet() -> None:
    from network_doctor import _build_doctor_ps_script

    script = _build_doctor_ps_script(r"C:\app\uxplay.exe", active_aliases=["Carte réseau sans fil"])
    assert "Native 802.11" in script
    assert "802\\.3" in script
    assert "$alias_0" in script
    assert "Carte réseau sans fil" not in script  # Base64-encoded safely


def test_engine_installer_security_and_port_based_usb_ids(tmp_path: Path) -> None:
    import pytest
    import engine_installer

    assert engine_installer._is_valid_apple_parent_instance(r"USB\VID_05AC&PID_12A8\6&1234abcd&0&2")
    assert engine_installer._is_valid_apple_parent_instance(r"USB\VID_05AC&PID_12A8\00008140_00162D31")
    assert not engine_installer._is_valid_apple_parent_instance(r"USB\VID_05AC&PID_12A8&MI_00\6&1234abcd&0&0000")
    assert not engine_installer._is_valid_apple_parent_instance(r"USB\VID_05AC&PID_12A8\bad&MI_00")

    with pytest.raises(RuntimeError, match="missing SHA-256"):
        engine_installer._download_file(
            "https://github.com/leapbtw/uxplay-windows/releases/download/x/y.zip",
            tmp_path / "y.zip",
        )


def test_recording_session_retries_video_only_on_audio_failure(tmp_path: Path) -> None:
    from unittest.mock import patch
    import capture_manager

    capture_manager._CAPTURE_MODE_CACHE.clear()
    sess = capture_manager.RecordingSession(tmp_path / "caps")
    fake_win = capture_manager.WindowInfo(1, "UxPlay", 0, 0, 1280, 720)
    spawned: list[list[str]] = []

    class FakeProc:
        def __init__(self, cmd: list[str]) -> None:
            spawned.append(cmd)
            self.pid = 42
            self.stdin = None
            has_audio = any("audio=" in arg for arg in cmd)
            self.returncode = 1 if has_audio else None
            self.stderr = iter(["dshow audio failed\n"] if has_audio else [])

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return 0

    with (
        patch.object(capture_manager, "find_airplay_window", return_value=fake_win),
        patch.object(capture_manager, "detect_desktop_audio_device", return_value="Stereo Mix"),
        patch.object(capture_manager, "detect_ddagrab", return_value=False),
        patch.object(capture_manager, "detect_nvenc_h264", return_value=True),
        patch.object(capture_manager.subprocess, "Popen", side_effect=lambda cmd, **_kw: FakeProc(cmd)),
    ):
        ok, _ = sess.start(Path("ffmpeg.exe"), 1234)
        assert ok is True
        # Should have fallen back to video-only AND still picked h264_nvenc (not demoted to libx264!)
        assert capture_manager._CAPTURE_MODE_CACHE[str(Path("ffmpeg.exe"))] == "gdigrab_nvenc"
        assert not any("audio=" in arg for arg in spawned[-1])
        sess.stop()


def test_window_fullscreen_manager_toggle_normal_and_maximized() -> None:
    import ctypes
    from unittest.mock import patch
    import win32_helpers as wh

    class FakeUser32:
        def __init__(self, *, maximized: bool = False, iconic: bool = False) -> None:
            self.alive = True
            self.maximized = maximized
            self.iconic = iconic
            self.styles = {
                wh.GWL_STYLE: wh.WS_CAPTION | wh.WS_THICKFRAME | wh.WS_SYSMENU | 0x10000000,
                wh.GWL_EXSTYLE: wh.WS_EX_WINDOWEDGE | wh.WS_EX_CLIENTEDGE | 0x00040000,
            }
            self.rect = (120, 80, 1400, 800)
            self.show_calls: list[int] = []
            self.pos_calls: list[tuple[int, int, int, int, int]] = []
            self.fg_calls: list[int] = []

        def IsWindow(self, _hwnd) -> bool:
            return self.alive

        def IsIconic(self, _hwnd) -> bool:
            return self.iconic

        def IsZoomed(self, _hwnd) -> bool:
            return self.maximized

        def ShowWindow(self, _hwnd, cmd: int) -> bool:
            self.show_calls.append(cmd)
            if cmd == wh.SW_RESTORE:
                self.iconic = False
                self.maximized = False
            elif cmd == wh.SW_MAXIMIZE:
                self.maximized = True
            return True

        def GetWindowLongPtrW(self, _hwnd, idx: int) -> int:
            return self.styles[idx]

        def SetWindowLongPtrW(self, _hwnd, idx: int, val: int) -> int:
            prev = self.styles[idx]
            self.styles[idx] = val
            return prev

        def GetWindowRect(self, _hwnd, rect_ptr) -> bool:
            rect = ctypes.cast(rect_ptr, ctypes.POINTER(wh.wintypes.RECT)).contents
            rect.left, rect.top, rect.right, rect.bottom = self.rect
            return True

        def SetWindowPos(self, _hwnd, _after, x: int, y: int, w: int, h: int, flags: int) -> bool:
            self.pos_calls.append((x, y, w, h, flags))
            self.rect = (x, y, x + w, y + h)
            return True

        def SetForegroundWindow(self, hwnd) -> bool:
            self.fg_calls.append(int(hwnd.value if hasattr(hwnd, "value") else hwnd))
            return True

    # Normal windowed toggle -> fullscreen -> restored exact geometry
    u32 = FakeUser32(maximized=False)
    orig_style = u32.styles[wh.GWL_STYLE]
    orig_ex = u32.styles[wh.GWL_EXSTYLE]
    mgr = wh.WindowFullscreenManager()
    with (
        patch.object(wh, "get_user32", return_value=u32),
        patch.object(wh, "get_window_monitor_rect", return_value=(0, 0, 1920, 1080, True)),
    ):
        ok, is_fs = mgr.toggle(0x1234)
        assert (ok, is_fs) == (True, True)
        assert mgr.is_fullscreen(0x1234)
        assert (u32.styles[wh.GWL_STYLE] & wh.WS_CAPTION) == 0
        assert (u32.styles[wh.GWL_EXSTYLE] & wh.WS_EX_WINDOWEDGE) == 0
        assert u32.pos_calls[-1][:4] == (0, 0, 1920, 1080)

        ok, is_fs = mgr.toggle(0x1234)
        assert (ok, is_fs) == (True, False)
        assert not mgr.is_fullscreen(0x1234)
        assert u32.styles[wh.GWL_STYLE] == orig_style
        assert u32.styles[wh.GWL_EXSTYLE] == orig_ex
        assert u32.pos_calls[-1][:4] == (120, 80, 1280, 720)
        assert wh.SW_MAXIMIZE not in u32.show_calls

    # Maximized window -> fullscreen -> restores maximized state; dead HWND prunes cleanly
    u32_max = FakeUser32(maximized=True)
    mgr_max = wh.WindowFullscreenManager()
    with (
        patch.object(wh, "get_user32", return_value=u32_max),
        patch.object(wh, "get_window_monitor_rect", return_value=(1920, 0, 4480, 1440, False)),
    ):
        assert mgr_max.enter_fullscreen(0x5678) is True
        assert wh.SW_RESTORE in u32_max.show_calls
        assert u32_max.pos_calls[-1][:4] == (1920, 0, 2560, 1440)
        assert mgr_max.exit_fullscreen(0x5678) is True
        assert u32_max.show_calls[-1] == wh.SW_MAXIMIZE

        assert mgr_max.enter_fullscreen(0x5678) is True
        u32_max.alive = False
        assert not mgr_max.is_fullscreen(0x5678)


def test_is_mirrored_video_hwnd_filters_pid_and_class() -> None:
    import ctypes
    import os
    from unittest.mock import patch
    import win32_helpers as wh

    my_pid = os.getpid()

    class FakeUser32:
        def __init__(self, pid: int, cls: str, title: str) -> None:
            self.pid = pid
            self.cls = cls
            self.title = title

        def GetAncestor(self, hwnd, _flags) -> int:
            return int(hwnd.value if hasattr(hwnd, "value") else hwnd)

        def IsWindow(self, _hwnd) -> bool:
            return True

        def IsWindowVisible(self, _hwnd) -> bool:
            return True

        def GetWindowThreadProcessId(self, _hwnd, pid_ptr) -> int:
            ctypes.cast(pid_ptr, ctypes.POINTER(wh.wintypes.DWORD)).contents.value = self.pid
            return 1

        def GetClassNameW(self, _hwnd, buf, _size: int) -> int:
            buf.value = self.cls
            return len(self.cls)

        def GetWindowTextLengthW(self, _hwnd) -> int:
            return len(self.title)

        def GetWindowTextW(self, _hwnd, buf, _size: int) -> int:
            buf.value = self.title
            return len(self.title)

    # External uxplay.exe window matches its PID, rejects other PIDs
    with patch.object(wh, "get_user32", return_value=FakeUser32(9999, "GstD3D11Window", "Direct3D11 renderer")):
        assert wh.is_mirrored_video_hwnd(0xAAA, target_pid=9999, exclude_hwnd=0x111) is True
        assert wh.is_mirrored_video_hwnd(0xAAA, target_pid=8888, exclude_hwnd=0x111) is False
        assert wh.is_mirrored_video_hwnd(0x111, target_pid=9999, exclude_hwnd=0x111) is False

    # In-process Silent USB Direct: allows GStreamer D3D11 window, rejects Qt control panel
    with patch.object(wh, "get_user32", return_value=FakeUser32(my_pid, "GstD3D11Window", "Direct3D11 renderer")):
        assert wh.is_mirrored_video_hwnd(0xBBB, target_pid=my_pid, exclude_hwnd=0x111) is True
    with patch.object(wh, "get_user32", return_value=FakeUser32(my_pid, "Qt672QWindowIcon", "PC AirPlay Studio")):
        assert wh.is_mirrored_video_hwnd(0xCCC, target_pid=my_pid, exclude_hwnd=0x111) is False


def test_late_rtp_packet_marks_current_au_corrupt() -> None:
    import struct
    from usb_quicktime_backend import HevcRtpReassembler

    reasm = HevcRtpReassembler()
    # First packet of AU (ts=90000, seq=10)
    pkt1 = struct.pack("!BBHII", 0x80, 96, 10, 90000, 1) + b"\x02\x01\xAA\xBB"
    reasm.feed_packet(pkt1)
    assert reasm.au_corrupt is False

    # Late/out-of-order packet with same timestamp (ts=90000, seq=9)
    pkt_late = struct.pack("!BBHII", 0x80, 96, 9, 90000, 1) + b"\x02\x01\xCC\xDD"
    au, need_pli, _ = reasm.feed_packet(pkt_late)
    assert au is None
    assert need_pli is False
    assert reasm.au_corrupt is True


def test_streamed_mka_vint_size_and_direct_recorder_concurrency(tmp_path: Path) -> None:
    import threading
    from unittest.mock import patch
    import stream_muxer as sm

    # 1. Verify streamed write_aac_eld_mka patches exact 8-byte Segment VINT size
    mka_path = tmp_path / "out.mka"
    frames = [(10.0 + i * 0.02, b"\xAA\xBB\xCC" * 10) for i in range(50)]
    count = sm.write_aac_eld_mka(frames, 10.0, mka_path)
    assert count == 50
    raw = mka_path.read_bytes()
    seg_idx = raw.index(b"\x18\x53\x80\x67")
    vint_bytes = raw[seg_idx + 4 : seg_idx + 12]
    patched_len = int.from_bytes(vint_bytes, "big") & ((1 << 56) - 1)
    assert patched_len == len(raw) - (seg_idx + 12)

    # 2. Verify DirectStreamRecorder offloads writes and handles concurrent push + stop cleanly
    rec = sm.DirectStreamRecorder()
    remux_calls: list[tuple[Path, Path | None, Path]] = []

    def _fake_remux(_ff, ts_path, mka_p, out_p, **_kw):
        assert ts_path.is_file() and ts_path.stat().st_size > 0
        remux_calls.append((ts_path, mka_p, out_p))
        out_p.write_bytes(b"ftypmp42")
        return True, "ok"

    with patch.object(sm, "_remux_ts_and_mka_to_mp4", side_effect=_fake_remux):
        ok, _ = rec.start(tmp_path / "caps", Path("ffmpeg.exe"))
        assert ok is True

        def _producer() -> None:
            for i in range(40):
                rec.push_video(b"\x00\x00\x00\x01\x26\x01\xAF" + bytes([i]), i == 0, 100.0 + i * 0.016)
                rec.push_audio(b"\x11\x22\x33\x44", 100.0 + i * 0.016)

        t = threading.Thread(target=_producer)
        t.start()
        t.join(timeout=5.0)
        out = rec.stop()
        assert out is not None and out.is_file()
        assert len(remux_calls) == 1
        assert remux_calls[0][1] is not None  # MKA audio stream was muxed


def test_mdns_booster_suppresses_goodbye_when_predicate_false() -> None:
    from unittest.mock import patch
    import discovery_helper as dh

    booster = dh.MdnsDiscoveryBooster()
    booster._packets_by_ip = {"192.168.1.10": [b"\x00" * 20]}
    booster._target_ips = ["192.168.1.10"]
    sent: list[tuple[str, list[bytes]]] = []

    with patch.object(booster, "_send_packets", side_effect=lambda ip, pkts: sent.append((ip, pkts))):
        booster.stop(send_goodbye=True, should_send_goodbye=lambda: False)
    assert sent == []


def test_verify_uxplay_rejects_gui_wrapper_and_lazy_crash_stream(tmp_path: Path) -> None:
    import io
    import pytest
    import engine_installer
    import importlib.util

    fake_gui = tmp_path / "uxplay-windows.exe"
    fake_gui.write_bytes(b"MZ")
    ok, msg = engine_installer.verify_uxplay_binary(fake_gui)
    assert ok is False
    assert "CLI flags" in msg

    spec = importlib.util.spec_from_file_location("airplay_pyw_mod", Path(__file__).resolve().parent.parent / "AirPlay.pyw")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    log_file = tmp_path / "crash.log"
    stream = mod._LazyCrashStream(log_file)
    assert stream.writable() is True
    assert stream.readable() is False
    assert stream.closed is False
    assert not log_file.exists()
    stream.buffer.write(b"hello bytes\n")
    assert log_file.read_text(encoding="utf-8") == "hello bytes\n"
    with pytest.raises(io.UnsupportedOperation):
        stream.fileno()
    stream.close()
    assert stream.closed is True


def test_app_lifecycle_finalize_idempotent_and_record_start_race() -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch
    import app

    # 1. _finalize_stopped_state is provably once per worker generation
    dummy = SimpleNamespace(
        _worker_gen=3,
        _finalized_worker_gen=-1,
        _stopping_worker=True,
        toggle_btn=MagicMock(),
        _current_pid=1234,
        _fullscreen_mgr=MagicMock(),
        _unregister_video_hotkeys=MagicMock(),
        _update_fullscreen_btn_ui=MagicMock(),
        _live_fps=60.0,
        _active_ips=["192.168.1.5"],
        _active_airplay_port=7101,
        _set_controls_locked=MagicMock(),
        _apply_status_pill=MagicMock(),
        _sync_transport_ui=MagicMock(),
        _refresh_diagnostics=MagicMock(),
        _restart_after_stop=False,
    )
    app.AirPlayReceiverWindow._finalize_stopped_state(dummy, 3)
    app.AirPlayReceiverWindow._finalize_stopped_state(dummy, 3)
    assert dummy._refresh_diagnostics.call_count == 1
    assert dummy._stopping_worker is False

    # 2. _on_record_start_done when receiver is gone stops recorder via RecordStopWorker + connects completed
    fake_rec = MagicMock()
    created_workers: list[MagicMock] = []

    def _fake_stop_worker(rec, parent):
        w = MagicMock()
        w.rec = rec
        created_workers.append(w)
        return w

    dummy_rec = SimpleNamespace(
        _shutting_down=False,
        _stopping_worker=True,
        _worker=None,
        record_btn=MagicMock(),
        _record_stop_worker=None,
        _attach_worker_cleanup=MagicMock(),
        _on_record_stop_done=MagicMock(),
        _reset_recording_ui=MagicMock(),
        _begin_recording_ui=MagicMock(),
    )
    with patch.object(app, "RecordStopWorker", side_effect=_fake_stop_worker):
        app.AirPlayReceiverWindow._on_record_start_done(dummy_rec, fake_rec, True, "started")
    assert len(created_workers) == 1
    assert created_workers[0].rec is fake_rec
    created_workers[0].completed.connect.assert_called_once_with(dummy_rec._on_record_stop_done)
    created_workers[0].start.assert_called_once()
    dummy_rec._begin_recording_ui.assert_not_called()
