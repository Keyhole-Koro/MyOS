#!/usr/bin/env python3
"""End-to-end test for the network: the MyNet card, MyOS's IPv4 stack and the
ip, ping and udp programs, on machines wired together over host UDP.

1. Two machines, A (MAC 02:00:00:00:00:01, so 10.0.0.1) and B (:02, 10.0.0.2),
   each the other's peer: `ip` on both, `ping -c 3` each way, and on A
   `ping -c 1 10.0.0.9`, an address nobody answers for.
2. UDP both ways: `udp listen 7 -n 1` on one machine, `udp send <ip> 7 hello`
   on the other, then the other way round. Both cards' captures must hold the
   same frames, well formed, and the counters of `ip -s` must agree with them
   and with each card's exit report.
3. This script as A's peer, standing where tests/net/frames.unsafe.mln puts a
   Linux host (52:54:00:12:34:56, 10.0.0.2). The ARP request, echo request and
   datagram of that file must be answered byte for byte. Then come broken
   frames, each followed by an echo request whose answer must be the next
   thing A sends: A answers nothing broken, nor anything from an address no
   host can have. Unusual but sound frames are answered, TTL 0 among them.
   A gratuitous ARP moves 10.0.0.2 to a new MAC address, and A's next ping
   goes there. A port must go with the process that held it (Ctrl+C); three
   `udp listen -n 1` that each get an empty datagram must each end; one from
   port 0 is not answered. A ping that loses its second request times out
   and goes on (a second between requests at least), and `udp send` with no
   answer gives up. A burst of 200 echo requests fills the kernel's ring and
   overflows the card's queue; A must answer every request its card took and
   still answer after, and `ip` show the drops. Then the peer floods A as
   fast as one process can send: the kernel's clock must keep going, `ip`
   must finish, and `ping` to an address nobody answers for must say
   `unreachable` while the flood goes on. Every frame is counted once.
4. A machine with no network: `ip`, `ping` and `udp` say so.

Every machine boots its own copy of build/disk.img on free 127.0.0.1 ports,
in a folder of this run's own under build/tmp/net-e2e. The guest runs only
while a control request is served, so a thread per machine asks for
machine.run over and over while this script waits; a request from the test
goes before that thread's next run. Nothing here sleeps for the guest: it
looks at a Terminal again until the text it waits for is there, and waits
for each frame A sends. Only the burst has no last answer to wait for: the
script waits until A, running, has sent nothing for a second, and sends the
echo request after it up to three times. Each machine is ended by closing
its stdin, so that it prints its MyNet report. At the end, the run's
Terminal text, guest logs and captures replace those in qa/outputs/net-e2e.

Usage: net_e2e_test.py [--part pair|peer|nonet|all] [--verbose]
"""
from __future__ import annotations

import argparse
import queue
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from tools.project_paths import MYOS_DIR, REPO_ROOT  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mydomtester import MyOS, MyOSError, StrictModeError  # noqa: E402

FIRMWARE = REPO_ROOT / "build" / "firmware_linked.mbin"
DISK = REPO_ROOT / "build" / "disk.img"
KERNEL_MAP = REPO_ROOT / "build" / "kernel_linked.mbin.map"   # where the kernel in DISK keeps its globals
SCRATCH = REPO_ROOT / "build" / "tmp" / "net-e2e"
ARTIFACTS = REPO_ROOT / "qa" / "outputs" / "net-e2e"
FRAMES = MYOS_DIR / "tests" / "net" / "frames.unsafe.mln"
# This run's folder under SCRATCH: its disks, captures, Terminal text and
# logs, so that runs at the same time keep out of each other's way (main).
RUN = SCRATCH

A_MAC, B_MAC = bytes.fromhex("020000000001"), bytes.fromhex("020000000002")
A_IP = bytes([10, 0, 0, 1])
# Part 3's peer is the Linux host of frames.unsafe.mln.
HOST_MAC, HOST_IP = bytes.fromhex("525400123456"), bytes([10, 0, 0, 2])
BROADCAST = b"\xff" * 6
NEW_MAC = bytes.fromhex("52540012abcd")   # the MAC address 10.0.0.2 moves to (a gratuitous ARP)
OTHER_MAC = bytes.fromhex("020000000007")  # a card on the link that is not A
NOBODY_IP = bytes([10, 0, 0, 9])          # on A's network, and no one answers for it

RUN_SLICE_MS = 100        # one machine.run: the longest a request to that machine waits
POLL_S = 0.2              # between two looks at a Terminal
COMMAND_TIMEOUT_S = 60.0  # a whole command; `ping -c 3` takes about two seconds
FRAME_TIMEOUT_S = 10.0    # A's answer to a frame; it takes milliseconds
QUIET_S = 1.0             # A, running, sent nothing for this long: it has nothing left to answer
BURST = 200               # echo requests at once: more than the card's 32 and the ring's 16
FENCE_ID = 0x4D59         # Identifier of the echo requests that follow broken frames
CTRL = 2                  # KeyModifier::CTRL
EMPTY_TRIES = 3           # `udp listen 7 -n 1` runs that each get an empty datagram
ENDED_TIMEOUT_S = 20.0    # a program that printed its last line has ended well before this
PACING_S = 0.9            # ping's requests go a second apart: the least wall time between two
FLOOD_LIMIT_S = 60.0      # the flood stops by then whatever happened; the ping needs about 8 s of it
TICK_LOOK_S = 2.0         # how often the kernel's tick count is read during the flood

EXIT = re.compile(r"^\[pid (\d+) exited with (-?\d+)\]\n\$ \Z", re.M)
IP_S = re.compile(
    r"eth0: mac (?P<mac>[0-9a-f:]{17}) inet (?P<inet>[0-9.]+/\d+)\n"
    r"rx (?P<rx>\d+) frames, tx (?P<tx>\d+) frames, dropped (?P<dropped>\d+)\n"
    r"arp in (?P<arp_in>\d+), out (?P<arp_out>\d+); icmp in (?P<icmp_in>\d+), out (?P<icmp_out>\d+); "
    r"udp in (?P<udp_in>\d+), out (?P<udp_out>\d+)\n"
    r"dropped: (?P<short>\d+) short, (?P<bad_checksum>\d+) bad checksum, (?P<not_for_us>\d+) not for us, "
    r"(?P<unsupported>\d+) unsupported, (?P<no_port>\d+) no port, (?P<queue_full>\d+) queue full, "
    r"(?P<card_overruns>\d+) card overruns\n\Z")
REPORT = re.compile(
    r"=== MyNet \(mac (?P<mac>[0-9a-f:]{17}), udp (?P<local>\S+) -> (?P<peer>\S+)\) ===\n"
    r"\s*tx (?P<tx_frames>\d+) frames, (?P<tx_bytes>\d+) bytes; rx (?P<rx_frames>\d+) frames, (?P<rx_bytes>\d+) bytes\n"
    r"\s*dropped: (?P<overrun>\d+) rx overrun, (?P<foreign>\d+) foreign peer, (?P<bad_length>\d+) bad length\n"
    r"\s*errors: (?P<dma>\d+) dma \(refused commands\), (?P<socket>\d+) socket\n")
# What the stack drops a frame for, as `ip -s` names the counters; and the
# ones the second line of `ip` adds up (a frame for another host is not one).
DROPS = ("short", "bad_checksum", "not_for_us", "unsupported", "no_port", "queue_full")
DROPPED = ("short", "bad_checksum", "unsupported", "no_port", "queue_full", "card_overruns")

VERBOSE = False


def say(message: str) -> None:
    """Prints a step's result with --verbose."""
    if VERBOSE:
        print(message, flush=True)


# --- frames, built here with this script's own checksum ---------------------------------------

def checksum(data: bytes) -> int:
    """The Internet checksum (RFC 1071), computed here rather than by MyLang."""
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def ethernet(destination: bytes, source: bytes, ethertype: int, payload: bytes, pad: bool = True) -> bytes:
    """A frame, padded with zeros to Ethernet's 60 bytes unless pad is False."""
    frame = destination + source + struct.pack("!H", ethertype) + payload
    return frame + bytes(60 - len(frame)) if pad and len(frame) < 60 else frame


def ipv4(source: bytes, destination: bytes, protocol: int, payload: bytes, identification: int, *,
         total: Optional[int] = None, flags: int = 0x4000, ttl: int = 64, version_ihl: int = 0x45,
         options: bytes = b"", spoil: int = 0) -> bytes:
    """An IPv4 packet: DF and TTL 64 unless told otherwise; spoil flips checksum bits."""
    length = 20 + len(options) + len(payload) if total is None else total
    header = bytearray(struct.pack("!BBHHHBBH4s4s", version_ihl, 0, length, identification, flags,
                                   ttl, protocol, 0, source, destination) + options)
    struct.pack_into("!H", header, 10, checksum(bytes(header)) ^ spoil)
    return bytes(header) + payload


