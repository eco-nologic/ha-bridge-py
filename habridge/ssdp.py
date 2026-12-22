"""SSDP/UPnP responder so Alexa discovers us as a Hue bridge.

The pure helpers (parse_headers, matches_search, build_response,
build_alive_notification) are unit-testable without touching a network. When a
matching M-SEARCH arrives we also push a throttled event to the in-memory feed
so the web UI can show that a device (typically an Echo) is discovering us.

Functions:
    parse_headers: Parse an SSDP text message into a lowercase-key dict.
    matches_search: True if an ST target is one we answer.
    build_response: Build the 200 OK reply bytes for an M-SEARCH.
    build_alive_notification: Build an ssdp:alive NOTIFY bytes payload.
    _interface_ipv4: IPv4 address of a network interface ("" on error).
    _join_multicast: Join the group, with a per-interface fallback for old
        kernels that reject INADDR_ANY membership (ENODEV).
    SSDPResponder: Thread listening for M-SEARCH probes and announcing us.
        __init__: Store config and set up throttle/stop state.
        start_socket: Create and bind the multicast UDP socket.
        run: Thread body: announce, then answer probes until stopped.
        _handle: Decode, match and reply to one datagram.
        _note_discovery: Emit a throttled discovery event per source IP.
        announce: Send one ssdp:alive multicast notification.
        stop: Signal the run loop to exit.
"""

import logging
import socket
import struct
import threading
import time

from .events import KIND_DISCOVERY, events

log = logging.getLogger("habridge.ssdp")

SSDP_MULTICAST_ADDR = "239.255.255.250"
SSDP_PORT = 1900

# Search targets we answer. Alexa probes for basic:1 and ssdp:all; some
# stacks spell the device URN with hyphens, so accept both spellings.
SEARCH_TARGETS = {
    "ssdp:all",
    "upnp:rootdevice",
    "urn:schemas-upnp-org:device:basic:1",
    "urn-schemas-upnp-org:device:basic:1",
    "schemas-upnp-org:device:basic:1",
    "urn:schemas-upnp-org:device:wanipconnection:1",
    "urn:schemas-upnp-org:service:wanipconnection:1",
}


def parse_headers(message: str) -> dict:
    """Parse an SSDP/HTTP-style message into a lowercase-key header dict."""
    headers = {}
    # Skip the request line (first segment) and blank/malformed lines.
    for line in message.split("\r\n")[1:]:
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        headers[key.strip().lower()] = value.strip()
    return headers


def matches_search(st: str) -> bool:
    """Return True if the ST search target is one we answer."""
    # Strip optional quotes and case before the lookup.
    return st.strip().strip('"').lower() in SEARCH_TARGETS


def build_response(location: str, usn: str, st: str = "urn:schemas-upnp-org:device:basic:1",
                   usn_value: str = "", bridge_id: str = "") -> bytes:
    """Build the raw bytes of a unicast 200 OK M-SEARCH response.

    Mirrors the Philips/IpBridge wire format the Echos accept (the old Java
    ha-bridge proved this exact shape pairs with Alexa): HOST header, the
    FreeRTOS SERVER string, a hue-bridgeid header and a USN (bare, or with
    the ::ST suffix the real firmware uses for basic:1/rootdevice probes).
    """
    lines = [
        "HTTP/1.1 200 OK",
        f"HOST: {SSDP_MULTICAST_ADDR}:{SSDP_PORT}",
        "CACHE-CONTROL: max-age=100",
        "EXT:",
        "SERVER: FreeRTOS/6.0.5, UPnP/1.0, IpBridge/1.17.0",
    ]
    if bridge_id:
        lines.append(f"hue-bridgeid: {bridge_id}")
    lines += [
        f"ST: {st}",
        f"USN: {usn_value or usn}",
        f"LOCATION: {location}",
        "",
        "",
    ]
    return "\r\n".join(lines).encode("utf-8")


def build_alive_notification(location: str, usn: str, bridge_id: str = "") -> bytes:
    """Build the raw bytes of an ssdp:alive multicast notification."""
    lines = [
        "NOTIFY * HTTP/1.1",
        f"HOST: {SSDP_MULTICAST_ADDR}:{SSDP_PORT}",
        "CACHE-CONTROL: max-age=100",
        "SERVER: FreeRTOS/6.0.5, UPnP/1.0, IpBridge/1.17.0",
        "NTS: ssdp:alive",
    ]
    if bridge_id:
        lines.append(f"hue-bridgeid: {bridge_id}")
    lines += [
        f"NT: {usn}",
        f"USN: {usn}",
        f"LOCATION: {location}",
        "",
        "",
    ]
    return "\r\n".join(lines).encode("utf-8")


def _interface_ipv4(name: str) -> str:
    """Return the IPv4 address of network interface ``name`` ("" on error)."""
    import fcntl

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = fcntl.ioctl(
            probe.fileno(), 0x8915, struct.pack("256s", name[:15].encode("utf-8"))
        )
        return socket.inet_ntoa(packed[20:24])
    except OSError:
        return ""
    finally:
        probe.close()


