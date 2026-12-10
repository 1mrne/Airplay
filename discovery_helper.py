"""AirPlay discovery reliability helpers: Wi-Fi MAC, fixed ports, active mDNS booster, and WinRT BLE beacon."""

from __future__ import annotations

import ipaddress
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional, Union

from network_doctor import get_fast_network_snapshot


def get_wifi_mac() -> Optional[str]:
    """Return the active Wi-Fi adapter MAC address in AA:BB:CC:DD:EE:FF format."""
    return get_fast_network_snapshot().wifi_mac


def _port_triple_free(base_port: int) -> bool:
    """Return True if TCP and UDP ports base, base+1, base+2 can all be bound."""
    for port in (base_port, base_port + 1, base_port + 2):
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            try:
                with socket.socket(socket.AF_INET, kind) as s:
                    s.bind(("0.0.0.0", port))
            except OSError:
                return False
    return True


def pick_fixed_port_triple(preferred: int = 7100) -> int:
    """Choose a deterministic AirPlay port triple (default 7100 -> 7100/7101/7102)."""
    for candidate in (preferred, 7110, 7120, 7130, 7140):
        if _port_triple_free(candidate):
            return candidate
    return preferred


def _build_mdns_query(service_name: str) -> bytes:
    hdr = struct.pack("!HHHHHH", 0, 0, 1, 0, 0, 0)
    qname = (
        b"".join(bytes([len(part)]) + part.encode("utf-8") for part in service_name.strip(".").split("."))
        + b"\x00"
    )
    return hdr + qname + struct.pack("!HH", 12, 0x0001)  # PTR, QM


def _decode_dns_name(pkt: bytes, off: int) -> tuple[str, int]:
    labels: list[str] = []
    jumped = False
    orig_off = off
    seen: set[int] = set()
    while off < len(pkt) and off not in seen:
        seen.add(off)
        ln = pkt[off]
        if ln == 0:
            off += 1
            break
        if (ln & 0xC0) == 0xC0:
            if off + 1 >= len(pkt):
                break
            ptr = ((ln & 0x3F) << 8) | pkt[off + 1]
            if not jumped:
                orig_off = off + 2
            off = ptr
            jumped = True
        else:
            labels.append(pkt[off + 1 : off + 1 + ln].decode("utf-8", "replace"))
            off += 1 + ln
    return ".".join(labels), (orig_off if jumped else off)


def _matches_airplay_instance(dns_name: str, receiver_name: str) -> bool:
    name_l = dns_name.strip(".").lower()
    rc_l = receiver_name.strip().lower()
    if not name_l or not rc_l:
        return False
    if name_l.endswith("._airplay._tcp.local"):
        inst = name_l[: -len("._airplay._tcp.local")]
        return inst == rc_l or inst.startswith(f"{rc_l} (")
    if name_l.endswith("._raop._tcp.local"):
        label = name_l[: -len("._raop._tcp.local")]
        inst = label.split("@", 1)[1] if "@" in label else label
        return inst == rc_l or inst.startswith(f"{rc_l} (")
    return False


def _inspect_mdns_response(
    pkt: bytes, receiver_name: str
) -> tuple[bool, bool, bool, Optional[int], set[str]]:
    if len(pkt) < 12:
        return False, False, False, None, set()
    _id, flags, qd, an, ns, ar = struct.unpack("!HHHHHH", pkt[:12])
    if not (flags & 0x8000):
        return False, False, False, None, set()
    off = 12
    for _ in range(qd):
        if off >= len(pkt):
            break
        _, off = _decode_dns_name(pkt, off)
        off += 4

    has_airplay = False
    has_raop = False
    airplay_port: Optional[int] = None
    raop_port: Optional[int] = None
    a_ips: set[str] = set()

    for _ in range(an + ns + ar):
        if off >= len(pkt):
            break
        owner, off = _decode_dns_name(pkt, off)
        if off + 10 > len(pkt):
            break
        rtype, _rclass, _ttl, rdlen = struct.unpack("!HHIH", pkt[off : off + 10])
        rdata_off = off + 10
        if rdata_off + rdlen > len(pkt):
            break

        if rtype == 12:  # PTR
            target, _ = _decode_dns_name(pkt, rdata_off)
            if _matches_airplay_instance(target, receiver_name):
                tl = target.strip(".").lower()
                if tl.endswith("._airplay._tcp.local"):
                    has_airplay = True
                elif tl.endswith("._raop._tcp.local"):
                    has_raop = True
        elif rtype == 33 and rdlen >= 6:  # SRV
            if _matches_airplay_instance(owner, receiver_name):
                _, _, port = struct.unpack("!HHH", pkt[rdata_off : rdata_off + 6])
                ol = owner.strip(".").lower()
                if ol.endswith("._airplay._tcp.local"):
                    has_airplay = True
                    airplay_port = port
                elif ol.endswith("._raop._tcp.local"):
                    has_raop = True
                    raop_port = port
        elif rtype == 16:  # TXT
            if _matches_airplay_instance(owner, receiver_name):
                ol = owner.strip(".").lower()
                if ol.endswith("._airplay._tcp.local"):
                    has_airplay = True
                elif ol.endswith("._raop._tcp.local"):
                    has_raop = True
        elif rtype == 1 and rdlen == 4:  # A
            a_ips.add(socket.inet_ntoa(pkt[rdata_off : rdata_off + 4]))

        off = rdata_off + rdlen

    srv_port = airplay_port if airplay_port is not None else raop_port
    return (has_airplay or has_raop), has_airplay, has_raop, srv_port, a_ips


