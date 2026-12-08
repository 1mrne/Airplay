"""Unit test suite for PC AirPlay Studio."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import app as airplay_app
import capture_manager
import discovery_helper
import engine_installer
import network_doctor
import usb_quicktime_backend
import uxplay_backend
import win32_helpers


def _make_rtp_packet(
    seq: int,
    timestamp: int,
    payload: bytes,
    *,
    marker: int = 0,
    pt: int = 96,
    ssrc: int = 0x12345678,
) -> bytes:
    header = struct.pack(
        "!BBHII",
        0x80,
        ((marker & 1) << 7) | (pt & 0x7F),
        seq & 0xFFFF,
        timestamp & 0xFFFFFFFF,
        ssrc,
    )
    return header + payload


def _encode_dns_name(name: str) -> bytes:
    parts = [p.encode("utf-8") for p in name.strip(".").split(".") if p]
    return b"".join(bytes([len(p)]) + p for p in parts) + b"\x00"


def _build_mdns_test_response(
    instance_name: str = "MyStudio",
    port: int = 7101,
    ip: str = "192.168.1.50",
) -> bytes:
    svc_airplay = "_airplay._tcp.local"
    inst_airplay = f"{instance_name}.{svc_airplay}"
    host_name = "testhost.local"

    header = struct.pack("!HHHHHH", 0, 0x8400, 0, 3, 0, 1)

    ptr_rdata = _encode_dns_name(inst_airplay)
    ptr_rr = _encode_dns_name(svc_airplay) + struct.pack("!HHIH", 12, 1, 120, len(ptr_rdata)) + ptr_rdata

    srv_rdata = struct.pack("!HHH", 0, 0, port) + _encode_dns_name(host_name)
    srv_rr = _encode_dns_name(inst_airplay) + struct.pack("!HHIH", 33, 1, 120, len(srv_rdata)) + srv_rdata

    a_rdata = socket.inet_aton(ip)
    a_rr = _encode_dns_name(host_name) + struct.pack("!HHIH", 1, 1, 120, len(a_rdata)) + a_rdata

    opt_rr = b"\x00" + struct.pack("!HHIH", 41, 1440, 0, 0)
    return header + ptr_rr + srv_rr + a_rr + opt_rr


class Win32HelpersTests(unittest.TestCase):
    def test_boost_current_thread_priority_succeeds_on_64bit(self) -> None:
        self.assertTrue(win32_helpers.boost_current_thread_priority(1))
        self.assertTrue(win32_helpers.boost_current_thread_priority(0))

    def test_is_tcp_port_listening_ipv4_and_ipv6(self) -> None:
        my_pid = os.getpid()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s4:
            s4.bind(("127.0.0.1", 0))
            s4.listen(1)
            p4 = s4.getsockname()[1]
            self.assertTrue(win32_helpers.is_tcp_port_listening(p4, pid=my_pid))
            self.assertFalse(win32_helpers.is_tcp_port_listening(p4, pid=my_pid + 999999))
        self.assertFalse(win32_helpers.is_tcp_port_listening(p4, pid=my_pid))

        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s6:
            s6.bind(("::1", 0))
            s6.listen(1)
            p6 = s6.getsockname()[1]
            self.assertTrue(win32_helpers.is_tcp_port_listening(p6, pid=my_pid))
        self.assertFalse(win32_helpers.is_tcp_port_listening(p6, pid=my_pid))

    def test_terminate_processes_by_name_nonexistent(self) -> None:
        self.assertEqual(win32_helpers.terminate_processes_by_name("__nonexistent_airplay_test__.exe"), 0)


class HevcRtpReassemblerTests(unittest.TestCase):
    @staticmethod
    def _nal(nal_type: int, body: bytes = b"\xAA\xBB") -> bytes:
        return bytes([(nal_type & 0x3F) << 1, 0x01]) + body

    def test_clean_idr_and_cached_parameter_sets(self) -> None:
        r = usb_quicktime_backend.HevcRtpReassembler()
        vps = self._nal(32, b"\x01\x02")
        sps = self._nal(33, b"\x03\x04")
        pps = self._nal(34, b"\x05\x06")
        idr = self._nal(19, b"\x11\x22\x33")

        self.assertEqual(r.feed_packet(_make_rtp_packet(1, 1000, vps)), (None, False, None))
        self.assertEqual(r.feed_packet(_make_rtp_packet(2, 1000, sps)), (None, False, None))
        self.assertEqual(r.feed_packet(_make_rtp_packet(3, 1000, pps)), (None, False, None))
        au, need_pli, _codec = r.feed_packet(_make_rtp_packet(4, 1000, idr, marker=1))

        self.assertFalse(need_pli)
        self.assertFalse(r.waiting_for_key)
        self.assertEqual(r.cached_vps, vps)
        self.assertEqual(r.cached_sps, sps)
        self.assertEqual(r.cached_pps, pps)
        sc = usb_quicktime_backend.ANNEX_B_START_CODE
        self.assertEqual(au, sc + vps + sc + sps + sc + pps + sc + idr)

    def test_corrupted_mid_fu_does_not_poison_parameter_sets(self) -> None:
        r = usb_quicktime_backend.HevcRtpReassembler()
        good_vps = self._nal(32, b"\x01")
        good_sps = self._nal(33, b"\x02")
        good_pps = self._nal(34, b"\x03")
        good_idr = self._nal(19, b"\x04")

        for seq, nal, m in ((1, good_vps, 0), (2, good_sps, 0), (3, good_pps, 0), (4, good_idr, 1)):
            r.feed_packet(_make_rtp_packet(seq, 1000, nal, marker=m))

        # Frame 2 starts an FU-A fragment (NAL type 49, S=1, original type=1)
        fu_start = bytes([(49 << 1), 0x01, 0x80 | 1, 0xAA, 0xBB])
        r.feed_packet(_make_rtp_packet(5, 2000, fu_start, marker=0))

        # Drop seq=6, deliver seq=7 with FU end=1 carrying 0x40/0x42/0x44 slice bytes
        fu_end_poison = bytes([(49 << 1), 0x01, 0x40 | 1, 0x40, 0x01, 0x99])
        au, need_pli, _ = r.feed_packet(_make_rtp_packet(7, 2000, fu_end_poison, marker=0))
        self.assertIsNone(au)
        self.assertTrue(r.au_corrupt)

        # Follow-up bogus single packets inside the corrupted AU carrying VPS/SPS/PPS NAL headers
        bogus_vps = bytes([0x40, 0x01, 0xFF, 0xEE])
        bogus_sps = bytes([0x42, 0x01, 0xFF, 0xEE])
        bogus_pps = bytes([0x44, 0x01, 0xFF, 0xEE])
        r.feed_packet(_make_rtp_packet(8, 2000, bogus_vps, marker=0))
        r.feed_packet(_make_rtp_packet(9, 2000, bogus_sps, marker=0))
        au, need_pli, _ = r.feed_packet(_make_rtp_packet(10, 2000, bogus_pps, marker=1))

        self.assertIsNone(au)
        self.assertTrue(need_pli)
        self.assertTrue(r.waiting_for_key)
        self.assertEqual(r.cached_vps, good_vps)
        self.assertEqual(r.cached_sps, good_sps)
        self.assertEqual(r.cached_pps, good_pps)

    def test_lost_marker_does_not_drop_next_clean_idr(self) -> None:
        r = usb_quicktime_backend.HevcRtpReassembler()
        vps = self._nal(32, b"\x01")
        sps = self._nal(33, b"\x02")
        pps = self._nal(34, b"\x03")
        idr = self._nal(20, b"\x77")

        # Frame 1 drops its marker=1 packet (seq=2 missing)
        r.feed_packet(_make_rtp_packet(1, 1000, self._nal(1, b"\x55"), marker=0))

        # Frame 2 starts on a new timestamp with seq=3..6 and delivers a clean IDR (without marker loss)
        r.feed_packet(_make_rtp_packet(3, 2000, vps, marker=0))
        r.feed_packet(_make_rtp_packet(4, 2000, sps, marker=0))
        r.feed_packet(_make_rtp_packet(5, 2000, pps, marker=0))
        au, _need_pli, _ = r.feed_packet(_make_rtp_packet(6, 2000, idr, marker=1))

        self.assertIsNotNone(au)
        self.assertFalse(r.waiting_for_key)
        sc = usb_quicktime_backend.ANNEX_B_START_CODE
        self.assertEqual(au, sc + vps + sc + sps + sc + pps + sc + idr)

    def test_p_frames_while_waiting_for_key_request_pli_and_late_ignored(self) -> None:
        r = usb_quicktime_backend.HevcRtpReassembler()
        p_frame = self._nal(1, b"\x10\x20")
        au, need_pli, _ = r.feed_packet(_make_rtp_packet(10, 3000, p_frame, marker=1))
        self.assertIsNone(au)
        self.assertTrue(need_pli)

        # Duplicate / older sequence packet ignored
        self.assertEqual(r.feed_packet(_make_rtp_packet(10, 3000, p_frame, marker=1)), (None, False, None))
        self.assertEqual(r.feed_packet(_make_rtp_packet(9, 2500, p_frame, marker=1)), (None, False, None))


class DiscoveryHelperTests(unittest.TestCase):
    def test_inspect_mdns_response_and_zero_ttl_goodbye(self) -> None:
        pkt = _build_mdns_test_response(instance_name="MyStudio", port=7101, ip="192.168.1.50")
        matched, has_airplay, has_raop, srv_port, a_ips = discovery_helper._inspect_mdns_response(
            pkt, "MyStudio"
        )
        self.assertTrue(matched)
        self.assertTrue(has_airplay)
        self.assertFalse(has_raop)
        self.assertEqual(srv_port, 7101)
        self.assertEqual(a_ips, {"192.168.1.50"})

        goodbye = discovery_helper._zero_ttl_goodbye(pkt)
        # OPT RR (type 41) has UDP payload size/TTL field at the end preserved (last 6 bytes before rdlen=0)
        self.assertNotEqual(goodbye, pkt)
        # All normal RRs (PTR, SRV, A) now have TTL == 0 while OPT RR (type 41) stays unchanged
        self.assertEqual(goodbye[-10:], pkt[-10:])
        # Re-inspecting goodbye still parses validly
        matched2, _, _, port2, _ = discovery_helper._inspect_mdns_response(goodbye, "MyStudio")
        self.assertTrue(matched2)
        self.assertEqual(port2, 7101)

    def test_probe_missing_ips_forwards_accepted_ips_and_stop_event(self) -> None:
        booster = discovery_helper.MdnsDiscoveryBooster()
        booster._target_ips = ["192.168.1.10", "172.20.10.2"]
        booster._generation = 1
        stop_ev = threading.Event()
        seen_accepted: list[object] = []

        def fake_probe(name, ip, timeout_s=0.6, accepted_ips=None, stop_event=None):
            seen_accepted.append((ip, accepted_ips, stop_event is stop_ev))
            return discovery_helper.MdnsProbeResult(True, 7101, [b"pkt"])

        with patch.object(discovery_helper, "probe_mdns_service", side_effect=fake_probe):
            ok, port = booster._probe_missing_ips(
                "MyStudio",
                ["192.168.1.10"],
                accepted_ips={"192.168.1.10", "172.20.10.2"},
                timeout_s=0.5,
                stop_event=stop_ev,
                generation=1,
            )
        self.assertTrue(ok)
        self.assertEqual(port, 7101)
        self.assertEqual(seen_accepted[0][1], {"192.168.1.10", "172.20.10.2"})
        self.assertTrue(seen_accepted[0][2])

    def test_ble_beacon_starting_status_not_overwritten_by_sync_started(self) -> None:
        import winrt.windows.devices.bluetooth.advertisement as ble_adv

        statuses: list[str] = []

        class FakeStatus:
            def __init__(self, name: str) -> None:
                self.name = name

        class FakeArgs:
            def __init__(self, status_name: str, err_name: str = "NONE") -> None:
                self.status = FakeStatus(status_name)
                self.error = FakeStatus(err_name)

        class FakePublisher:
            def __init__(self, _adv) -> None:
                self._cb = None

            def add_status_changed(self, cb):
                self._cb = cb
                return 1

            def remove_status_changed(self, _tok) -> None:
                pass

            def start(self) -> None:
                # Immediately deliver STARTED synchronously inside start()
                self._cb(self, FakeArgs("STARTED"))

            def stop(self) -> None:
                pass

        with patch.object(ble_adv, "BluetoothLEAdvertisementPublisher", FakePublisher):
            beacon = discovery_helper.BleDiscoveryBeacon()
            beacon.start("192.168.1.25", 7101, on_status=statuses.append)
            beacon.stop()

        self.assertEqual(statuses, ["Starting...", "Broadcasting (192.168.1.25:7101)"])


class NetworkDoctorAndInstallerTests(unittest.TestCase):
    def test_parse_ipconfig_skips_apipa_and_detects_usb_and_tailscale(self) -> None:
        sample = """