def icmp_echo(kind: int, identifier: int, sequence: int, data: bytes, *, spoil: int = 0) -> bytes:
    """An ICMP message of type `kind` (8 request, 0 reply) with an echo's fields."""
    message = bytearray(struct.pack("!BBHHH", kind, 0, 0, identifier, sequence) + data)
    struct.pack_into("!H", message, 2, checksum(bytes(message)) ^ spoil)
    return bytes(message)


def udp(source: bytes, destination: bytes, source_port: int, destination_port: int, data: bytes, *,
        length: Optional[int] = None, spoil: int = 0) -> bytes:
    """A UDP datagram with its checksum over the pseudo-header (0 is sent as 0xFFFF)."""
    field = 8 + len(data) if length is None else length
    datagram = bytearray(struct.pack("!HHHH", source_port, destination_port, field, 0) + data)
    pseudo = source + destination + struct.pack("!BBH", 0, 17, len(datagram))
    value = (checksum(pseudo + bytes(datagram)) or 0xFFFF) ^ spoil
    assert value != 0, "a spoiled checksum of 0 would mean no checksum at all"
    struct.pack_into("!H", datagram, 6, value)
    return bytes(datagram)


def arp(op: int, sha: bytes, spa: bytes, tha: bytes, tpa: bytes, *, hlen: int = 6) -> bytes:
    """An ARP packet for IPv4 over Ethernet (hardware type 1, protocol 0x0800)."""
    return struct.pack("!HHBBH", 1, 0x0800, hlen, 4, op) + sha + spa + tha + tpa


def host_echo(sequence: int, data: bytes, identification: int, *, identifier: int = FENCE_ID,
              mac: bytes = A_MAC, source_mac: bytes = HOST_MAC, ip: bytes = A_IP, source: bytes = HOST_IP,
              **ip_options) -> bytes:
    """An echo request from the host to A (or to `mac`/`ip`, or from `source_mac`/`source`)."""
    return ethernet(mac, source_mac, 0x0800,
                    ipv4(source, ip, 1, icmp_echo(8, identifier, sequence, data), identification, **ip_options))


def host_datagram(port: int, data: bytes, identification: int, *, source_port: int = 41000, **udp_options) -> bytes:
    """A datagram from the host to one of A's ports."""
    return ethernet(A_MAC, HOST_MAC, 0x0800,
                    ipv4(HOST_IP, A_IP, 17, udp(HOST_IP, A_IP, source_port, port, data, **udp_options), identification))


def echo_reply(request: bytes, identification: int) -> bytes:
    """What A must answer to an echo request: from 10.0.0.1 to the MAC and the
    address it came from, the Identifier, Sequence Number and data unchanged,
    under the IPv4 Identification A is at, padded to 60 bytes."""
    total = struct.unpack_from("!H", request, 16)[0]
    message = request[34:14 + total]
    _, _, _, identifier, sequence = struct.unpack_from("!BBHHH", message)
    return ethernet(request[6:12], A_MAC, 0x0800,
                    ipv4(A_IP, request[26:30], 1, icmp_echo(0, identifier, sequence, message[8:]), identification))


def a_arp_request(ip: bytes) -> bytes:
    """A's ARP request for `ip`: who has it? tell 10.0.0.1."""
    return ethernet(BROADCAST, A_MAC, 0x0806, arp(1, A_MAC, A_IP, bytes(6), ip))


def a_echo_request(mac: bytes, identifier: int, sequence: int, identification: int) -> bytes:
    """The echo request `ping 10.0.0.2` on A sends to `mac`: 56 bytes of data,
    0 to 55, and the Identifier its process has (the low 16 bits of its pid)."""
    return ethernet(mac, A_MAC, 0x0800,
                    ipv4(A_IP, HOST_IP, 1, icmp_echo(8, identifier, sequence, bytes(range(56))), identification))


def host_echo_reply(request: bytes, identification: int, mac: bytes = HOST_MAC) -> bytes:
    """The host's answer to one of A's echo requests, from `mac`."""
    total = struct.unpack_from("!H", request, 16)[0]
    message = request[34:14 + total]
    _, _, _, identifier, sequence = struct.unpack_from("!BBHHH", message)
    return ethernet(A_MAC, mac, 0x0800,
                    ipv4(HOST_IP, A_IP, 1, icmp_echo(0, identifier, sequence, message[8:]), identification))


def datagram_reply(request: bytes, identification: int) -> bytes:
    """What `udp listen` on A sends back for a datagram: its data, from the port
    it came to, to the port and the host it came from (A knows its MAC from ARP)."""
    total = struct.unpack_from("!H", request, 16)[0]
    datagram = request[34:14 + total]
    source_port, port, length = struct.unpack_from("!HHH", datagram)
    return ethernet(HOST_MAC, A_MAC, 0x0800,
                    ipv4(A_IP, HOST_IP, 17, udp(A_IP, HOST_IP, port, source_port, datagram[8:length]),
                         identification))


def host_frames() -> dict[str, bytes]:
    """The frames of tests/net/frames.unsafe.mln: what a Linux host sends A, and
    A's answers, read from that file so that this test and the unit tests
    share them. Each is also built here, checksums and all, and must be the
    same: the file's bytes are what they say they are."""
    text = FRAMES.read_text(encoding="utf-8")
    found = {name: bytes(int(byte, 16) for byte in re.findall(r"0x([0-9a-fA-F]{2})", body))
             for name, body in re.findall(r"u8 g_(\w+)\[\d+\] = \{(.*?)\};", text, re.S)}
    # iputils ping's data: a struct timeval, then 10 11 .. 37.
    data = struct.pack("<qq", 0x6758D2A1, 0x0004B4C2) + bytes(range(0x10, 0x38))
    built = {
        "arp_request": ethernet(BROADCAST, HOST_MAC, 0x0806, arp(1, HOST_MAC, HOST_IP, bytes(6), A_IP)),
        "arp_reply": ethernet(HOST_MAC, A_MAC, 0x0806, arp(2, A_MAC, A_IP, HOST_MAC, HOST_IP)),
        "echo_request": host_echo(1, data, 0x6D2A, identifier=7),
        "echo_reply": ethernet(HOST_MAC, A_MAC, 0x0800, ipv4(A_IP, HOST_IP, 1, icmp_echo(0, 7, 1, data), 1)),
        "udp_hello": host_datagram(7, b"hello\n", 0x9C41, source_port=41234),
        "udp_reply": ethernet(HOST_MAC, A_MAC, 0x0800,
                              ipv4(A_IP, HOST_IP, 17, udp(A_IP, HOST_IP, 7, 41234, b"hello\n"), 2)),
    }
    for name, frame in built.items():
        if found.get(name) != frame:
            raise AssertionError(f"{FRAMES.relative_to(REPO_ROOT)}: g_{name} is not the frame "
                                 f"this test builds:\n  file:  {found.get(name, b'').hex()}\n  built: {frame.hex()}")
    return built


def show(frame: Optional[bytes]) -> str:
    return "nothing" if frame is None else f"{len(frame)} bytes {frame.hex()}"


def wire_problem(frame: bytes, mac: bytes) -> Optional[str]:
    """Why a frame MyOS sent is not well formed (None when it is): its source,
    its length and zero padding, the ARP fields, and the IPv4, ICMP and UDP
    headers and checksums, as a host receiving it would check them."""
    if len(frame) < 60:
        return "shorter than 60 bytes"
    if frame[6:12] != mac:
        return "not from its card's MAC address"
    ethertype = struct.unpack_from("!H", frame, 12)[0]
    if ethertype == 0x0806:
        htype, ptype, hlen, plen, op = struct.unpack_from("!HHBBH", frame, 14)
        if (htype, ptype, hlen, plen) != (1, 0x0800, 6, 4) or op not in (1, 2) or frame[22:28] != mac:
            return "a bad ARP header"
        end = 42
    elif ethertype == 0x0800:
        ip = frame[14:]
        total, flags = struct.unpack_from("!H", ip, 2)[0], struct.unpack_from("!H", ip, 6)[0]
        ttl, protocol = ip[8], ip[9]
        if ip[0] != 0x45 or checksum(ip[:20]) != 0 or total > len(ip) or flags != 0x4000 or ttl != 64:
            return "a bad IPv4 header"
        payload = ip[20:total]
        if protocol == 1:
            if checksum(payload) != 0 or payload[0] not in (0, 8) or payload[1] != 0:
                return "a bad ICMP echo"
        elif protocol == 17:
            length, field = struct.unpack_from("!HH", payload, 4)
            pseudo = ip[12:20] + struct.pack("!BBH", 0, 17, length)
            if length != len(payload) or field == 0 or checksum(pseudo + payload) != 0:
                return "a bad UDP header"
        else:
            return f"IPv4 protocol {protocol}"
        end = 14 + total
    else:
        return f"EtherType {ethertype:#06x}"
    if any(frame[end:]):
        return "padding that is not zeros"
    return None


