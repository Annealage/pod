"""Exercise the pod transaction against an erase-accurate target model."""

import importlib
import struct
import sys
import types
import zlib
from pathlib import Path

import pytest


BASE = 0x08000000
RAM = 0x20010000
BUFFER = 0x20000000
READ, WRITE, MASS_ERASE, RAM_WRITE, FINISH = range(1, 6)


def header(op, addr=0, length=0, arg=0):
    return struct.pack("<BIII", op, addr, length, arg)


class Socket:
    def __init__(self, incoming, fail_send_after=None):
        self.incoming = bytearray(incoming)
        self.outgoing = bytearray()
        self.fail_send_after = fail_send_after

    def readinto(self, view):
        count = min(len(view), len(self.incoming))
        view[:count] = self.incoming[:count]
        del self.incoming[:count]
        return count

    def send(self, data):
        if self.fail_send_after is not None:
            room = self.fail_send_after - len(self.outgoing)
            if room <= 0:
                raise OSError("connection lost")
            data = data[:room]
        self.outgoing.extend(data)
        return len(data)

    def sendall(self, data):
        while data:
            n = self.send(data)
            data = data[n:]


class Memory:
    def __init__(self, initial, buffer_size):
        self.flash = bytearray(initial)
        self.ram = {}
        self.buffer_size = buffer_size
        self.mode = None
        self.events = []

    def get(self, addr, length):
        if BASE <= addr and addr + length <= BASE + len(self.flash):
            assert self.mode == 3, "flash is visible only in verify mode"
            self.events.append(("read", addr, length))
            return bytes(self.flash[addr - BASE:addr - BASE + length])
        return bytes(self.ram.get(addr + i, 0) for i in range(length))

    def put(self, addr, data):
        assert addr >= 0x20000000, "MEM-AP must not write flash directly"
        if BUFFER <= addr < RAM:
            assert addr + len(data) <= BUFFER + self.buffer_size, "program buffer overflow"
        for i, value in enumerate(data):
            self.ram[addr + i] = value
        self.events.append(("ram-write", addr, len(data)))

    def read_block32(self, addr, count):
        data = self.get(addr, 4 * count)
        return list(struct.unpack("<%dI" % count, data))

    def write_block32(self, addr, words):
        self.put(addr, struct.pack("<%dI" % len(words), *words))

    def read8(self, addr):
        return self.get(addr, 1)[0]

    def write8(self, addr, value):
        self.put(addr, bytes([value]))

    def write16(self, addr, value):
        self.put(addr, struct.pack("<H", value))

    def write32(self, addr, value):
        self.put(addr, struct.pack("<I", value))


class Core:
    def __init__(self, memory):
        self.memory = memory

    def is_halted(self):
        return True

    def reset_and_halt(self):
        self.memory.events.append(("reset-halt",))
        return True

    def halt(self):
        self.memory.events.append(("halt",))


@pytest.fixture
def modules(monkeypatch):
    # A private package avoids depending on, or changing, other tests' pod stubs.
    root = Path(__file__).resolve().parents[2] / "mpy" / "annealage_pod"
    package = types.ModuleType("_txn_test_pod")
    package.__path__ = [str(root)]
    debug = types.ModuleType("_txn_test_pod.debug")
    debug.__path__ = [str(root / "debug")]
    dap = types.ModuleType("_txn_test_pod.debug.swd_dap")
    for name in ("S_HALT", "S_RESET_ST", "DHCSR", "DBGKEY", "C_DEBUGEN", "C_HALT", "C_MASKINTS"):
        setattr(dap, name, 0)
    dap.LinkError = type("LinkError", (Exception,), {})
    net = types.ModuleType("_txn_test_pod.debug.netutil")

    def recv_into(sock, view, **kwargs):
        got = 0
        while got < len(view):
            n = sock.readinto(view[got:])
            if not n:
                break
            got += n
        return got

    def send_all(sock, data, **kwargs):
        sock.sendall(data)
        return len(data)

    net.recv_into = recv_into
    net.send_all = send_all
    for name, module in ((package.__name__, package), (debug.__name__, debug),
                         (dap.__name__, dap), (net.__name__, net)):
        monkeypatch.setitem(sys.modules, name, module)
    txn = importlib.import_module("_txn_test_pod.debug.flash_transaction")
    monkeypatch.setattr(txn, "time", types.SimpleNamespace(sleep_ms=lambda ms: None))
    flm = importlib.import_module("_txn_test_pod.debug.flm")
    yield txn, flm
    for name in list(sys.modules):
        if name.startswith("_txn_test_pod."):
            sys.modules.pop(name, None)