Windows IP Configuration

Unknown adapter Tailscale:

   Description . . . . . . . . . . . : Tailscale Tunnel
   IPv4 Address. . . . . . . . . . . : 100.80.12.34(Preferred)

Ethernet adapter Ethernet 3:

   Description . . . . . . . . . . . : Apple Mobile Device Ethernet
   Physical Address. . . . . . . . . : 02-11-22-33-44-55
   IPv4 Address. . . . . . . . . . . : 172.20.10.2(Preferred)

Wireless LAN adapter Wi-Fi:

   Description . . . . . . . . . . . : Intel(R) Wi-Fi 6
   Physical Address. . . . . . . . . : AA-BB-CC-DD-EE-FF
   Autoconfiguration IPv4 Address. . : 169.254.12.34(Preferred)
   IPv4 Address. . . . . . . . . . . : 192.168.1.88(Preferred)
"""
        fake_res = subprocess.CompletedProcess(["ipconfig", "/all"], 0, stdout=sample, stderr="")
        with patch.object(network_doctor.subprocess, "run", return_value=fake_res):
            snap = network_doctor._parse_ipconfig_all()

        self.assertEqual(snap.wifi_ip, "192.168.1.88")
        self.assertEqual(snap.wifi_mac, "AA:BB:CC:DD:EE:FF")
        self.assertTrue(snap.tailscale_active)
        self.assertTrue(snap.usb_link.connected)
        self.assertEqual(snap.usb_link.ipv4, "172.20.10.2")

    def test_build_doctor_ps_script_security_and_profiles(self) -> None:
        tricky_path = r"C:\Users\O'Connor\It’s $Test\uxplay.exe"
        script = network_doctor._build_doctor_ps_script(tricky_path)
        self.assertNotIn("-Profile Any", script)
        self.assertIn("-Profile Private,Domain", script)
        self.assertIn("-Program $exePath", script)
        self.assertIn("mDNSResponder", script)
        self.assertIn("if ($hadError) { exit 1 }", script)
        self.assertNotIn(tricky_path, script)

    def test_build_uxplay_env_resets_registry_update_and_tracks_dll_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bin" / "uxplay"
            exe_dir = root / "bin"
            plugin_dir = root / "lib" / "gstreamer-1.0"
            exe_dir.mkdir(parents=True)
            plugin_dir.mkdir(parents=True)
            exe = exe_dir / "uxplay.exe"
            exe.write_bytes(b"exe")
            dll = plugin_dir / "libtest.dll"
            dll.write_bytes(b"dll1")

            with patch.dict(os.environ, {"GST_REGISTRY_UPDATE": "no"}, clear=False):
                env1 = engine_installer.build_uxplay_env(exe)
                self.assertEqual(env1["GST_REGISTRY_UPDATE"], "yes")

                reg = root / "gst-registry.bin"
                reg.write_bytes(b"\x00" * 12000)
                env2 = engine_installer.build_uxplay_env(exe)
                self.assertEqual(env2["GST_REGISTRY_UPDATE"], "no")

                # Adding a plugin DLL invalidates the stamp and re-enables registry update
                (plugin_dir / "libnew.dll").write_bytes(b"dll2")
                env3 = engine_installer.build_uxplay_env(exe)
                self.assertEqual(env3["GST_REGISTRY_UPDATE"], "yes")

    def test_validate_download_url(self) -> None:
        engine_installer._validate_download_url("https://github.com/leapbtw/uxplay-windows/releases")
        engine_installer._validate_download_url("https://objects.githubusercontent.com/some/asset")
        with self.assertRaises(ValueError):
            engine_installer._validate_download_url("http://github.com/insecure")
        with self.assertRaises(ValueError):
            engine_installer._validate_download_url("https://evil.example.com/payload.exe")


class CaptureManagerTests(unittest.TestCase):
    def test_find_airplay_window_returns_none_without_pid(self) -> None:
        self.assertIsNone(capture_manager.find_airplay_window(None))
        self.assertIsNone(capture_manager.find_airplay_window(0))

    def test_recording_session_fragmented_mp4_and_stderr_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cap_dir = Path(tmp)
            sess = capture_manager.RecordingSession(cap_dir)
            fake_win = capture_manager.WindowInfo(1, "D3D11", 0, 0, 1280, 720)
            captured_cmds: list[list[str]] = []
            procs: list[object] = []

            class FakeProc:
                def __init__(self, cmd: list[str]) -> None:
                    captured_cmds.append(cmd)
                    procs.append(self)
                    self.pid = 99999
                    self.returncode = None
                    self.stdin = None
                    self.stderr = iter(["gdigrab error: simulated failure\n"])

                def poll(self):
                    return self.returncode

                def wait(self, timeout=None):
                    return self.returncode

            with (
                patch.object(capture_manager, "find_airplay_window", return_value=fake_win),
                patch.object(capture_manager, "detect_desktop_audio_device", return_value=None),
                patch.object(capture_manager, "detect_ddagrab", return_value=False),
                patch.object(capture_manager, "detect_nvenc_h264", return_value=False),
                patch.object(capture_manager.subprocess, "Popen", side_effect=lambda cmd, **_kw: FakeProc(cmd)),
            ):
                ok, out_str = sess.start(Path("ffmpeg.exe"), 1234)
                self.assertTrue(ok)
                self.assertIn("+frag_keyframe+empty_moov+default_base_moof", captured_cmds[0])
                self.assertNotIn("+faststart", captured_cmds[0])
                # Simulate process dying after startup, create 0-byte stub, verify stop() cleans up
                procs[0].returncode = 1
                Path(out_str).write_bytes(b"")
                res = sess.stop()
                self.assertIsNone(res)
                self.assertFalse(Path(out_str).exists())
                self.assertIn("simulated failure", sess.last_error)


class UxPlayAndAppTests(unittest.TestCase):
    def test_uxplay_build_command_and_parse_line(self) -> None:
        cfg = uxplay_backend.UxPlayConfig(
            exe_path=Path(r"C:\ux\uxplay.exe"),
            receiver_name="Studio",
            preset_key="moonlight",
            resolution_key="4k_supersampled",
            decoder_key="d3d11",
            require_pin=True,
            restrict_devices=True,
            allowed_device_ids=["5E:62:16:32:23:C4"],
            base_port=7100,
            mac_address="76:CC:40:22:D6:97",
        )
        cmd = cfg.build_command(use_avdec=False)
        self.assertIn("-h265", cmd)
        self.assertIn("-pin", cmd)
        self.assertIn("-restrict", cmd)
        self.assertIn("5E:62:16:32:23:C4", cmd)
        self.assertIn("d3d11convert", cmd)

        worker = uxplay_backend.UxPlayWorker(cfg)
        ready_ports: list[int] = []
        pins: list[str] = []
        fps_vals: list[float] = []
        devices: list[tuple[str, str]] = []
        worker.server_ready.connect(ready_ports.append)
        worker.pin_detected.connect(pins.append)
        worker.fps_updated.connect(fps_vals.append)
        worker.device_seen.connect(lambda d, l: devices.append((d, l)))

        self.assertFalse(worker._parse_line("Initialized server socket(s)", use_avdec=False))
        self.assertEqual(ready_ports, [7101])
        self.assertFalse(worker._parse_line('*** CLIENT MUST NOW ENTER PIN = "4821" AS AIRPLAY PASSWORD', use_avdec=False))
        self.assertEqual(pins, ["4821"])
        self.assertFalse(worker._parse_line("clientFPSdata: 59.9 fps", use_avdec=False))
        self.assertEqual(fps_vals, [59.9])
        self.assertFalse(
            worker._parse_line(
                "connection request from Imrane (192.168.1.2) with deviceID = 5E:62:16:32:23:C4",
                use_avdec=False,
            )
        )
        self.assertEqual(devices, [("5E:62:16:32:23:C4", "Imrane")])
        self.assertTrue(worker._parse_line("gst_element_factory_make nvh264dec failed", use_avdec=False))

    def test_is_mac_device_id(self) -> None:
        self.assertTrue(airplay_app.is_mac_device_id("5E:62:16:32:23:C4"))
        self.assertFalse(airplay_app.is_mac_device_id("00008140-00162D310106801C"))

    def test_migrate_legacy_runtime_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp) / "repo"
            data_dir = Path(tmp) / "appdata"
            base_dir.mkdir()
            (base_dir / "config.json").write_text('{"receiver_name": "Test"}', encoding="utf-8")
            (base_dir / "uxplay.pem").write_text("-----BEGIN PRIVATE KEY-----\nABC\n", encoding="utf-8")

            with patch.object(airplay_app, "set_owner_only_acl") as mock_acl:
                airplay_app.migrate_legacy_runtime_files(base_dir=base_dir, data_dir=data_dir)

            self.assertFalse((base_dir / "config.json").exists())
            self.assertFalse((base_dir / "uxplay.pem").exists())
            self.assertTrue((data_dir / "config.json").is_file())
            self.assertTrue((data_dir / "uxplay.pem").is_file())
            mock_acl.assert_called_once_with(data_dir / "uxplay.pem")

    def test_direct_gstreamer_bridge_rejects_bad_property_error(self) -> None:
        bridge = usb_quicktime_backend.DirectGStreamerBridge(
            base_dir=PROJECT_DIR,
            uxplay_exe=None,
            decoder_key="nvdec",
            force_avdec=False,
            enable_audio=False,
            low_latency_audio=False,
            log_cb=lambda _m: None,
        )
        with self.assertRaises(RuntimeError):
            bridge._launch_pipeline("appsrc name=asrc ! fakesink nonexistent-prop=123", b"asrc")


if __name__ == "__main__":
    unittest.main()