def read_pcap(path: Path) -> list[bytes]:
    """The frames of a classic pcap file (little-endian, Ethernet)."""
    data = path.read_bytes()
    magic, major, minor, _, _, _, linktype = struct.unpack_from("<IHHiIII", data)
    if (magic, major, minor, linktype) != (0xA1B2C3D4, 2, 4, 1):
        raise AssertionError(f"{path}: not a pcap capture of Ethernet frames")
    frames, at = [], 24
    while at < len(data):
        _, _, kept, length = struct.unpack_from("<IIII", data, at)
        frames.append(data[at + 16:at + 16 + kept])
        if kept != length:
            raise AssertionError(f"{path}: a frame of {length} bytes was cut to {kept}")
        at += 16 + kept
    return frames


def free_ports(count: int) -> list[int]:
    """UDP ports on 127.0.0.1 that nothing holds, all different."""
    probes = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(count)]
    try:
        for probe in probes:
            probe.bind(("127.0.0.1", 0))
        return [probe.getsockname()[1] for probe in probes]
    finally:
        for probe in probes:
            probe.close()


# --- a machine ----------------------------------------------------------------------------------

@dataclass
class Run:
    """A command typed at a machine's shell, what it printed and how it ended."""
    machine: str
    line: str
    output: str
    code: int

    def expect(self, code: int, *patterns: str) -> list[re.Match]:
        """The output must be these lines (whole-line regular expressions) and the exit code this."""
        lines = self.output.split("\n")
        if lines[-1] == "":
            lines.pop()
        matches = [re.fullmatch(pattern, line) for pattern, line in zip(patterns, lines)]
        if self.code != code or len(lines) != len(patterns) or not all(matches):
            raise AssertionError(
                f"{self.machine}: `{self.line}` printed\n{self.output}[exit {self.code}]\n"
                f"where exit {code} and these lines were expected:\n" + "\n".join(patterns))
        return matches

    def counters(self) -> dict[str, int]:
        """The numbers of `ip -s`, by the names of NetCounters (rx, tx and dropped for the second line)."""
        found = IP_S.fullmatch(self.output)
        if self.code != 0 or found is None:
            raise AssertionError(f"{self.machine}: `{self.line}` printed\n{self.output}[exit {self.code}]")
        return {key: int(value) for key, value in found.groupdict().items() if value.isdigit()}


class Machine:
    """One emulator running MyOS, kept running by a thread of its own.

    The guest runs only while a control request is served, so the thread asks
    for machine.run over and over. mydomtester's requests are not safe to make
    from two threads, so every request goes through one gate here, the test's
    own (snapshots, keys) before the thread's next run."""

    def __init__(self, name: str, os_: MyOS):
        self.name = name
        self.os = os_
        self.log = ""
        self._raw = os_._request
        self._gate = threading.Condition()
        self._busy = False
        self._asking = 0
        os_._request = self._request  # locators and keys go through the gate too
        self._stop = threading.Event()
        self._failure: Optional[BaseException] = None
        self._runner = threading.Thread(target=self._keep_running, name=f"run {name}", daemon=True)
        self._runner.start()

    def _enter(self, from_test: bool) -> None:
        with self._gate:
            if from_test:
                self._asking += 1
                while self._busy:
                    self._gate.wait()
                self._asking -= 1
            else:
                while self._busy or self._asking:
                    self._gate.wait()
            self._busy = True

    def _leave(self) -> None:
        with self._gate:
            self._busy = False
            self._gate.notify_all()

    def _request(self, method, params, **options):
        self._enter(True)
        try:
            return self._raw(method, params, **options)
        finally:
            self._leave()

    def _keep_running(self) -> None:
        while not self._stop.is_set():
            self._enter(False)
            try:
                self._raw("machine.run", {"ms": RUN_SLICE_MS})
            except BaseException as error:  # the test reports it at its next look
                self._failure = error
                return
            finally:
                self._leave()

    def check(self) -> None:
        if self._failure is not None:
            raise MyOSError(f"{self.name} stopped running: {self._failure}")

    def read_word(self, address: int) -> int:
        """A word of the guest's memory, as the kernel sees it (reading runs nothing)."""
        self.check()
        reply = self.os._request("memory.read", {"address": address, "length": 4})
        return struct.unpack(">i", bytes.fromhex(reply["hex"]))[0]

    def screen(self) -> str:
        """The Terminal's text; empty while the window is not there yet."""
        self.check()
        nodes = self.os.get_by_test_id("terminal").resolve_all()
        if len(nodes) > 1:
            raise StrictModeError(f"{self.name}: {len(nodes)} Terminals")
        return (nodes[0].value or nodes[0].text) if nodes else ""

    def wait_until(self, done: Callable[[str], bool], what: str, timeout: float = COMMAND_TIMEOUT_S) -> str:
        """Looks at the Terminal until `done` holds for its text; returns the text."""
        deadline = time.monotonic() + timeout
        while True:
            text = self.screen()
            if done(text):
                return text
            if time.monotonic() > deadline:
                raise AssertionError(f"{self.name}: {what} did not come in {timeout:.0f} s; "
                                     f"its Terminal shows:\n{text}")
            time.sleep(POLL_S)

    def focus_terminal(self) -> None:
        """Waits for the shell's prompt, then brings the Terminal to the front and clicks into it."""
        self.wait_until(lambda text: text.endswith("$ "), "the shell's prompt")
        self.os.raise_window("Terminal")
        self.os.get_by_test_id("terminal").click()

    def start(self, line: str) -> int:
        """Types a command line at the prompt; returns where the line starts in the Terminal's text."""
        text = self.wait_until(lambda text: text.endswith("$ "), f"the prompt for `{line}`")
        self.os._type(line)
        self.os._press("enter")
        return len(text)

    def _after(self, start: int, line: str, text: str) -> Optional[str]:
        """What the Terminal shows after the command's line, or None until the line is entered."""
        if len(text) < start:
            raise AssertionError(f"{self.name}: the Terminal dropped its oldest lines; this test needs them")
        body = text[start:]
        return body[len(line) + 1:] if body.startswith(line + "\n") else None

    def wait_for(self, start: int, line: str, pattern: str) -> str:
        """Waits until what the command printed has a line matching `pattern`;
        returns the output so far. A command that ends without one fails."""
        found = re.compile(pattern, re.M)

        def printed_or_ended(text: str) -> bool:
            after = self._after(start, line, text) or ""
            return found.search(after) is not None or EXIT.search(after) is not None

        output = self._after(start, line, self.wait_until(printed_or_ended, f"a line matching {pattern!r} from `{line}`")) or ""
        if found.search(output) is None:
            raise AssertionError(f"{self.name}: `{line}` ended without a line matching {pattern!r}:\n{output}")
        return output

    def finish(self, start: int, line: str, timeout: float = COMMAND_TIMEOUT_S) -> Run:
        """Waits for the command started at `start` to end and the prompt to come back."""
        text = self.wait_until(lambda text: EXIT.search(self._after(start, line, text) or "") is not None,
                               f"the end of `{line}`", timeout)
        body = self._after(start, line, text) or ""
        end = EXIT.search(body)
        return Run(self.name, line, body[:end.start()], int(end.group(2)))

    def run(self, line: str) -> Run:
        """Types a command and waits for it to end."""
        return self.finish(self.start(line), line)

    def close(self) -> str:
        """Ends the emulator by closing its stdin, as a session ends, so that it
        prints its exit report; returns everything it wrote to stderr."""
        self._stop.set()
        self._runner.join(timeout=10)
        proc = self.os._proc
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        self.os._stderr_thread.join(timeout=10)
        self.log = "".join(self.os._log)
        return self.log

    def report(self) -> dict[str, int]:
        """The card's exit report (close first)."""
        found = REPORT.search(self.log)
        if found is None:
            raise AssertionError(f"{self.name}: no MyNet report in its log:\n{self.log[-2000:]}")
        return {key: int(value) for key, value in found.groupdict().items() if value.isdigit()}


def launch(name: str, disk: Path, extra_args: list[str]) -> Machine:
    """Boots MyOS on a fresh copy of build/disk.img (a sparse 1 GiB file, so cp
    keeps it sparse) with these emulator flags."""
    subprocess.run(["cp", "--sparse=always", "--reflink=auto", str(DISK), str(disk)], check=True)
    try:
        os_ = MyOS.launch(FIRMWARE, disk=disk, extra_args=extra_args)
    except BaseException:
        disk.unlink(missing_ok=True)
        raise
    return Machine(name, os_)


def boot(name: str, mac: str, disk: Path, port: int, peer_port: int, pcap: Path) -> Machine:
    """Boots MyOS with its card on 127.0.0.1:port, sending to peer_port."""
    return launch(name, disk, ["--net-udp-bind", f"127.0.0.1:{port}", "--net-udp-peer", f"127.0.0.1:{peer_port}",
                               "--net-mac", mac, "--net-pcap", str(pcap)])