def _join_multicast(sock: socket.socket) -> None:
    """Join the SSDP multicast group, falling back to per-interface joins.

    Modern kernels accept an INADDR_ANY membership request ("join on every
    interface"); old ones (e.g. Raspbian Stretch) reject it with ENODEV, so
    we then enumerate the interfaces and join on each one individually.
    """
    try:
        mreq = struct.pack("4sl", socket.inet_aton(SSDP_MULTICAST_ADDR), socket.INADDR_ANY)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        return
    except OSError:
        pass
    joined = False
    try:
        names = [name for _index, name in socket.if_nameindex()]
    except (OSError, AttributeError):
        names = []
    for name in names:
        address = _interface_ipv4(name)
        if not address:
            continue
        try:
            # ip_mreq is two raw in_addr values (network byte order); pack
            # both as bytes so the layout is endian-safe.
            mreq = struct.pack("4s4s", socket.inet_aton(SSDP_MULTICAST_ADDR),
                               socket.inet_aton(address))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            joined = True
        except OSError:
            continue
    if not joined:
        raise OSError("no interface could join the SSDP multicast group")


class SSDPResponder(threading.Thread):
    """Listens for M-SEARCH probes and answers them with our LOCATION."""

    def __init__(self, location: str, usn: str, bridge_id: str = "",
                 bind_port: int = SSDP_PORT,
                 announce_interval: int = 60, discovery_throttle: int = 60):
        """Store responder config and initialise throttle/stop state."""
        super().__init__(daemon=True)
        self.location = location
        self.usn = usn
        self.bridge_id = bridge_id
        self.bind_port = bind_port
        self.announce_interval = announce_interval
        # Minimum seconds between "discovery probe" events per source IP, so a
        # chatty Echo does not flood the event feed. Bounded dict keeps memory flat.
        self.discovery_throttle = discovery_throttle
        self._last_discovery: dict = {}
        self._stop = threading.Event()
        self._sock = None

    def start_socket(self) -> None:
        """Create, bind and join the SSDP multicast UDP socket."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        except OSError:
            pass
        sock.bind(("", self.bind_port))
        try:
            _join_multicast(sock)
        except OSError as exc:
            # Without a group join we still answer unicast M-SEARCH probes
            # aimed at our IP, so keep serving instead of killing the thread.
            log.warning("multicast join failed (%s); unicast probes only", exc)
        # 1s timeout so run() re-checks the stop flag regularly.
        sock.settimeout(1.0)
        self._sock = sock

    def run(self) -> None:
        """Thread body: announce once, then answer probes until stopped."""
        try:
            self.start_socket()
        except OSError as exc:
            log.warning("SSDP socket failed to start (%s); continuing without SSDP", exc)
            return

        self.announce()
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            self._handle(data, addr)

        try:
            self._sock.close()
        except OSError:
            pass

    def _handle(self, data: bytes, addr) -> None:
        """Decode one datagram; reply if it is a matching M-SEARCH."""
        try:
            message = data.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            return
        if not message.upper().startswith("M-SEARCH"):
            return
        headers = parse_headers(message)
        st = headers.get("st", "")
        if not matches_search(st):
            return
        # Answer like the Philips firmware: full USN suffix for basic:1 and
        # rootdevice probes, bare USN echoed for uuid probes.
        st_key = st.strip().strip('"').lower()
        if st_key == "upnp:rootdevice":
            response = build_response(self.location, self.usn, "upnp:rootdevice",
                                      usn_value=f"{self.usn}::upnp:rootdevice",
                                      bridge_id=self.bridge_id)
        elif st_key.startswith("uuid:"):
            response = build_response(self.location, self.usn, st.strip().strip('"'),
                                      bridge_id=self.bridge_id)
        else:
            # Real Philips bridges answer basic:1 searches with a capital-B
            # ST and the full USN suffix — HA PR #166156: that exact shape
            # is what current Echos accept.
            st_basic = "urn:schemas-upnp-org:device:Basic:1"
            response = build_response(self.location, self.usn, st_basic,
                                      usn_value=f"{self.usn}::{st_basic}",
                                      bridge_id=self.bridge_id)
        try:
            self._sock.sendto(response, addr)
        except OSError as exc:
            log.warning("failed to send SSDP response: %s", exc)
            return
        self._note_discovery(addr[0])

    def _note_discovery(self, ip: str) -> None:
        """Emit a throttled discovery event so the UI shows a probe was answered.

        Alexa re-probes every ~30s, so at most one event per source IP per
        ``discovery_throttle`` seconds is recorded. Stale IPs are pruned to keep
        the tracking dict bounded in memory.
        """
        now = time.monotonic()
        if len(self._last_discovery) > 64:
            cutoff = now - self.discovery_throttle
            self._last_discovery = {ip: t for ip, t in self._last_discovery.items() if t >= cutoff}
        if now - self._last_discovery.get(ip, 0.0) < self.discovery_throttle:
            return
        self._last_discovery[ip] = now
        events.emit(KIND_DISCOVERY, f"Discovery probe from {ip}")

    def announce(self) -> None:
        """Send one ssdp:alive notification to the multicast group."""
        if not self._sock:
            return
        try:
            self._sock.sendto(build_alive_notification(self.location, self.usn, self.bridge_id), (SSDP_MULTICAST_ADDR, SSDP_PORT))
        except OSError:
            pass

    def stop(self) -> None:
        """Signal the run loop to exit and close the socket."""
        self._stop.set()