class Target:
    def __init__(self, modules, size=8192, page=1024, sectors=None):
        self.txn, flm = modules
        initial = bytes((i * 37 + 11) & 255 for i in range(size))
        self.initial = initial
        self.ap = Memory(initial, page)
        self.cm = Core(self.ap)
        self.algo = dict(flash_base=BASE, flash_size=size, page_size=page,
                         page_buffer=page, sectors=sectors or [(0, size)], begin_data=BUFFER,
                         load_address=BUFFER + 0x40000, instructions=b"\x00" * 4,
                         pc_init=1, pc_unInit=2, pc_erase_sector=3,
                         pc_program_page=4, pc_eraseAll=5)
        self.fl = flm.FLMFlasher(self.ap, self.cm, self.algo)
        self.fl._loaded = True
        self.fl._call = self.call
        self.erases = []
        self.programs = []
        self.fail_erase = False
        self.progress = {"erased": [], "programmed": 0, "received": 0, "ram": False}

    def call(self, pc, r0=0, r1=0, r2=0, r3=0, **kwargs):
        ap = self.ap
        if pc == 1:
            assert ap.mode is None
            ap.mode = r2
            ap.events.append(("init", r2))
        elif pc == 2:
            assert ap.mode == r0
            ap.events.append(("uninit", r0))
            ap.mode = None
        elif pc == 3:
            assert ap.mode == 1
            size = self.fl.sector_size(r0)
            assert self.fl.sector_base(r0) == r0
            self.erases.append((r0, size))
            ap.events.append(("erase", r0, size))
            ap.flash[r0 - BASE:r0 - BASE + size] = b"\xff" * size
            if self.fail_erase:
                raise OSError("erase failed")
        elif pc == 4:
            assert ap.mode == 2
            assert r1 <= self.fl.page_size
            data = ap.get(r2, r1)
            off = r0 - BASE
            assert 0 <= off and off + r1 <= len(ap.flash)
            assert all((old & new) == new for old, new in zip(ap.flash[off:off + r1], data))
            ap.flash[off:off + r1] = data
            self.programs.append((r0, r1))
            ap.events.append(("program", r0, r1))
        elif pc == 5:
            assert ap.mode == 1
            ap.flash[:] = b"\xff" * len(ap.flash)
            ap.events.append(("mass-erase",))
        else:
            raise AssertionError("unexpected FLM entry")
        return 0

    def run(self, incoming, *, verify=True, ranges=None, fail_send_after=None):
        sock = Socket(incoming, fail_send_after)
        self.txn.run(sock, self.fl, self.ap, self.cm, ranges, verify, self.progress)
        return sock


def write_request(addr, data, crc=None):
    return header(WRITE, addr, len(data), zlib.crc32(data) if crc is None else crc) + data


def test_mapped_read_and_complete_sector_write_preserve_image(modules):
    t = Target(modules)
    image = bytearray(t.initial)
    image[120:150] = b"x" * 30
    image[4090:4102] = b"y" * 12
    sock = t.run(header(READ, BASE, len(image)) + write_request(BASE, image) + header(FINISH))
    assert sock.outgoing[:len(image) + 2] == b"\x00" + t.initial + b"\x00"
    assert sock.outgoing[len(image) + 2:] == b"\x00" * 4  # erase, two chunks, verify; no FINISH ack
    assert t.ap.flash == image
    assert t.erases == [(BASE, len(image))]
    assert t.ap.events.index(("init", 3)) < t.ap.events.index(("uninit", 3)) < t.ap.events.index(("erase", BASE, len(image)))
    assert max(event[2] for event in t.ap.events if event[0] == "read") <= 4096
    assert len(t.programs) == 8