def port_taken(error: BaseException) -> bool:
    """Whether a launch failed because its port was taken after free_ports
    looked. The emulator says so and exits at once, and mydomtester puts the
    last lines it wrote in the error; any other failure is not retried."""
    return "Address already in use" in str(error)


def keep(name: str, text: str) -> Path:
    """Writes text to this run's folder, from which it goes to qa/outputs/net-e2e."""
    path = RUN / name
    path.write_text(text, encoding="utf-8")
    return path


def shut_down(machine: Machine, disk: Path, tag: str, text: str = "") -> str:
    """Keeps a machine's Terminal text (unless given) and log, ends it and
    deletes its disk, whatever goes wrong on the way; returns the text."""
    try:
        if not text:
            try:
                text = machine.screen()
            except Exception as error:  # a machine that died has no Terminal to read
                text = f"(no Terminal text: {error})"
        try:
            keep(f"{tag}.terminal.txt", text)
        except Exception:
            pass
    finally:
        try:
            log = machine.close()
            try:
                keep(f"{tag}.log", log)
            except Exception:
                pass
        finally:
            disk.unlink(missing_ok=True)
    return text


def kernel_symbol(prefix: str) -> int:
    """The address of a kernel global, from the linker's map of the kernel on the disk."""
    for line in KERNEL_MAP.read_text().splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].startswith(prefix):
            return int(parts[0], 16)
    raise AssertionError(f"{KERNEL_MAP.relative_to(REPO_ROOT)} has no {prefix}")


# --- 1 and 2: two machines --------------------------------------------------------------------

def ping_lines(address: str, count: int) -> list[str]:
    name = re.escape(address)
    return ([rf"PING {name}: 56 data bytes"]
            + [rf"64 bytes from {name}: icmp_seq={n} ttl=64 time=\d+\.\d\d ms" for n in range(1, count + 1)]
            + [rf"--- {name} ping statistics ---", rf"{count} packets transmitted, {count} received, 0% packet loss"])


def check_counters(machine: str, c: dict[str, int]) -> None:
    """What holds for any stack's counters: every frame taken from the ring was
    handled or dropped for one reason, every frame sent is counted under its
    protocol, and the second line of `ip` adds up the drops it names."""
    handled = c["arp_in"] + c["icmp_in"] + c["udp_in"]
    if c["rx"] != handled + sum(c[key] for key in DROPS):
        raise AssertionError(f"{machine}: rx {c['rx']} is not what was handled ({handled}) and dropped: {c}")
    if c["tx"] != c["arp_out"] + c["icmp_out"] + c["udp_out"]:
        raise AssertionError(f"{machine}: tx {c['tx']} is not arp + icmp + udp out: {c}")
    if c["dropped"] != sum(c[key] for key in DROPPED):
        raise AssertionError(f"{machine}: `ip` says dropped {c['dropped']}, the reasons add up otherwise: {c}")


def two_machines() -> str:
    """Parts 1 and 2. Returns both Terminals' text."""
    disks = {name: RUN / f"pair-{name}.img" for name in "AB"}
    pcaps = {name: RUN / f"pair-{name}.pcap" for name in "AB"}
    machines: dict[str, Machine] = {}
    for attempt in range(3):
        port_a, port_b = free_ports(2)
        try:
            machines["A"] = boot("A", "02:00:00:00:00:01", disks["A"], port_a, port_b, pcaps["A"])
            machines["B"] = boot("B", "02:00:00:00:00:02", disks["B"], port_b, port_a, pcaps["B"])
            break
        except BaseException as error:
            for name, machine in machines.items():
                shut_down(machine, disks[name], f"pair-{name}", "(the pair did not start)")
            machines.clear()
            for disk in disks.values():
                disk.unlink(missing_ok=True)
            if attempt == 2 or not port_taken(error):
                raise
    a, b = machines["A"], machines["B"]
    texts = {}
    try:
        for machine in (a, b):
            machine.focus_terminal()

        # 1. The interfaces, then ping each way and an address nobody has.
        a.run("ip").expect(0, r"eth0: mac 02:00:00:00:00:01 inet 10\.0\.0\.1/24",
                           r"rx 0 frames, tx 0 frames, dropped 0")
        b.run("ip").expect(0, r"eth0: mac 02:00:00:00:00:02 inet 10\.0\.0\.2/24",
                           r"rx 0 frames, tx 0 frames, dropped 0")
        a.run("ping -c 3 10.0.0.2").expect(0, *ping_lines("10.0.0.2", 3))
        b.run("ping -c 3 10.0.0.1").expect(0, *ping_lines("10.0.0.1", 3))
        # Three ARP requests 250 ticks apart go unanswered, then the ping is
        # given up: no reply can come.
        a.run("ping -c 1 10.0.0.9").expect(
            1, r"PING 10\.0\.0\.9: 56 data bytes", r"ping: 10\.0\.0\.9: unreachable",
            r"--- 10\.0\.0\.9 ping statistics ---", r"1 packets transmitted, 0 received, 100% packet loss")
        say("part 1: ip, ping both ways, unreachable: ok")

        # 2. UDP both ways. The listener is bound once it says so; the sender
        # takes the first ephemeral port its machine hands out.
        for server, client, server_ip, client_ip in ((b, a, "10.0.0.2", "10.0.0.1"), (a, b, "10.0.0.1", "10.0.0.2")):
            listen = "udp listen 7 -n 1"
            start = server.start(listen)
            server.wait_for(start, listen, r"^udp: listening on port 7$")
            client.run(f"udp send {server_ip} 7 hello").expect(0, rf"udp: reply from {re.escape(server_ip)}:7: hello")
            server.finish(start, listen).expect(
                0, r"udp: listening on port 7", rf"udp: 5 bytes from {re.escape(client_ip)}:49152: hello")
        say("part 2: udp both ways: ok")

        counters = {machine.name: machine.run("ip -s").counters() for machine in (a, b)}
    finally:
        try:
            texts["A"] = shut_down(a, disks["A"], "pair-A")
        finally:
            texts["B"] = shut_down(b, disks["B"], "pair-B")

    # Both stacks counted every frame, and the cards agree with them and with
    # each other. None of this depends on timing: an ARP request sent again
    # (a retry, or an entry gone out of date after 60 s) shows on both sides,
    # and no ARP count is checked against a number.
    reports = {machine.name: machine.report() for machine in (a, b)}
    for machine, line in ((a, "net: eth0 mac 02:00:00:00:00:01 inet 10.0.0.1/24"),
                          (b, "net: eth0 mac 02:00:00:00:00:02 inet 10.0.0.2/24")):
        if line not in machine.log.splitlines():
            raise AssertionError(f"{machine.name}: no `{line}` in its boot log")
    for name, other in (("A", "B"), ("B", "A")):
        c, report = counters[name], reports[name]
        check_counters(name, c)
        for key in ("icmp_in", "icmp_out"):
            if c[key] != 6:
                raise AssertionError(f"{name}: {key} {c[key]}, not the 3 requests and 3 replies each way: {c}")
        for key in ("udp_in", "udp_out"):
            if c[key] != 2:
                raise AssertionError(f"{name}: {key} {c[key]}, not the 2 datagrams each way: {c}")
        if c["dropped"] or c["card_overruns"]:
            raise AssertionError(f"{name}: dropped frames between two machines: {c}")
        if (c["tx"], c["rx"]) != (counters[other]["rx"], counters[other]["tx"]):
            raise AssertionError(f"{name} sent {c['tx']} and got {c['rx']}; {other} got "
                                 f"{counters[other]['rx']} and sent {counters[other]['tx']}")
        if (report["tx_frames"], report["rx_frames"]) != (c["tx"], c["rx"]):
            raise AssertionError(f"{name}: the card sent {report['tx_frames']} and took {report['rx_frames']}, "
                                 f"the stack counted {c['tx']} and {c['rx']}")
        if any(report[key] for key in ("overrun", "foreign", "bad_length", "dma", "socket")):
            raise AssertionError(f"{name}: the card dropped or refused something: {report}")

    # The captures: every frame sent, well formed, arrived as it was sent.
    captures = {name: read_pcap(pcaps[name]) for name in "AB"}
    for name, other, mac in (("A", "B", A_MAC), ("B", "A", B_MAC)):
        sent = [frame for frame in captures[name] if frame[6:12] == mac]
        got = [frame for frame in captures[other] if frame[6:12] == mac]
        if len(captures[name]) != reports[name]["tx_frames"] + reports[name]["rx_frames"]:
            raise AssertionError(f"{name}: its capture has {len(captures[name])} frames, its report another count")
        if sent != got:
            raise AssertionError(f"what {name} sent is not what {other} got:\n"
                                 + "\n".join(map(show, sent)) + "\n--\n" + "\n".join(map(show, got)))
        for frame in sent:
            problem = wire_problem(frame, mac)
            if problem:
                raise AssertionError(f"{name} sent a frame with {problem}: {show(frame)}")
    say(f"counters: A {counters['A']}\n          B {counters['B']}")
    return (f"===== Terminal A (02:00:00:00:00:01, 10.0.0.1) =====\n{texts['A']}\n"
            f"===== Terminal B (02:00:00:00:00:02, 10.0.0.2) =====\n{texts['B']}")