def _extract_srv_port(pkt: bytes, needle: str) -> Optional[int]:
    return _inspect_mdns_response(pkt, needle)[3]


def _zero_ttl_goodbye(pkt: bytes) -> bytes:
    """Return a copy of an mDNS response packet with all answer/additional TTLs set to 0."""
    if len(pkt) < 12:
        return pkt
    buf = bytearray(pkt)
    _id, flags, qd, an, ns, ar = struct.unpack("!HHHHHH", pkt[:12])
    if not (flags & 0x8000):
        return pkt
    off = 12
    for _ in range(qd):
        if off >= len(pkt):
            break
        _, off = _decode_dns_name(pkt, off)
        off += 4
    for _ in range(an + ns + ar):
        if off >= len(pkt):
            break
        _, off = _decode_dns_name(pkt, off)
        if off + 10 > len(pkt):
            break
        rtype, _rclass, _ttl, rdlen = struct.unpack("!HHIH", pkt[off : off + 10])
        if off + 10 + rdlen > len(pkt):
            break
        if rtype != 41:
            struct.pack_into("!I", buf, off + 4, 0)
        off += 10 + rdlen
    return bytes(buf)


@dataclass
class MdnsProbeResult:
    verified: bool
    srv_port: Optional[int]
    packets: list[bytes]


def _normalize_target_ips(target_ips: Union[str, list[str], tuple[str, ...]]) -> list[str]:
    if isinstance(target_ips, str):
        raw = [target_ips]
    else:
        raw = list(target_ips)
    out: list[str] = []
    seen: set[str] = set()
    for ip in raw:
        clean = str(ip or "").strip()
        if not clean or clean == "Unavailable" or clean in seen:
            continue
        seen.add(clean)
        out.append(clean)
    return out


def probe_mdns_service(
    receiver_name: str,
    target_ip: str,
    timeout_s: float = 0.6,
    accepted_ips: Optional[set[str]] = None,
    stop_event: Optional[threading.Event] = None,
) -> MdnsProbeResult:
    """Query local Bonjour on target_ip for _airplay._tcp and _raop._tcp matching receiver_name."""
    if not target_ip or target_ip == "Unavailable":
        return MdnsProbeResult(False, None, [])

    captured: list[bytes] = []
    seen_hashes: set[bytes] = set()
    srv_port: Optional[int] = None
    has_airplay = False
    has_raop = False
    allowed = accepted_ips if accepted_ips is not None else {target_ip}

    sock: Optional[socket.socket] = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((target_ip, 5353))
        mreq = struct.pack("4s4s", socket.inet_aton("224.0.0.251"), socket.inet_aton(target_ip))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(target_ip))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        sock.settimeout(0.15)

        for svc in ("_airplay._tcp.local", "_raop._tcp.local"):
            if stop_event is not None and stop_event.is_set():
                return MdnsProbeResult(False, None, [])
            sock.sendto(_build_mdns_query(svc), ("224.0.0.251", 5353))

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                break
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            if addr[0] not in allowed:
                continue
            matched, pkt_airplay, pkt_raop, port, a_ips = _inspect_mdns_response(data, receiver_name)
            if not matched:
                continue
            if a_ips and target_ip not in a_ips:
                continue
            if data not in seen_hashes:
                seen_hashes.add(data)
                captured.append(data)
            has_airplay |= pkt_airplay
            has_raop |= pkt_raop
            if port is not None:
                srv_port = port
            if has_airplay and has_raop and srv_port is not None:
                break
    except Exception:
        pass
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    return MdnsProbeResult(bool(captured), srv_port, captured)