def test_large_sector_and_program_units_larger_than_transport(modules):
    size = 128 * 1024
    t = Target(modules, size=size, page=8192)
    image = bytes((i * 13) & 255 for i in range(size))
    sock = t.run(write_request(BASE, image) + header(FINISH))
    assert t.ap.flash == image
    assert t.erases == [(BASE, size)]
    assert t.programs == [(BASE + i, 8192) for i in range(0, size, 8192)]
    assert sock.outgoing == b"\x00" * (1 + size // 4096 + 1)
    assert t.progress["received"] == size and t.progress["programmed"] == size


def test_verify_failure_has_no_final_success(modules):
    t = Target(modules)
    image = bytes([0x42]) * len(t.initial)
    sock = Socket(write_request(BASE, image, crc=0) + header(FINISH))
    with pytest.raises(Exception):
        t.txn.run(sock, t.fl, t.ap, t.cm, None, True, t.progress)
    assert t.ap.flash == image
    assert sock.outgoing == b"\x00" * 3  # erase and both chunks only
    assert t.erases == [(BASE, len(image))]


def test_read_disconnect_does_not_erase(modules):
    t = Target(modules)
    sock = Socket(header(READ, BASE, len(t.initial)), fail_send_after=100)
    with pytest.raises(Exception):
        t.txn.run(sock, t.fl, t.ap, t.cm, None, True, t.progress)
    assert len(sock.outgoing) == 100
    assert not t.erases
    assert t.ap.flash == t.initial


def test_disconnect_after_erase_records_attempted_sector(modules):
    t = Target(modules)
    sock = Socket(header(WRITE, BASE, len(t.initial), 0) + b"a" * 100)
    with pytest.raises(Exception):
        t.txn.run(sock, t.fl, t.ap, t.cm, None, True, t.progress)
    assert t.erases == [(BASE, len(t.initial))]
    assert [tuple(r) for r in t.progress["erased"]] == [(BASE, BASE + len(t.initial))]
    assert t.ap.flash == b"\xff" * len(t.initial)


def test_failed_erase_is_recorded_before_attempt(modules):
    t = Target(modules)
    t.fail_erase = True
    with pytest.raises(Exception):
        t.run(header(WRITE, BASE, len(t.initial), 0))
    assert [tuple(r) for r in t.progress["erased"]] == [(BASE, BASE + len(t.initial))]
    assert t.erases == [(BASE, len(t.initial))]

@pytest.mark.parametrize("addr,length,ranges", [
    (BASE + 1, 8192, None),
    (BASE, 4096, None),
    (BASE + 8192, 8192, None),
    (BASE, 8192, [(BASE, BASE + 4096)]),
])
def test_invalid_sector_bounds_never_erase(modules, addr, length, ranges):
    t = Target(modules)
    with pytest.raises(Exception):
        t.run(header(WRITE, addr, length), ranges=ranges)
    assert not t.erases
    assert t.ap.flash == t.initial


def test_ram_is_written_after_flash_with_reset_halt(modules):
    t = Target(modules)
    image = b"\xa5" * len(t.initial)
    ram_data = b"RAM payload"
    sock = t.run(write_request(BASE, image) + header(RAM_WRITE, RAM, len(ram_data)) + ram_data + header(FINISH))
    assert t.ap.flash == image
    assert t.ap.get(RAM, len(ram_data)) == ram_data
    assert t.ap.events.index(("reset-halt",)) > max(i for i, e in enumerate(t.ap.events) if e[0] == "program")
    assert t.ap.events.index(("reset-halt",)) < t.ap.events.index(("ram-write", RAM, 4))
    assert t.progress["ram"] is True
    assert sock.outgoing == b"\x00" * 6


@pytest.mark.parametrize("addr,ranges", [(BASE, None), (RAM, [(RAM, RAM + 16)])])
def test_ram_protection_prevents_writes(modules, addr, ranges):
    t = Target(modules)
    with pytest.raises(Exception):
        t.run(header(RAM_WRITE, addr, 4) + b"abcd", ranges=ranges)
    assert t.ap.flash == t.initial
    assert t.ap.get(RAM, 4) == b"\x00" * 4
    assert not t.erases


@pytest.mark.parametrize("op", [READ, WRITE, MASS_ERASE])
def test_flash_commands_rejected_after_ram(modules, op):
    t = Target(modules)
    request = header(RAM_WRITE, RAM, 4) + b"data" + header(op, BASE, len(t.initial))
    with pytest.raises(Exception):
        t.run(request)
    assert t.ap.get(RAM, 4) == b"data"
    assert not t.erases
    assert t.ap.flash == t.initial


def test_mass_erase_is_explicit_and_finish_has_no_ack(modules):
    t = Target(modules)
    sock = t.run(header(MASS_ERASE) + header(FINISH))
    assert t.ap.flash == b"\xff" * len(t.initial)
    assert ("mass-erase",) in t.ap.events
    assert sock.outgoing == b"\x00"


def test_mass_erase_then_writes_do_not_erase_sectors_again(modules):
    t = Target(modules, size=12288, page=1024, sectors=[(0, 4096)])
    first = b"\x31" * 4096
    last = b"\x72" * 4096
    sock = t.run(header(MASS_ERASE) + write_request(BASE, first)
                 + write_request(BASE + 8192, last) + header(FINISH))
    assert t.ap.flash == first + b"\xff" * 4096 + last
    assert t.ap.events.count(("mass-erase",)) == 1
    assert t.erases == []
    assert sock.outgoing == b"\x00" * 7


def test_failed_mass_erase_cannot_program_image(modules):
    t = Target(modules)
    original_call = t.fl._call

    def call(pc, *args, **kwargs):
        if pc == t.algo["pc_eraseAll"]:
            t.ap.events.append(("mass-erase",))
            t.ap.flash[:4096] = b"\xff" * 4096
            raise OSError("mass erase failed")
        return original_call(pc, *args, **kwargs)

    t.fl._call = call
    image = b"\x42" * len(t.initial)
    sock = Socket(header(MASS_ERASE) + write_request(BASE, image) + header(FINISH))
    with pytest.raises(OSError, match="mass erase failed"):
        t.txn.run(sock, t.fl, t.ap, t.cm, None, True, t.progress)
    assert t.ap.events.count(("mass-erase",)) == 1
    assert t.erases == []
    assert t.programs == []
    assert t.ap.flash == b"\xff" * 4096 + t.initial[4096:]
    assert sock.outgoing == b""
    assert [tuple(r) for r in t.progress["erased"]] == [(BASE, BASE + len(image))]


def test_finish_does_not_consume_or_execute_following_command(modules):
    t = Target(modules)
    sock = t.run(header(FINISH) + header(MASS_ERASE))
    assert sock.incoming == header(MASS_ERASE)
    assert sock.outgoing == b""
    assert t.ap.flash == t.initial


def test_partial_final_program_unit_does_not_cross_sector(modules):
    t = Target(modules, size=12288, page=8192)
    image = bytes((i * 7) & 255 for i in range(12288))
    t.run(write_request(BASE, image) + header(FINISH))
    assert t.ap.flash == image
    assert t.programs == [(BASE, 8192), (BASE + 8192, 4096)]
    assert t.erases == [(BASE, 12288)]


def test_nonuniform_sector_writes_leave_other_sectors_untouched(modules):
    t = Target(modules, size=16384, page=1024,
               sectors=[(0, 4096), (8192, 8192)])
    small = b"\x31" * 4096
    large = b"\x72" * 8192
    t.run(write_request(BASE, small) + write_request(BASE + 8192, large)
          + header(FINISH))
    assert t.ap.flash == small + t.initial[4096:8192] + large
    assert t.erases == [(BASE, 4096), (BASE + 8192, 8192)]


def test_verify_disabled_still_completes_and_reports_errors(modules):
    t = Target(modules)
    image = b"\x23" * len(t.initial)
    sock = t.run(write_request(BASE, image, crc=0) + header(FINISH), verify=False)
    assert t.ap.flash == image
    assert sock.outgoing == b"\x00" * 4
    assert not any(event[0] == "read" for event in t.ap.events)


def test_incomplete_staged_page_tracks_received_separately(modules):
    t = Target(modules, size=16384, page=8192)
    sock = Socket(header(WRITE, BASE, 16384) + b"\x44" * 4096)
    with pytest.raises(Exception):
        t.txn.run(sock, t.fl, t.ap, t.cm, None, False, t.progress)
    assert t.progress["received"] == 4096
    assert t.progress["programmed"] == 0
    assert not t.programs
    assert t.erases == [(BASE, 16384)]
    assert t.ap.flash == b"\xff" * 16384


@pytest.fixture
def wrapper(modules, monkeypatch):
    """Run the real ops wrapper and transaction without binding a socket."""
    import socket

    pio = types.ModuleType("_txn_test_pod.debug.swd_pio")
    pio.DEFAULT_CLKDIV = 16
    pinmap = types.ModuleType("_txn_test_pod._rp2_pinmap")
    monkeypatch.setitem(sys.modules, pio.__name__, pio)
    monkeypatch.setitem(sys.modules, pinmap.__name__, pinmap)
    ops = importlib.import_module("_txn_test_pod.debug.ops")
    net = ops.netutil

    class Server:
        def setsockopt(self, *args):
            pass

        def bind(self, *args):
            pass

        def listen(self, *args):
            pass

        def close(self):
            pass

    class Connection(Socket):
        def close(self):
            pass

    def invoke(target, incoming, fail_send_after=None):
        cl = Connection(incoming, fail_send_after)
        monkeypatch.setattr(socket, "socket", lambda *args: Server())
        monkeypatch.setattr(net, "accept", lambda *args: (cl, None), raising=False)
        monkeypatch.setattr(ops, "_check_flm_installed", lambda: None)
        monkeypatch.setattr(ops, "_ensure", lambda **kwargs: (None, target.ap, target.cm))
        monkeypatch.setattr(ops, "_require_flm", lambda: target.fl)
        monkeypatch.setattr(ops, "_flm_begin", lambda fl: None)
        return ops.flash_image_stream(), cl

    return invoke


def test_ram_only_partial_write_failure_leaves_core_halted(modules, wrapper):
    t = Target(modules)
    t.cm.resume = lambda: t.ap.events.append(("resume",))
    t.cm.sysreset = lambda: t.ap.events.append(("sysreset",))
    # One accepted chunk followed by EOF: target SRAM already contains data.
    result, sock = wrapper(t, header(RAM_WRITE, RAM, 8192) + b"\x5a" * 4096)
    assert result["ok"] is False
    assert result["ram"] is True
    assert result["state"]["halted"] is True
    assert t.ap.get(RAM, 4096) == b"\x5a" * 4096
    assert not any(e[0] in ("resume", "sysreset") for e in t.ap.events)
    assert sum(e[0] == "reset-halt" for e in t.ap.events) == 1
    assert ("halt",) in t.ap.events
    assert sock.outgoing[-1:] != b"\x00"


def test_original_error_and_failed_halt_cleanup_are_reported_separately(modules, wrapper):
    t = Target(modules)

    def fail_halt():
        raise OSError("cleanup SWD failure")

    t.cm.halt = fail_halt
    result, _ = wrapper(t, header(WRITE, BASE, len(t.initial)) + b"short")
    assert result["ok"] is False
    assert "short transaction read" in result["err"]
    assert "cleanup SWD failure" in result["cleanup_error"]
    assert result["state"]["halted"] is None
    assert [tuple(r) for r in result["erased"]] == [(BASE, BASE + len(t.initial))]


def test_mass_erase_ack_disconnect_reports_attempt_and_halts(modules, wrapper):
    t = Target(modules)
    result, _ = wrapper(t, header(MASS_ERASE), fail_send_after=0)
    assert result["ok"] is False
    assert "connection lost" in result["err"]
    assert [tuple(r) for r in result["erased"]] == [(BASE, BASE + len(t.initial))]
    assert result["state"]["halted"] is True
    assert ("halt",) in t.ap.events
    assert not any(e[0] == "reset-halt" for e in t.ap.events)
    assert t.ap.flash == b"\xff" * len(t.initial)


@pytest.mark.parametrize("capacity", [None, 4096])
def test_large_page_requires_declared_full_program_buffer_before_erase(modules, capacity):
    t = Target(modules, size=16384, page=8192)
    if capacity is None:
        del t.algo["page_buffer"]
    else:
        t.algo["page_buffer"] = capacity
    with pytest.raises(Exception):
        t.run(header(WRITE, BASE, 16384))
    assert not t.erases
    assert not t.progress["erased"]
    assert t.ap.flash == t.initial


@pytest.mark.parametrize("mode", [1, 2])
def test_uninit_failure_does_not_mask_operation_error(modules, wrapper, mode):
    t = Target(modules)
    original_uninit = t.fl.uninit

    def fail_uninit(fnc):
        if fnc == mode:
            raise OSError("UnInit cleanup failure")
        return original_uninit(fnc)

    t.fl.uninit = fail_uninit
    if mode == 1:
        t.fail_erase = True
        request = header(WRITE, BASE, len(t.initial))
        primary = "erase failed"
    else:
        request = header(WRITE, BASE, len(t.initial)) + b"short"
        primary = "short transaction read"
    result, _ = wrapper(t, request)
    assert result["ok"] is False
    assert primary in result["err"]
    assert any("UnInit cleanup failure" in str(error)
               for error in result["cleanup_errors"])
    assert result["state"]["halted"] is True
    assert not any(event[0] == "reset-halt" for event in t.ap.events)


@pytest.mark.parametrize("phase", ["init", "read", "verify"])
def test_link_error_after_modified_sector_never_restarts_or_retries(modules, wrapper, phase):
    t = Target(modules, size=16384, page=1024, sectors=[(0, 8192)])
    link_error = sys.modules["_txn_test_pod.debug.swd_dap"].LinkError
    original_call = t.fl._call
    original_get = t.ap.get
    failures = []

    def call(pc, r0=0, r1=0, r2=0, r3=0, **kwargs):
        if phase == "init" and pc == 1 and r2 == 1 and t.erases:
            failures.append("init")
            raise link_error("lost SWD during Init")
        return original_call(pc, r0, r1, r2, r3, **kwargs)

    def get(addr, length):
        if phase in ("read", "verify") and BASE + 8192 <= addr < BASE + 16384:
            failures.append(phase)
            raise link_error("lost SWD during " + phase)
        return original_get(addr, length)

    t.fl._call = call
    t.ap.get = get
    t.ap.reconnect = lambda **kwargs: t.ap.events.append(("reconnect",))
    t.cm.resume = lambda: t.ap.events.append(("resume",))
    t.cm.sysreset = lambda: t.ap.events.append(("sysreset",))
    first = write_request(BASE, b"\x41" * 8192)
    second = (header(READ, BASE + 8192, 8192) if phase == "read" else
              write_request(BASE + 8192, b"\x52" * 8192))
    result, _ = wrapper(t, first + second + header(FINISH))
    assert result["ok"] is False
    assert "lost SWD" in result["err"]
    assert failures == [phase]
    assert result["state"]["halted"] is True
    assert t.ap.flash[:8192] == b"\x41" * 8192
    assert not any(event[0] in ("reconnect", "reset-halt", "resume", "sysreset")
                   for event in t.ap.events)


def test_ram_phase_missed_vector_catch_never_writes_or_resumes(modules, wrapper):
    t = Target(modules)

    def miss_vector():
        t.ap.events.append(("reset-halt",))
        return False

    t.cm.reset_and_halt = miss_vector
    t.cm.resume = lambda: t.ap.events.append(("resume",))
    t.cm.sysreset = lambda: t.ap.events.append(("sysreset",))
    result, sock = wrapper(t, header(RAM_WRITE, RAM, 4) + b"data" + header(FINISH))
    assert result["ok"] is False
    assert "vector" in result["err"].lower()
    assert result["ram_halt"] == "in_place"
    assert result["state"]["halted"] is True
    assert t.ap.get(RAM, 4) == b"\x00" * 4
    assert not result["ram_modified"]
    assert not any(event[0] in ("resume", "sysreset") for event in t.ap.events)
    assert sock.outgoing == b"\x01"