# --- 3: this script as A's peer -----------------------------------------------------------------

class Peer:
    """Part 3's end of A's link: a socket A's card sends to, in the place of a
    Linux host. It keeps track of the IPv4 Identification A will put on its
    next packet (A counts up from 1, one a packet) and of what it sent."""

    def __init__(self):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.settimeout(0.2)
        self.port = self.socket.getsockname()[1]
        self.a_port = 0
        self.identification = 1
        self.sent = 0       # datagrams from this socket to A's card
        self.answers = 0    # frames A sent here
        self._frames: queue.Queue[bytes] = queue.Queue()
        self._open = True
        self._reader = threading.Thread(target=self._read, name="peer", daemon=True)
        self._reader.start()

    def _read(self) -> None:
        while self._open:
            try:
                frame, _ = self.socket.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                return
            self.answers += 1
            self._frames.put(frame)

    def close(self) -> None:
        self._open = False
        self._reader.join(timeout=5)
        self.socket.close()

    def send(self, frame: bytes) -> None:
        self.socket.sendto(frame, ("127.0.0.1", self.a_port))
        self.sent += 1

    def next(self, timeout: float = FRAME_TIMEOUT_S) -> Optional[bytes]:
        """A's next frame, or None when none comes in time. A learns 10.0.0.2
        from this peer's first frame and asks for it again only once that
        entry has gone out of date: arp.LIFETIME_TICKS (60 s) of A's clock
        after the last ARP packet from 10.0.0.2. This peer never answers such
        a request, and no tally here has room for it."""
        try:
            frame = self._frames.get(timeout=timeout)
        except queue.Empty:
            return None
        if frame == a_arp_request(HOST_IP):
            raise AssertionError("A asked for 10.0.0.2 again: its ARP entry went out of date, as it does 60 s "
                                 "of A's clock after the last ARP packet from 10.0.0.2. Part 3 counts on "
                                 "taking less than that.")
        return frame

    def take_identification(self) -> int:
        identification = self.identification
        self.identification = (self.identification + 1) & 0xFFFF
        return identification

    def expect(self, frame: bytes, what: str) -> None:
        """The next frame from A must be this one, byte for byte."""
        got = self.next()
        if got != frame:
            raise AssertionError(f"A's answer to {what}:\n  got      {show(got)}\n  expected {show(frame)}")

    def answer_to_echo(self, request: bytes, what: str) -> None:
        """Sends an echo request; A's next frame must be its reply."""
        self.send(request)
        self.expect(echo_reply(request, self.take_identification()), what)


def broken_frames() -> list[tuple[str, bytes, Optional[str]]]:
    """Frames A must drop without a word: what each is, the frame, and the
    counter of `ip -s` it adds one to (None: the card itself refuses it, and
    the guest never sees it)."""
    data = bytes(range(56))
    good_ip = ipv4(HOST_IP, A_IP, 1, icmp_echo(8, FENCE_ID, 1, data), 0x0101)
    ihl6 = ipv4(HOST_IP, A_IP, 1, icmp_echo(8, FENCE_ID, 2, data), 0x0102, version_ihl=0x46,
                options=b"\x01\x01\x01\x00")
    long_ip = bytearray(good_ip)
    struct.pack_into("!HH", long_ip, 2, 200, 0x0103)  # Total Length 200, in a frame of 84 bytes of IPv4
    struct.pack_into("!H", long_ip, 10, 0)
    struct.pack_into("!H", long_ip, 10, checksum(bytes(long_ip[:20])))
    truncated = ipv4(HOST_IP, A_IP, 1, b"\x08\x00\xf7\xff", 0x0104)  # 4 bytes of ICMP
    return [
        ("a 13-byte frame", A_MAC + HOST_MAC + b"\x08", "short"),
        ("a 1-byte frame", b"\x02", "short"),
        ("an unknown EtherType (IPv6)", ethernet(A_MAC, HOST_MAC, 0x86DD, bytes(40)), "unsupported"),
        ("an IPv4 header with a bad checksum",
         ethernet(A_MAC, HOST_MAC, 0x0800, ipv4(HOST_IP, A_IP, 1, icmp_echo(8, FENCE_ID, 3, data), 0x0105, spoil=0x5555)),
         "bad_checksum"),
        ("an IPv4 header with IHL 6", ethernet(A_MAC, HOST_MAC, 0x0800, ihl6), "unsupported"),
        ("an IPv4 version 6 header",
         ethernet(A_MAC, HOST_MAC, 0x0800, ipv4(HOST_IP, A_IP, 1, icmp_echo(8, FENCE_ID, 4, data), 0x0106, version_ihl=0x65)),
         "unsupported"),
        ("a first fragment (MF)",
         ethernet(A_MAC, HOST_MAC, 0x0800, ipv4(HOST_IP, A_IP, 1, icmp_echo(8, FENCE_ID, 5, data), 0x0107, flags=0x2000)),
         "unsupported"),
        ("a last fragment (offset 185)",
         ethernet(A_MAC, HOST_MAC, 0x0800, ipv4(HOST_IP, A_IP, 1, data, 0x0108, flags=185)), "unsupported"),
        ("a Total Length larger than the frame", ethernet(A_MAC, HOST_MAC, 0x0800, bytes(long_ip)), "short"),
        ("a truncated ICMP message (4 bytes)", ethernet(A_MAC, HOST_MAC, 0x0800, truncated), "short"),
        ("an echo request with a bad ICMP checksum",
         ethernet(A_MAC, HOST_MAC, 0x0800, ipv4(HOST_IP, A_IP, 1, icmp_echo(8, FENCE_ID, 6, data, spoil=0x00FF), 0x0109)),
         "bad_checksum"),
        ("an ICMP timestamp request (type 13)",
         ethernet(A_MAC, HOST_MAC, 0x0800, ipv4(HOST_IP, A_IP, 1, icmp_echo(13, FENCE_ID, 7, bytes(12)), 0x010A)),
         "unsupported"),
        ("a TCP segment", ethernet(A_MAC, HOST_MAC, 0x0800, ipv4(HOST_IP, A_IP, 6, bytes(20), 0x010C)), "unsupported"),
        ("an echo request for 10.0.0.3",
         host_echo(9, data, 0x010D, ip=bytes([10, 0, 0, 3])), "not_for_us"),
        ("an echo request for another MAC address",
         host_echo(10, data, 0x010E, mac=bytes.fromhex("020000000007")), "not_for_us"),
        ("an echo request from a multicast MAC address",
         host_echo(11, data, 0x010F, source_mac=bytes.fromhex("01005e000001")), "unsupported"),
        ("an echo request from A's own MAC address", host_echo(12, data, 0x0114, source_mac=A_MAC), "not_for_us"),
        ("an echo request from 255.255.255.255", host_echo(13, data, 0x0115, source=b"\xff" * 4), "unsupported"),
        ("an echo request from A's own address", host_echo(14, data, 0x0116, source=A_IP), "unsupported"),
        ("a UDP Length larger than the datagram", host_datagram(7, b"hello\n", 0x0110, length=100), "short"),
        ("a UDP Length below its header", host_datagram(7, b"hello\n", 0x0111, length=4), "short"),
        ("a UDP checksum that does not match", host_datagram(9, b"hello\n", 0x0112, spoil=0x00FF), "bad_checksum"),
        ("a datagram for a closed port (9)", host_datagram(9, b"hello\n", 0x0113), "no_port"),
        ("an ARP request with hlen 8",
         ethernet(BROADCAST, HOST_MAC, 0x0806, arp(1, HOST_MAC + b"\0\0", HOST_IP, bytes(8), A_IP, hlen=8)),
         "unsupported"),
        ("an ARP request for 10.0.0.3",
         ethernet(BROADCAST, HOST_MAC, 0x0806, arp(1, HOST_MAC, HOST_IP, bytes(6), bytes([10, 0, 0, 3]))),
         "not_for_us"),
        ("an ARP request from a multicast MAC address",
         ethernet(BROADCAST, HOST_MAC, 0x0806, arp(1, bytes.fromhex("01005e000001"), HOST_IP, bytes(6), A_IP)),
         "unsupported"),
        ("an ARP probe from the broadcast MAC address",
         ethernet(BROADCAST, HOST_MAC, 0x0806, arp(1, BROADCAST, bytes(4), bytes(6), A_IP)), "unsupported"),
        ("an ARP request from A's own address",
         ethernet(BROADCAST, HOST_MAC, 0x0806, arp(1, HOST_MAC, A_IP, bytes(6), A_IP)), "unsupported"),
        ("an ARP request from 255.255.255.255",
         ethernet(BROADCAST, HOST_MAC, 0x0806, arp(1, HOST_MAC, b"\xff" * 4, bytes(6), A_IP)), "unsupported"),
        ("an oversized datagram (1519 bytes)", ethernet(A_MAC, HOST_MAC, 0x0800, bytes(1519 - 14)), None),
        ("an empty datagram", b"", None),
    ]