class MdnsDiscoveryBooster:
    """Keeps iOS AirPlay discovery warm across USB-C and Wi-Fi by re-announcing Bonjour's exact packets."""

    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._burst_event = threading.Event()
        self._paused = False
        self._thread: Optional[threading.Thread] = None
        self._packets_by_ip: dict[str, list[bytes]] = {}
        self._target_ips: list[str] = []
        self._receiver_name: str = ""
        self._on_status: Optional[Callable[[bool, Optional[int], str], None]] = None
        self._lock = threading.Lock()
        self._generation = 0

    @property
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(
        self,
        receiver_name: str,
        target_ips: Union[str, list[str]],
        on_status: Optional[Callable[[bool, Optional[int], str], None]] = None,
    ) -> None:
        self.stop()
        ips = _normalize_target_ips(target_ips)
        stop_event = threading.Event()
        burst_event = threading.Event()
        with self._lock:
            self._stop_event = stop_event
            self._burst_event = burst_event
            self._paused = False
            self._receiver_name = receiver_name
            self._on_status = on_status
            self._target_ips = ips
            self._packets_by_ip = {}
            self._generation += 1
            generation = self._generation

        if not ips:
            return

        self._thread = threading.Thread(
            target=self._run_loop,
            args=(receiver_name, on_status, stop_event, burst_event, generation),
            daemon=True,
            name="MdnsDiscoveryBooster",
        )
        self._thread.start()

    def update_ips(self, new_ips: Union[str, list[str]]) -> None:
        """Dynamically add/remove boosted interfaces (e.g. USB-C Hotspot hot-plugged mid-session)."""
        normalized = _normalize_target_ips(new_ips)
        removed_packets: list[tuple[str, list[bytes]]] = []
        changed = False
        with self._lock:
            old_set = set(self._target_ips)
            new_set = set(normalized)
            if self._target_ips != normalized:
                changed = True
            for old_ip in self._target_ips:
                if old_ip not in new_set:
                    pkts = self._packets_by_ip.pop(old_ip, [])
                    if pkts:
                        removed_packets.append((old_ip, pkts))
            self._target_ips = normalized
            burst_ev = self._burst_event

        for rem_ip, pkts in removed_packets:
            self._send_packets(rem_ip, [_zero_ttl_goodbye(p) for p in pkts])

        if changed or (set(normalized) - old_set):
            burst_ev.set()

    def set_paused(self, paused: bool) -> None:
        """Pause periodic re-announcements while an iPhone is actively streaming."""
        self._paused = paused

    def trigger_burst(self) -> None:
        """Immediately send a fresh burst of mDNS announcements on all active interfaces."""
        with self._lock:
            burst_ev = self._burst_event
        burst_ev.set()

    def stop(
        self,
        send_goodbye: bool = True,
        should_send_goodbye: Optional[Callable[[], bool]] = None,
    ) -> None:
        with self._lock:
            stop_ev = self._stop_event
            burst_ev = self._burst_event
            thread = self._thread
            self._thread = None
            self._generation += 1
        stop_ev.set()
        burst_ev.set()
        if thread and thread.is_alive():
            thread.join(timeout=2.5)

        # Send goodbye (TTL=0) on every active interface so iPhones immediately clear stale entries
        with self._lock:
            items = list(self._packets_by_ip.items())
            self._packets_by_ip = {}
            self._target_ips = []
        if send_goodbye and (should_send_goodbye is None or should_send_goodbye()):
            for ip, packets in items:
                if packets and ip and ip != "Unavailable":
                    self._send_packets(ip, [_zero_ttl_goodbye(p) for p in packets])

    def _send_packets(self, target_ip: str, packets: list[bytes]) -> None:
        if not packets or not target_ip or target_ip == "Unavailable":
            return
        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((target_ip, 5353))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(target_ip))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            for pkt in packets:
                sock.sendto(pkt, ("224.0.0.251", 5353))
        except Exception:
            pass
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass

    def _probe_missing_ips(
        self,
        receiver_name: str,
        ips: list[str],
        accepted_ips: set[str],
        timeout_s: float,
        stop_event: threading.Event,
        generation: int,
    ) -> tuple[bool, Optional[int]]:
        srv_port: Optional[int] = None
        any_verified = False
        for ip in ips:
            if stop_event.is_set():
                break
            with self._lock:
                if generation != self._generation:
                    break
                existing = self._packets_by_ip.get(ip)
            if existing:
                any_verified = True
                continue
            res = probe_mdns_service(
                receiver_name,
                ip,
                timeout_s=timeout_s,
                accepted_ips=accepted_ips,
                stop_event=stop_event,
            )
            if res.verified:
                any_verified = True
                if res.srv_port is not None:
                    srv_port = res.srv_port
                with self._lock:
                    if generation == self._generation and ip in self._target_ips:
                        self._packets_by_ip[ip] = list(res.packets)
        return any_verified, srv_port

    def _format_live_status(self, live_ips: list[str], srv_port: Optional[int]) -> str:
        port_txt = f":{srv_port}" if srv_port else ""
        joined = " + ".join(live_ips)
        return f"mDNS Live ({joined}{port_txt})"

    def _run_loop(
        self,
        receiver_name: str,
        on_status: Optional[Callable[[bool, Optional[int], str], None]],
        stop_event: threading.Event,
        burst_event: threading.Event,
        generation: int,
    ) -> None:
        # Minimal settle wait after UxPlay opens its socket (~50ms)
        if stop_event.wait(0.05):
            return

        srv_port: Optional[int] = None
        any_verified = False
        for attempt in range(3):
            if stop_event.is_set():
                return
            with self._lock:
                if generation != self._generation:
                    return
                ips = list(self._target_ips)
            if not ips:
                break
            any_verified, port = self._probe_missing_ips(
                receiver_name,
                ips,
                accepted_ips=set(ips),
                timeout_s=0.55,
                stop_event=stop_event,
                generation=generation,
            )
            if port is not None:
                srv_port = port
            with self._lock:
                if generation != self._generation:
                    return
                cached_count = len(self._packets_by_ip)
            if any_verified and cached_count >= len(ips):
                break
            if attempt < 2 and stop_event.wait(0.20):
                return

        with self._lock:
            if generation != self._generation or stop_event.is_set():
                return
            live_items = [(ip, list(pkts)) for ip, pkts in self._packets_by_ip.items() if pkts]
        if on_status:
            if live_items:
                on_status(True, srv_port, self._format_live_status([ip for ip, _ in live_items], srv_port))
            else:
                on_status(False, None, "mDNS Not Detected (Try Fix Firewall & Restart mDNS)")

        # Rapid 3-shot warm-up burst on all active links so iPhone lists the PC almost immediately
        if live_items and not stop_event.is_set():
            for ip, pkts in live_items:
                self._send_packets(ip, pkts)
            for delay in (0.12, 0.30):
                if stop_event.wait(delay):
                    return
                with self._lock:
                    if generation != self._generation:
                        return
                    cur_items = [(ip, list(pkts)) for ip, pkts in self._packets_by_ip.items() if pkts]
                for ip, pkts in cur_items:
                    self._send_packets(ip, pkts)

        # Keep advertising every 2.0s while waiting for an iPhone; back off missing-IP probes (2s..30s)
        probe_backoff = 2.0
        next_probe_at = 0.0
        while not stop_event.is_set():
            triggered = burst_event.wait(timeout=2.0)
            burst_event.clear()
            if stop_event.is_set():
                break

            with self._lock:
                if generation != self._generation:
                    return
                ips = list(self._target_ips)
                missing_ips = [ip for ip in ips if not self._packets_by_ip.get(ip)]

            now_mono = time.monotonic()
            if missing_ips and (triggered or now_mono >= next_probe_at):
                newly_ok, port = self._probe_missing_ips(
                    receiver_name,
                    missing_ips,
                    accepted_ips=set(ips),
                    timeout_s=0.55,
                    stop_event=stop_event,
                    generation=generation,
                )
                if port is not None:
                    srv_port = port
                if newly_ok:
                    probe_backoff = 2.0
                    next_probe_at = 0.0
                    if on_status and not stop_event.is_set():
                        with self._lock:
                            if generation != self._generation:
                                return
                            live_ips = [ip for ip, pkts in self._packets_by_ip.items() if pkts]
                        if live_ips:
                            on_status(True, srv_port, self._format_live_status(live_ips, srv_port))
                else:
                    next_probe_at = time.monotonic() + probe_backoff
                    probe_backoff = min(30.0, probe_backoff * 2.0)
            elif not missing_ips:
                probe_backoff = 2.0
                next_probe_at = 0.0

            with self._lock:
                if generation != self._generation:
                    return
                items = [(ip, list(pkts)) for ip, pkts in self._packets_by_ip.items() if pkts]

            if items and (triggered or not self._paused):
                for ip, pkts in items:
                    self._send_packets(ip, pkts)
                if triggered and not stop_event.wait(0.15):
                    for ip, pkts in items:
                        self._send_packets(ip, pkts)