def answered_frames() -> list[tuple[str, bytes]]:
    """Echo requests that are unusual but sound: A must answer each byte for byte."""
    return [
        ("the largest echo request (1514 bytes)", host_echo(20, bytes(i & 0xFF for i in range(1472)), 0x0201)),
        ("an echo request with 57 bytes of data", host_echo(21, bytes(range(57)), 0x0202)),
        ("an echo request with no data (42 bytes, unpadded)",
         ethernet(A_MAC, HOST_MAC, 0x0800, ipv4(HOST_IP, A_IP, 1, icmp_echo(8, FENCE_ID, 22, b""), 0x0203), pad=False)),
        ("an echo request to the broadcast MAC address", host_echo(23, bytes(range(56)), 0x0204, mac=BROADCAST)),
        # A host does not drop a packet for its Time to Live (RFC 1122 3.2.1.7).
        ("an echo request with TTL 0", host_echo(24, bytes(range(56)), 0x0205, ttl=0)),
    ]


def peer_of_a() -> str:
    """Part 3. Returns A's Terminal text."""
    frames = host_frames()
    peer = Peer()
    disk, pcap = RUN / "peer-A.img", RUN / "peer-A.pcap"
    a: Optional[Machine] = None
    try:
        for attempt in range(3):
            (peer.a_port,) = free_ports(1)
            try:
                a = boot("A", "02:00:00:00:00:01", disk, peer.a_port, peer.port, pcap)
                break
            except BaseException as error:
                if attempt == 2 or not port_taken(error):
                    raise
        assert a is not None
        text = ""
        try:
            before = peer_steps(a, peer, frames)
            burst_done = burst(a, peer, before)
            flooded, after = flood(a, peer, burst_done)
            text = a.screen()
        finally:
            text = shut_down(a, disk, "peer-A", text)
    finally:
        peer.close()

    # Every frame is counted once: by the stack (handled or dropped for a
    # reason) or by the card. None is lost between them: while the kernel's
    # ring is full, frames wait in the card.
    report = a.report()
    if (after["card_overruns"] > 0) != (report["overrun"] > 0) or after["card_overruns"] > report["overrun"]:
        raise AssertionError(f"A counted {after['card_overruns']} card overruns, the card {report['overrun']} frames")
    if report["tx_frames"] != after["tx"] or report["tx_frames"] != peer.answers:
        raise AssertionError(f"A's card sent {report['tx_frames']}, its stack counted {after['tx']}, "
                             f"the peer got {peer.answers}")
    if report["rx_frames"] != after["rx"]:
        raise AssertionError(f"A's card took {report['rx_frames']}, but its stack counted {after['rx']}")
    if (report["bad_length"], report["foreign"], report["dma"], report["socket"]) != (2, 1, 0, 0):
        raise AssertionError(f"A's card: {report}")
    if report["rx_frames"] + report["overrun"] + report["bad_length"] > peer.sent + flooded:
        raise AssertionError(f"A's card took more than the peer sent ({peer.sent} and {flooded} in the flood): {report}")
    capture = read_pcap(pcap)
    if len(capture) != report["tx_frames"] + report["rx_frames"]:
        raise AssertionError(f"A's capture has {len(capture)} frames, its report another count")
    say(f"part 3: at the end {after}; card {report}")
    return f"===== Terminal A (02:00:00:00:00:01, 10.0.0.1), the peer this script =====\n{text}"


def peer_steps(a: Machine, peer: Peer, frames: dict[str, bytes]) -> dict[str, int]:
    """Part 3 up to the burst: every step answers or drops what it is sent in
    a way known in advance, so `ip -s` must then show exactly the counts
    tallied here. Returns them."""
    # What `ip -s` must say, kept up to date as frames go out.
    expected = dict.fromkeys(("rx", "tx", "dropped", "arp_in", "arp_out", "icmp_in", "icmp_out", "udp_in",
                              "udp_out", *DROPS, "card_overruns"), 0)

    def handled(protocol: str) -> None:
        for key in ("rx", "tx", f"{protocol}_in", f"{protocol}_out"):
            expected[key] += 1

    fence = 0

    def fence_after(what: str) -> None:
        """An echo request whose answer must be the next frame A sends: A sent
        nothing for what came before it, and got past it."""
        nonlocal fence
        fence += 1
        peer.answer_to_echo(host_echo(100 + fence, struct.pack("!Q", fence), 0x0400 + fence),
                            f"the echo request after {what}")
        handled("icmp")

    def next_echo_request(mac: bytes, sequence: int, what: str) -> bytes:
        """A's next frame, which must be its ping's echo request to `mac`."""
        request = peer.next()
        identifier = struct.unpack_from("!H", request, 38)[0] if request is not None and len(request) >= 40 else 0
        want = a_echo_request(mac, identifier, sequence, peer.take_identification())
        if request != want:
            raise AssertionError(f"A's echo request {what}:\n  got      {show(request)}\n  expected {show(want)}")
        expected["tx"] += 1
        expected["icmp_out"] += 1
        return request

    def answer(request: bytes, identification: int, mac: bytes = HOST_MAC) -> None:
        peer.send(host_echo_reply(request, identification, mac))
        expected["rx"] += 1
        expected["icmp_in"] += 1

    a.focus_terminal()
    ticks_at = kernel_symbol("g_irq_count-[scheduler:")

    # The Linux host's frames, answered byte for byte. A learns the host's
    # MAC address from its ARP request, and answers the datagram from it.
    peer.send(frames["arp_request"])
    peer.expect(frames["arp_reply"], "the ARP request of frames.unsafe.mln")
    handled("arp")
    learned_at = a.read_word(ticks_at)
    peer.send(frames["echo_request"])
    peer.expect(frames["echo_reply"], "the echo request of frames.unsafe.mln")
    peer.take_identification()
    handled("icmp")
    listen = "udp listen 7 -n 1"
    start = a.start(listen)
    a.wait_for(start, listen, r"^udp: listening on port 7$")
    peer.send(frames["udp_hello"])
    peer.expect(frames["udp_reply"], "the datagram of frames.unsafe.mln")
    peer.take_identification()
    handled("udp")
    a.finish(start, listen).expect(0, r"udp: listening on port 7", r"udp: 6 bytes from 10\.0\.0\.2:41234: hello", "")
    say("part 3: the frames of frames.unsafe.mln answered byte for byte")

    # Broken frames, and frames from addresses no host can have: each is
    # dropped without a word and counted under its reason.
    foreign = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        foreign.bind(("127.0.0.1", 0))
        probes = broken_frames() + [("a frame from another host's port", None, None)]
        for what, frame, counter in probes:
            if frame is None:
                foreign.sendto(host_echo(30, bytes(8), 0x0301), ("127.0.0.1", peer.a_port))
            else:
                peer.send(frame)
            fence_after(what)
            if counter is not None:
                expected["rx"] += 1
                expected[counter] += 1
            say(f"  dropped: {what}")
    finally:
        foreign.close()
    for what, frame in answered_frames():
        peer.answer_to_echo(frame, what)
        handled("icmp")
        say(f"  answered: {what}")
    # An ARP probe asks from 0.0.0.0 (RFC 5227): answered, and nothing learned.
    probe = ethernet(BROADCAST, HOST_MAC, 0x0806, arp(1, HOST_MAC, bytes(4), bytes(6), A_IP))
    peer.send(probe)
    peer.expect(ethernet(HOST_MAC, A_MAC, 0x0806, arp(2, A_MAC, A_IP, HOST_MAC, bytes(4))), "an ARP probe")
    handled("arp")

    # A gratuitous ARP: 10.0.0.2 says it is at another MAC address now. It is
    # for no one, and gets no answer, but A holds 10.0.0.2 in its cache and
    # takes the new address (RFC 826's merge): its next ping goes there. A
    # second one moves 10.0.0.2 back.
    for mac in (NEW_MAC, HOST_MAC):
        peer.send(ethernet(BROADCAST, mac, 0x0806, arp(1, mac, HOST_IP, bytes(6), HOST_IP)))
        expected["rx"] += 1
        expected["not_for_us"] += 1
        fence_after(f"a gratuitous ARP from {mac.hex(':')}")
        if mac == NEW_MAC:
            line = "ping -c 1 10.0.0.2"
            start = a.start(line)
            answer(next_echo_request(NEW_MAC, 1, f"after 10.0.0.2 moved to {NEW_MAC.hex(':')}"), 0x0601, NEW_MAC)
            a.finish(start, line).expect(0, *ping_lines("10.0.0.2", 1))
    say("part 3: a gratuitous ARP moved 10.0.0.2, and A's ping went to its new MAC address")

    # A port goes with the process that held it: after Ctrl+C another
    # process takes it, and gets what comes to it.
    listen = "udp listen 9 -n 1"
    start = a.start(listen)
    a.wait_for(start, listen, r"^udp: listening on port 9$")
    a.os._press("c", CTRL)
    a.finish(start, listen).expect(130, r"udp: listening on port 9", r"\^C")
    start = a.start(listen)
    a.wait_for(start, listen, r"^udp: listening on port 9$")
    datagram = host_datagram(9, b"after ^C", 0x0501, source_port=40009)
    peer.send(datagram)
    peer.expect(datagram_reply(datagram, peer.take_identification()), "a datagram for port 9 after Ctrl+C")
    handled("udp")
    a.finish(start, listen).expect(0, r"udp: listening on port 9", r"udp: 8 bytes from 10\.0\.0\.2:40009: after \^C")

    # Empty datagrams, one to each of three `udp listen -n 1`. Each prints
    # it, sends it back and ends, and its shell must see it end: once, a
    # process that ended right after the compositor woke went unnoticed, and
    # the shell waited until some other process ended.
    listen = "udp listen 7 -n 1"
    for attempt in range(EMPTY_TRIES):
        start = a.start(listen)
        a.wait_for(start, listen, r"^udp: listening on port 7$")
        datagram = host_datagram(7, b"", 0x0701 + attempt, source_port=41100 + attempt)
        peer.send(datagram)
        peer.expect(datagram_reply(datagram, peer.take_identification()), f"empty datagram {attempt + 1}")
        handled("udp")
        a.finish(start, listen, ENDED_TIMEOUT_S).expect(
            0, r"udp: listening on port 7", rf"udp: 0 bytes from 10\.0\.0\.2:{41100 + attempt}: ?")
    # Port 0 means "no port to answer" (RFC 768): printed, not sent back.
    start = a.start(listen)
    a.wait_for(start, listen, r"^udp: listening on port 7$")
    peer.send(host_datagram(7, b"from port zero", 0x0711, source_port=0))
    expected["rx"] += 1
    expected["udp_in"] += 1
    a.finish(start, listen).expect(0, r"udp: listening on port 7", r"udp: 14 bytes from 10\.0\.0\.2:0: from port zero")
    fence_after("a datagram from port 0")
    say(f"part 3: {EMPTY_TRIES} empty datagrams each ended their `udp listen`; port 0 got no answer")

    # A ping whose second request goes unanswered: that one times out, the
    # third is answered, and each request goes a second after the one
    # before (the guest's clock can only run slow, so this is a lower bound).
    line = "ping -c 3 10.0.0.2"
    start = a.start(line)
    times = []
    for sequence in (1, 2, 3):
        request = next_echo_request(HOST_MAC, sequence, f"{sequence} of `{line}`")
        times.append(time.monotonic())
        if sequence != 2:
            answer(request, 0x0610 + sequence)
    a.finish(start, line).expect(
        0, r"PING 10\.0\.0\.2: 56 data bytes", r"64 bytes from 10\.0\.0\.2: icmp_seq=1 ttl=64 time=\d+\.\d\d ms",
        r"Request timeout for icmp_seq=2", r"64 bytes from 10\.0\.0\.2: icmp_seq=3 ttl=64 time=\d+\.\d\d ms",
        r"--- 10\.0\.0\.2 ping statistics ---", r"3 packets transmitted, 2 received, 33% packet loss")
    gaps = [later - earlier for earlier, later in zip(times, times[1:])]
    if min(gaps) < PACING_S:
        raise AssertionError(f"`{line}` sent its requests {', '.join(f'{gap:.2f}' for gap in gaps)} s apart, "
                             f"not a second")
    # A datagram nobody answers: `udp send` gives up.
    line = "udp send 10.0.0.2 9 x"
    start = a.start(line)
    want = ethernet(HOST_MAC, A_MAC, 0x0800,
                    ipv4(A_IP, HOST_IP, 17, udp(A_IP, HOST_IP, 49152, 9, b"x"), peer.take_identification()))
    got = peer.next()
    if got != want:
        raise AssertionError(f"A's datagram for `{line}`:\n  got      {show(got)}\n  expected {show(want)}")
    expected["tx"] += 1
    expected["udp_out"] += 1
    a.finish(start, line).expect(1, r"udp: no reply")
    say(f"part 3: a lost request timed out, requests {', '.join(f'{gap:.2f}' for gap in gaps)} s apart; "
        f"`udp send` gave up")

    # The tally holds no ARP request of A's. A learned 10.0.0.2 from the
    # first frame, and every ARP packet from 10.0.0.2 since kept it in date,
    # so A asks again only if its clock ran arp.LIFETIME_TICKS (60 s) past
    # the last of them before A used the address; Peer.next fails then. A's
    # clock moves only while the machine runs: all of this part up to here
    # took about 8,000 ticks in a run (`took`, printed with --verbose).
    took = (a.read_word(ticks_at) - learned_at) & 0xFFFFFFFF
    before = a.run("ip -s").counters()
    expected["dropped"] = sum(expected[key] for key in DROPPED)
    if before != expected:
        raise AssertionError("A's counters are not what was sent:\n" + "\n".join(
            f"  {key}: {before[key]}, expected {expected[key]}" for key in expected if before[key] != expected[key]))
    say(f"part 3: {len(probes)} broken frames dropped, each counted under its reason, in {took} ticks of A's "
        f"clock from learning 10.0.0.2: {before}")
    return before


def burst(a: Machine, peer: Peer, before: dict[str, int]) -> dict[str, int]:
    """The burst: more echo requests at once than the card's queue (32) and
    the kernel's ring (16) hold. A answers those it took, in order, each byte
    for byte; once it has gone quiet it must answer again. Returns `ip -s`."""
    requests = [host_echo(1000 + i, bytes((i + j) & 0xFF for j in range(56)), 0x1000 + i) for i in range(BURST)]
    for frame in requests:
        peer.send(frame)
    answered = 0
    last = -1
    deadline = time.monotonic() + COMMAND_TIMEOUT_S
    while True:
        a.check()
        got = peer.next(QUIET_S)
        if got is None:
            break
        if time.monotonic() > deadline:
            raise AssertionError("A did not go quiet after the burst")
        sequence = struct.unpack_from("!H", got, 40)[0] - 1000 if len(got) >= 42 else -1
        if not last < sequence < BURST:
            raise AssertionError(f"A's answer after the burst is out of order or not one: {show(got)}")
        want = echo_reply(requests[sequence], peer.take_identification())
        if got != want:
            raise AssertionError(f"A's answer to burst request {sequence}:\n  got      {show(got)}\n"
                                 f"  expected {show(want)}")
        last = sequence
        answered += 1
    # The ring was empty when the burst came, so its first 16 frames were taken.
    if answered < 16:
        raise AssertionError(f"A answered {answered} of {BURST} echo requests, fewer than its ring holds")
    finals = []
    for attempt in range(3):
        final = host_echo(5000 + attempt, bytes(range(56)), 0x2000 + attempt)
        finals.append(final)
        peer.send(final)
        got = peer.next()
        if got is not None:
            break
    else:
        raise AssertionError("A answered none of three echo requests sent after the burst")
    sequence = struct.unpack_from("!H", got, 40)[0] - 5000
    if not 0 <= sequence < len(finals) or got != echo_reply(finals[sequence], peer.take_identification()):
        raise AssertionError(f"A's answer after the burst: {show(got)}")
    say(f"part 3: burst of {BURST}: {answered} answered; then the echo request after it: "
        f"answered at try {len(finals)}")

    a.run("ip").expect(0, r"eth0: mac 02:00:00:00:00:01 inet 10\.0\.0\.1/24",
                       r"rx \d+ frames, tx \d+ frames, dropped [1-9]\d*")
    after = a.run("ip -s").counters()
    check_counters("A", after)
    took = answered + 1
    for key in ("rx", "tx", "icmp_in", "icmp_out"):
        if after[key] != before[key] + took:
            raise AssertionError(f"A: {key} went from {before[key]} to {after[key]}, but it answered {took} more")
    for key in ("arp_in", "arp_out", "udp_in", "udp_out", *DROPS):
        if after[key] != before[key]:
            raise AssertionError(f"A: {key} went from {before[key]} to {after[key]} in the burst")
    if after["card_overruns"] <= before["card_overruns"]:
        raise AssertionError(f"the burst did not overflow the card: {after}")
    return after


# The flood's sender, run as a process of its own so that this script's
# threads neither slow it nor are slowed by it. It sends from the peer's own
# socket, handed down as a file descriptor (A's card drops frames from any
# other address), as fast as it can until its stdin closes; then it prints
# how many it sent. The socket is the peer's, non-blocking, so a send the
# host refuses for a moment is skipped.
FLOODER = r"""
import socket, sys, threading
out = socket.socket(fileno=int(sys.argv[1]))
to, frame = ("127.0.0.1", int(sys.argv[2])), bytes.fromhex(sys.argv[3])
stop = threading.Event()
threading.Thread(target=lambda: (sys.stdin.read(), stop.set()), daemon=True).start()
print("flooding", flush=True)
sent = 0
while not stop.is_set():
    for _ in range(200):
        try:
            out.sendto(frame, to)
            sent += 1
        except OSError:
            pass
out.detach()
print(sent, flush=True)
"""