class BleDiscoveryBeacon:
    """Publishes Apple AirPlay Service-Discovery BLE beacons via Windows WinRT."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._publisher = None
        self._status_token = None
        self._active = False
        self._status_text = "Off"
        self._current_target: Optional[tuple[str, int]] = None

    @property
    def status_text(self) -> str:
        with self._lock:
            return self._status_text

    def start(
        self,
        wifi_ip: str,
        airplay_port: int,
        on_status: Optional[Callable[[str], None]] = None,
    ) -> None:
        with self._lock:
            already_same = (
                self._active
                and self._publisher is not None
                and self._current_target == (wifi_ip, airplay_port)
            )
            cur_status = self._status_text
        if already_same:
            if on_status:
                on_status(cur_status)
            return
        self.stop()
        if not wifi_ip or wifi_ip == "Unavailable" or not (1 <= airplay_port <= 65535):
            with self._lock:
                self._status_text = "Unavailable (No Wi-Fi IP)"
                cur_status = self._status_text
            if on_status:
                on_status(cur_status)
            return

        try:
            import winrt.windows.devices.bluetooth.advertisement as ble_adv
            import winrt.windows.storage.streams as streams
        except ImportError:
            with self._lock:
                self._status_text = "Unavailable (WinRT BLE not installed)"
                cur_status = self._status_text
            if on_status:
                on_status(cur_status)
            return

        try:
            # Apple Continuity AirPlay Target Presence: type=0x09, len=0x08, flags=0x13, seed=0x30
            mfg_data = bytearray([0x09, 0x08, 0x13, 0x30])
            mfg_data.extend(ipaddress.IPv4Address(wifi_ip).packed)
            mfg_data.extend(airplay_port.to_bytes(2, "big"))

            writer = streams.DataWriter()
            writer.write_bytes(mfg_data)
            manufacturer_data = ble_adv.BluetoothLEManufacturerData()
            manufacturer_data.company_id = 0x004C
            manufacturer_data.data = writer.detach_buffer()

            advertisement = ble_adv.BluetoothLEAdvertisement()
            advertisement.manufacturer_data.append(manufacturer_data)

            publisher = ble_adv.BluetoothLEAdvertisementPublisher(advertisement)

            def _on_changed(_sender, args) -> None:
                with self._lock:
                    if self._publisher is not publisher:
                        return
                    st = args.status.name
                    err = getattr(args.error, "name", "")
                    if st == "STARTED":
                        self._active = True
                        self._status_text = f"Broadcasting ({wifi_ip}:{airplay_port})"
                    elif err == "RESOURCE_IN_USE":
                        self._active = False
                        self._status_text = "Busy (BT adapter in use)"
                    elif st == "ABORTED":
                        self._active = False
                        self._status_text = f"Aborted ({err or 'BT Off'})"
                    elif st == "STOPPED":
                        self._active = False
                        self._status_text = "Off"
                    else:
                        self._status_text = f"Starting ({st.title()})"
                    status_txt = self._status_text
                if on_status:
                    on_status(status_txt)

            token = publisher.add_status_changed(_on_changed)
            with self._lock:
                self._publisher = publisher
                self._status_token = token
                self._current_target = (wifi_ip, airplay_port)
                self._status_text = "Starting..."
            if on_status:
                on_status("Starting...")
            publisher.start()
        except Exception as exc:
            with self._lock:
                self._publisher = None
                self._status_token = None
                self._active = False
                self._current_target = None
                self._status_text = f"Unavailable ({exc})"
                cur_status = self._status_text
            if on_status:
                on_status(cur_status)

    def stop(self) -> None:
        with self._lock:
            pub = self._publisher
            token = self._status_token
            self._publisher = None
            self._status_token = None
            self._active = False
            self._current_target = None
            self._status_text = "Off"
        if pub is not None:
            if token is not None:
                try:
                    pub.remove_status_changed(token)
                except Exception:
                    pass
            try:
                pub.stop()
            except Exception:
                pass