class Flood:
    """Frames for another card on the link, sent to A without pause."""

    def __init__(self, peer: Peer):
        fd = peer.socket.fileno()
        frame = ethernet(OTHER_MAC, HOST_MAC, 0x0800, bytes(46))
        self._proc = subprocess.Popen([sys.executable, "-c", FLOODER, str(fd), str(peer.a_port), frame.hex()],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, pass_fds=(fd,))
        if self._proc.stdout.readline().strip() != "flooding":  # the first frames are on their way
            self._proc.kill()
            raise AssertionError("the flood's sender did not start")
        self.started = time.monotonic()

    def going(self) -> bool:
        return self._proc.poll() is None

    def stop(self) -> int:
        """Ends the flood; returns how many frames it sent."""
        try:
            out, _ = self._proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            out, _ = self._proc.communicate()
        words = out.split()
        return int(words[-1]) if words and words[-1].isdigit() else 0


def flood(a: Machine, peer: Peer, before: dict[str, int]) -> tuple[int, dict[str, int]]:
    """The flood: frames for another card, as fast as one process sends
    them, far more than A takes. The card drops what A has no room for, so
    the guest goes on; and the network thread takes a few frames at a time
    and runs its timers in between, so `ping` to an address nobody answers
    for gives up on time (three ARP requests 250 ticks apart) while the flood
    goes on. Before both were so, the flood froze the guest, then the
    stack's timers, and the ping waited for the flood to end. Returns how
    many frames the flood sent, and `ip -s` once A has taken what was left."""
    ticks_at = kernel_symbol("g_irq_count-[scheduler:")
    line = "ping -c 1 10.0.0.9"
    stream = Flood(peer)
    try:
        look = (time.monotonic(), a.read_word(ticks_at))
        first_tick = look[1]

        def clock_goes() -> None:
            """The kernel's tick count moved since the last look."""
            nonlocal look
            if time.monotonic() - look[0] < TICK_LOOK_S:
                return
            tick = a.read_word(ticks_at)
            if tick - look[1] <= 0:
                raise AssertionError(f"the kernel's tick count stood at {tick} for "
                                     f"{time.monotonic() - look[0]:.1f} s of flood")
            look = (time.monotonic(), tick)

        a.run("ip").expect(0, r"eth0: mac 02:00:00:00:00:01 inet 10\.0\.0\.1/24",
                           r"rx \d+ frames, tx \d+ frames, dropped \d+")
        clock_goes()
        start = a.start(line)
        while EXIT.search(a._after(start, line, a.screen()) or "") is None:
            if time.monotonic() - stream.started > FLOOD_LIMIT_S:
                raise AssertionError(f"`{line}` did not end in {FLOOD_LIMIT_S:.0f} s of flood: "
                                     f"the stack's timers did not run")
            time.sleep(POLL_S)
            clock_goes()
        if not stream.going():
            raise AssertionError("the flood ended before the ping did")
        lasted = time.monotonic() - stream.started
        ticks = a.read_word(ticks_at) - first_tick
    finally:
        flooded = stream.stop()
    a.finish(start, line).expect(
        1, r"PING 10\.0\.0\.9: 56 data bytes", r"ping: 10\.0\.0\.9: unreachable",
        r"--- 10\.0\.0\.9 ping statistics ---", r"1 packets transmitted, 0 received, 100% packet loss")
    asked = []
    while (frame := peer.next(QUIET_S)) is not None:
        asked.append(frame)
    if asked != [a_arp_request(NOBODY_IP)] * 3:
        raise AssertionError("A's frames during the flood were not its three ARP requests for 10.0.0.9:\n"
                             + "\n".join(map(show, asked)))
    say(f"part 3: flood of {flooded} frames in {lasted:.1f} s ({flooded / lasted:.0f}/s), {ticks} ticks: "
        f"`ip` finished, `{line}` said unreachable")

    # The frames the card still held when the flood stopped are taken by
    # now; `ip -s` twice with the same rx shows it.
    after = a.run("ip -s").counters()
    for _ in range(5):
        again = a.run("ip -s").counters()
        if again["rx"] == after["rx"]:
            break
        after = again
    check_counters("A", after)
    took = after["rx"] - before["rx"]
    if took <= 0 or after["not_for_us"] - before["not_for_us"] != took:
        raise AssertionError(f"A took {took} frames in the flood, all for another card; counters "
                             f"before {before}, after {after}")
    if after["card_overruns"] <= before["card_overruns"]:
        raise AssertionError(f"the flood did not overflow the card: {after}")
    for key in ("tx", "arp_out"):
        if after[key] != before[key] + 3:
            raise AssertionError(f"A: {key} went from {before[key]} to {after[key]}, not the 3 ARP requests")
    for key in ("arp_in", "icmp_in", "icmp_out", "udp_in", "udp_out", "short", "bad_checksum", "unsupported",
                "no_port", "queue_full"):
        if after[key] != before[key]:
            raise AssertionError(f"A: {key} went from {before[key]} to {after[key]} in the flood")
    return flooded, after


# --- 4: no network ------------------------------------------------------------------------------

def no_network() -> str:
    """Part 4: a machine started without a network. Returns its Terminal text."""
    disk = RUN / "nonet.img"
    machine = launch("N", disk, [])
    text = ""
    try:
        machine.focus_terminal()
        machine.run("ip").expect(0, r"eth0: down \(no network\)")
        machine.run("ip -s ").expect(0, r"eth0: down \(no network\)")  # sh passes the trailing space
        machine.run("ping 10.0.0.2").expect(1, r"ping: no network")
        machine.run("udp send 10.0.0.2 7 hello").expect(1, r"udp: no network")
        for line in ("ping -x 10.0.0.2", "ping -c 65536 10.0.0.2"):
            machine.run(line).expect(1, r"usage: ping <address> \[-c count\]")
        text = machine.screen()
    finally:
        text = shut_down(machine, disk, "nonet", text)
    if "net: no network" not in machine.log.splitlines():
        raise AssertionError(f"no `net: no network` in its boot log:\n{machine.log[-2000:]}")
    say("part 4: no network: ip, ping and udp say so")
    return f"===== Terminal of a machine with no network =====\n{text}"


def publish() -> None:
    """Puts this run's Terminal text, logs and captures in qa/outputs/net-e2e,
    in place of the last run's, and removes the run's folder. A run that
    ends at the same moment may win the race for the name; this one's are
    then gone, which is all that is lost."""
    staging = ARTIFACTS.with_name(f"{ARTIFACTS.name}.{RUN.name}")
    try:
        shutil.copytree(RUN, staging, ignore=shutil.ignore_patterns("*.img"))
        staging.chmod(0o755)  # mkdtemp made the run's folder for its owner alone
        shutil.rmtree(ARTIFACTS, ignore_errors=True)
        try:
            staging.rename(ARTIFACTS)
        except OSError:
            pass
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(RUN, ignore_errors=True)


def main() -> int:
    global VERBOSE, RUN
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--part", choices=("pair", "peer", "nonet", "all"), default="all",
                        help="pair: parts 1 and 2, two machines; peer: part 3, this script as A's peer; "
                             "nonet: part 4, a machine with no network")
    parser.add_argument("--verbose", "-v", action="store_true", help="say what each step found, and show the Terminals")
    args = parser.parse_args()
    VERBOSE = args.verbose
    if not FIRMWARE.exists() or not DISK.exists():
        print("FAIL: build firmware and disk first (make build)")
        return 1
    SCRATCH.mkdir(parents=True, exist_ok=True)
    RUN = Path(tempfile.mkdtemp(prefix="run-", dir=SCRATCH))
    transcripts = []
    failure: Optional[BaseException] = None
    try:
        if args.part in ("pair", "all"):
            transcripts.append(two_machines())
        if args.part in ("peer", "all"):
            transcripts.append(peer_of_a())
        if args.part in ("nonet", "all"):
            transcripts.append(no_network())
    except (AssertionError, MyOSError, OSError) as error:
        failure = error
    finally:
        publish()
    if failure is not None:
        print(f"FAIL: {failure}")
        print(f"Terminal text, guest logs and captures: {ARTIFACTS.relative_to(REPO_ROOT)}")
        return 1
    if VERBOSE:
        print("\n\n".join(transcripts))
    parts = {"pair": "two machines: ip, ping both ways, unreachable, udp both ways",
             "peer": "a Linux host's frames answered byte for byte, broken frames and impossible addresses "
                     "dropped, a gratuitous ARP followed, a port freed by Ctrl+C, empty datagrams, timeouts, "
                     "a burst of 200 and a flood survived",
             "nonet": "no network: ip, ping and udp say so"}
    done = [text for part, text in parts.items() if args.part in (part, "all")]
    print("PASS: " + "; ".join(done))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
