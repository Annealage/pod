"""Routes, host locks and local-bench registration."""

import json
import struct
import sys
from contextlib import contextmanager
from types import ModuleType, SimpleNamespace

import pytest

from pod import local, locks
from pod.backend import debug_backend
from pod.client import LocalBenchError, Pod, PodConflictError
from pod.pyocd_backend import PyocdBackend, _regname
from pod.routes import RouteError, has_pod_handles, instruments_pod, route

POD_ENTRY = {"hostname": "p.local", "addr4": "10.0.0.2",
             "dut": {"usb": {"conn": "agent-direct"}}}


class TestRoutes:
    def test_undeclared_channels_default_to_pod(self):
        for channel in ("debug", "uart", "instruments"):
            assert route(POD_ENTRY, channel) == {"via": "pod"}

    @pytest.mark.parametrize("usb", [
        {"conn": "agent-direct"},
        {"connection": "agent-direct"},
        {"conn": "agent-direct", "connection": "agent-direct"},
        {"conn": "", "connection": "agent-direct"},
        {"conn": "agent-direct", "connection": ""},
    ])
    def test_usb_route_reads_the_dut_usb_block(self, usb):
        assert route({"dut": {"usb": usb}}, "usb") == {"via": "agent-direct"}

    @pytest.mark.parametrize("top_level", [None, {"via": "pod-host"}])
    def test_conflicting_nested_usb_routes_are_rejected(self, top_level):
        entry = {"dut": {"usb": {"conn": "pod-host", "connection": "agent-direct"}}}
        if top_level is not None:
            entry["usb"] = top_level
        with pytest.raises(RouteError, match="conn.*connection.*conflict"):
            route(entry, "usb")

    def test_top_level_usb_route_overrides_nested_route(self):
        entry = {"usb": {"via": "pod-host"},
                 "dut": {"usb": {"connection": "agent-direct", "tty": "/dev/direct"}}}
        assert route(entry, "usb") == {"via": "pod-host"}

    def test_declared_route_keeps_its_fields(self):
        entry = dict(POD_ENTRY, uart={"via": "tty", "tty": "/dev/x", "baud": 9600})
        assert route(entry, "uart") == {"via": "tty", "tty": "/dev/x", "baud": 9600}

    @pytest.mark.parametrize("bad", [{"via": "carrier-pigeon"}, {"tty": "/dev/x"}, "tty"])
    def test_malformed_route_is_rejected(self, bad):
        with pytest.raises(RouteError):
            route({"uart": bad}, "uart")

    def test_instruments_pod_resolution(self):
        assert instruments_pod(POD_ENTRY, "a") == "a"
        assert instruments_pod(dict(POD_ENTRY, instruments={"via": "none"}), "a") is None
        assert instruments_pod({"instruments": {"via": "pod", "pod": "b"}}, "a") == "b"
        assert instruments_pod({}, "a") is None


class TestBackendSelection:
    def test_pod_route_builds_the_pod_backend(self):
        assert isinstance(debug_backend(POD_ENTRY), Pod)

    def test_pyocd_route_builds_pyocd_with_declared_geometry(self):
        entry = local.bench_entry("UID1", "STM32H563ZITx", flash_base=0x08000000)
        backend = debug_backend(entry)
        assert isinstance(backend, PyocdBackend)
        assert (backend.uid, backend.target_family, backend.flash_base) == (
            "UID1", "STM32H563ZITx", 0x08000000)

    def test_pyocd_route_needs_a_uid(self):
        with pytest.raises(Exception, match="uid"):
            PyocdBackend.from_entry({"debug": {"via": "pyocd"}})

    def test_pod_operation_on_a_bench_without_a_pod_is_refused(self):
        bench = local.bench_entry("UID1", "STM32H563ZITx")
        assert not has_pod_handles(bench)
        with pytest.raises(LocalBenchError):
            Pod.from_entry(bench)


class TestPyocdResetHold:
    @pytest.mark.parametrize("mode, hold_ms", [
        ("sysreset", 100), ("halt", 100), ("nrst", 0), ("nrst", 5001)])
    def test_a_hold_that_cannot_take_effect_is_refused_before_the_probe(
            self, monkeypatch, mode, hold_ms):
        backend = PyocdBackend("UID1", "STM32H563ZITx")
        monkeypatch.setattr(
            backend, "_session",
            lambda *a, **k: pytest.fail("opened a probe session"))
        with pytest.raises(ValueError, match="hold_ms"):
            backend.reset_dut(mode, hold_ms=hold_ms)


def _overlapping_elf(path, address, second):
    ident = b"\x7fELF\x01\x01\x01" + b"\0" * 9
    header = struct.pack("<16sHHIIIIIHHHHHH", ident, 2, 40, 1, 0,
                         52, 0, 0, 52, 32, 2, 0, 0, 0)
    ph1 = struct.pack("<IIIIIIII", 1, 116, address, address, 4, 4, 1, 1)
    ph2 = struct.pack("<IIIIIIII", 1, 120, address + 2, address + 2,
                      4, 4, 1, 1)
    path.write_bytes(header + ph1 + ph2 + b"abcd" + second)


class TestPyocdElfValidation:
    @pytest.mark.parametrize("address", [0x08000000, 0x20000000])
    @pytest.mark.parametrize("mass_erase", [False, True])
    def test_conflicts_are_rejected_before_device_access(
            self, tmp_path, monkeypatch, address, mass_erase):
        image = tmp_path / "image.elf"
        _overlapping_elf(image, address, b"WXYZ")
        backend = PyocdBackend("UID1", "original")

        def forbidden(*args, **kwargs):
            pytest.fail("device operation before ELF validation")

        monkeypatch.setattr(backend, "_check_algorithm", forbidden)
        monkeypatch.setattr(backend, "_session", forbidden)
        with pytest.raises(ValueError, match="conflict"):
            backend.flash_dut(str(image), target="other", mass_erase=mass_erase)
        assert backend.target_family == "original"

    @pytest.mark.parametrize("mass_erase", [False, True])
    def test_identical_overlaps_are_programmed(self, tmp_path, monkeypatch, mass_erase):
        image = tmp_path / "image.elf"
        _overlapping_elf(image, 0x08000000, b"cdXY")
        backend = PyocdBackend("UID1")
        events = []

        @contextmanager
        def session(*args, **kwargs):
            events.append("session")
            yield SimpleNamespace(session=object(),
                                  target=SimpleNamespace(reset=lambda: events.append("reset")))

        class FileProgrammer:
            def __init__(self, session, **kwargs):
                events.append(("programmer", kwargs["chip_erase"]))

            def program(self, path, **kwargs):
                events.append(("program", path, kwargs))

        pyocd = ModuleType("pyocd")
        flash = ModuleType("pyocd.flash")
        programmer = ModuleType("pyocd.flash.file_programmer")
        programmer.FileProgrammer = FileProgrammer
        monkeypatch.setitem(sys.modules, "pyocd", pyocd)
        monkeypatch.setitem(sys.modules, "pyocd.flash", flash)
        monkeypatch.setitem(sys.modules, "pyocd.flash.file_programmer", programmer)
        monkeypatch.setattr(backend, "_session", session)
        result = backend.flash_dut(str(image), verify=False, mass_erase=mass_erase)
        assert result["ok"]
        assert events == [
            "session",
            ("programmer", "chip" if mass_erase else "sector"),
            ("program", str(image), {"file_format": "elf"}),
            "reset",
        ]


def _hex_record(address, kind, data=b""):
    record = bytes([len(data), address >> 8, address & 0xff, kind]) + data
    return ":" + (record + bytes([-sum(record) & 0xff])).hex().upper() + "\n"


class TestPyocdHex:
    @pytest.mark.parametrize("mass_erase", [False, True])
    @pytest.mark.parametrize("records", [
        ":0100000000FE\n:00000001FF\n",  # bad checksum
        ":not-a-record\n",
        _hex_record(0, 0, b"abc"),  # missing EOF
        _hex_record(0, 0, b"abc") + _hex_record(1, 0, b"X")
        + _hex_record(0, 1),
    ])
    def test_bad_images_fail_before_algorithm_or_session(
            self, tmp_path, monkeypatch, mass_erase, records):
        image = tmp_path / "image.hex"
        image.write_text(records)
        backend = PyocdBackend("UID1", "original")

        def forbidden(*args, **kwargs):
            pytest.fail("device operation before HEX validation")

        monkeypatch.setattr(backend, "_check_algorithm", forbidden)
        monkeypatch.setattr(backend, "_session", forbidden)
        with pytest.raises(ValueError):
            backend.flash_dut(str(image), target="other", mass_erase=mass_erase)
        assert backend.target_family == "original"

    @pytest.mark.parametrize("mass_erase", [False, True])
    def test_sparse_addressed_data_and_identical_overlap(
            self, tmp_path, monkeypatch, mass_erase):
        image = tmp_path / "image"
        image.write_text(
            _hex_record(0, 4, b"\x08\x00")
            + _hex_record(0x10, 0, b"abcd")
            + _hex_record(0x12, 0, b"cdXY")
            + _hex_record(0x20, 0, b"z")
            + _hex_record(0, 4, b"\x20\x00")
            + _hex_record(4, 0, b"RAM")
            + _hex_record(5, 0, b"AM")
            + _hex_record(0, 1))
        backend = PyocdBackend("UID1", "original")
        memory = {0x08000000 + n: 0x55 for n in range(0x30)}
        events = []

        class Target:
            memory_map = SimpleNamespace(get_region_for_address=lambda address:
                SimpleNamespace(is_flash=address < 0x20000000, is_writable=True,
                                end=0x0800002f if address < 0x20000000 else 0x200000ff))

            def read_memory_block8(self, address, length):
                return [memory[address + n] for n in range(length)]

            def reset_and_halt(self):
                for address in list(memory):
                    if address >= 0x20000000:
                        del memory[address]
                events.append("reset_and_halt")

            def write_memory_block8(self, address, data):
                events.append(("ram", address, bytes(data)))
                memory.update((address + n, value) for n, value in enumerate(data))

            def resume(self):
                events.append("resume")

            def reset(self):
                raise AssertionError("reset after loading RAM")

        @contextmanager
        def session(*args, **kwargs):
            events.append(("session", backend.target_family))
            yield SimpleNamespace(session=object(), target=Target())

        class FlashLoader:
            def __init__(self, session, **kwargs):
                events.append(("loader", kwargs["chip_erase"], kwargs["keep_unwritten"]))
                self.writes = {}

            def add_data(self, address, data):
                for offset, byte in enumerate(data):
                    assert address + offset not in self.writes
                    self.writes[address + offset] = byte

            def commit(self):
                memory.update(self.writes)
                events.append("commit")

        pyocd = ModuleType("pyocd")
        flash = ModuleType("pyocd.flash")
        loader = ModuleType("pyocd.flash.loader")
        loader.FlashLoader = FlashLoader
        monkeypatch.setitem(sys.modules, "pyocd", pyocd)
        monkeypatch.setitem(sys.modules, "pyocd.flash", flash)
        monkeypatch.setitem(sys.modules, "pyocd.flash.loader", loader)
        monkeypatch.setattr(backend, "_check_algorithm", lambda: None)
        monkeypatch.setattr(backend, "_session", session)
        result = backend.flash_dut(str(image), target="selected", mass_erase=mass_erase)
        assert result["ok"] and "addr" not in result
        assert bytes(memory[0x08000010 + n] for n in range(6)) == b"abcdXY"
        assert memory[0x08000016] == 0x55
        assert memory[0x08000020] == ord("z")
        assert bytes(memory[0x20000004 + n] for n in range(3)) == b"RAM"
        assert events == [
            ("session", "selected"),
            ("loader", "chip" if mass_erase else "sector", True),
            "commit", "reset_and_halt", ("ram", 0x20000004, b"RAM"), "resume",
        ]

    @pytest.mark.parametrize("flash", [False, True])
    def test_verify_mismatch_halts_and_retains_session(self, tmp_path, monkeypatch, flash):
        image = tmp_path / "image.hex"
        upper = b"\x08\x00" if flash else b"\x20\x00"
        image.write_text(_hex_record(0, 4, upper)
                         + _hex_record(4, 0, b"x") + _hex_record(0, 1))
        backend = PyocdBackend("UID1")
        events = []

        @contextmanager
        def session(*args, **kwargs):
            region = SimpleNamespace(is_flash=flash, is_writable=True,
                                     end=0x080000ff if flash else 0x200000ff)
            target = SimpleNamespace(
                memory_map=SimpleNamespace(get_region_for_address=lambda a: region),
                read_memory_block8=lambda a, n: [0] * n,
                write_memory_block8=lambda a, data: events.append("write_ram"),
                reset_and_halt=lambda: events.append("reset_and_halt"),
                halt=lambda: events.append("halt"),
                resume=lambda: events.append("resume"),
                reset=lambda: events.append("reset"))
            state = SimpleNamespace(session=object(), target=target, _keep="release")
            yield state
            events.append(("cleanup", state._keep))

        class FlashLoader:
            def __init__(self, *args, **kwargs):
                pass

            def add_data(self, address, data):
                pass

            def commit(self):
                events.append("commit")

        loader = ModuleType("pyocd.flash.loader")
        loader.FlashLoader = FlashLoader
        monkeypatch.setitem(sys.modules, "pyocd", ModuleType("pyocd"))
        monkeypatch.setitem(sys.modules, "pyocd.flash", ModuleType("pyocd.flash"))
        monkeypatch.setitem(sys.modules, "pyocd.flash.loader", loader)
        monkeypatch.setattr(backend, "_session", session)
        result = backend.flash_dut(str(image))
        assert not result["ok"]
        assert ("0x08000004" if flash else "0x20000004") in result["err"]
        assert events == (["commit"] if flash else ["reset_and_halt", "write_ram"]) + [
            "halt", ("cleanup", "hold")]

    @pytest.mark.parametrize("mass_erase", [False, True])
    def test_ram_only_mass_erase_erases_before_reset_and_write(
            self, tmp_path, monkeypatch, mass_erase):
        image = tmp_path / "ram.hex"
        image.write_text(_hex_record(0, 4, b"\x20\x00")
                         + _hex_record(4, 0, b"x") + _hex_record(0, 1))
        backend = PyocdBackend("UID1")
        flash = bytearray(b"\x00" * 8)
        ram = {}
        events = []

        @contextmanager
        def session(*args, **kwargs):
            region = SimpleNamespace(is_flash=False, is_writable=True, end=0x200000ff)
            def write_ram(address, data):
                events.append("write_ram")
                ram.update((address + n, byte) for n, byte in enumerate(data))
            target = SimpleNamespace(
                memory_map=SimpleNamespace(get_region_for_address=lambda a: region),
                read_memory_block8=lambda a, n: [ram[a + i] for i in range(n)],
                write_memory_block8=write_ram,
                reset_and_halt=lambda: events.append("reset_and_halt"),
                resume=lambda: events.append("resume"))
            yield SimpleNamespace(session=object(), target=target)

        class FlashEraser:
            Mode = SimpleNamespace(CHIP="chip")

            def __init__(self, session, mode):
                assert mode == "chip"

            def erase(self):
                flash[:] = b"\xff" * len(flash)
                events.append("erase")

        eraser = ModuleType("pyocd.flash.eraser")
        eraser.FlashEraser = FlashEraser
        monkeypatch.setitem(sys.modules, "pyocd", ModuleType("pyocd"))
        monkeypatch.setitem(sys.modules, "pyocd.flash", ModuleType("pyocd.flash"))
        monkeypatch.setitem(sys.modules, "pyocd.flash.eraser", eraser)
        monkeypatch.setattr(backend, "_session", session)
        result = backend.flash_dut(str(image), mass_erase=mass_erase)
        assert result["ok"]
        assert flash == bytes([0xff if mass_erase else 0]) * 8
        assert events == (["erase"] if mass_erase else []) + [
            "reset_and_halt", "write_ram", "resume"]

    @pytest.mark.parametrize("outcome", ["success", "flash_error", "ram_error",
                                         "verify_error", "halt_error"])
    def test_real_session_retains_probe_after_ram_or_failure(
            self, tmp_path, monkeypatch, outcome):
        from pod.pyocd_backend import _HELD

        image = tmp_path / "mixed.hex"
        image.write_text(
            _hex_record(0, 4, b"\x08\x00") + _hex_record(0, 0, b"F")
            + _hex_record(0, 4, b"\x20\x00") + _hex_record(0, 0, b"R")
            + _hex_record(0, 1))
        backend = PyocdBackend("hex-session-test", caller="test")
        memory = {}
        events = []

        class Target:
            memory_map = SimpleNamespace(get_region_for_address=lambda address:
                SimpleNamespace(is_flash=address < 0x20000000, is_writable=True,
                                end=0x080000ff if address < 0x20000000 else 0x200000ff))

            def reset_and_halt(self):
                events.append("reset_and_halt")
                memory.pop(0x20000000, None)

            def write_memory_block8(self, address, data):
                memory.update((address + i, value) for i, value in enumerate(data))
                if outcome in ("ram_error", "halt_error"):
                    raise RuntimeError("RAM write failed")

            def read_memory_block8(self, address, length):
                if outcome == "verify_error":
                    return [0] * length
                return [memory[address + i] for i in range(length)]

            def halt(self):
                events.append("halt")
                if outcome == "halt_error":
                    raise RuntimeError("halt failed")

            def resume(self):
                events.append("resume")

            def reset(self):
                events.append("reset")

        class ProbeSession:
            target = Target()

            def close(self):
                events.append("close-reset-and-run")
                memory.pop(0x20000000, None)

        class FlashLoader:
            def __init__(self, session, **kwargs):
                self.writes = []

            def add_data(self, address, data):
                self.writes.append((address, data))

            def commit(self):
                for address, data in self.writes:
                    memory.update((address + i, value) for i, value in enumerate(data))
                if outcome == "flash_error":
                    raise RuntimeError("flash failed")

        loader = ModuleType("pyocd.flash.loader")
        loader.FlashLoader = FlashLoader
        monkeypatch.setitem(sys.modules, "pyocd", ModuleType("pyocd"))
        monkeypatch.setitem(sys.modules, "pyocd.flash", ModuleType("pyocd.flash"))
        monkeypatch.setitem(sys.modules, "pyocd.flash.loader", loader)
        monkeypatch.setattr(backend, "_open", lambda *a, **k: ProbeSession())

        @contextmanager
        def lock(*args, **kwargs):
            yield

        monkeypatch.setattr(locks, "hold", lock)
        try:
            result = backend.flash_dut(str(image))
            assert backend.uid in _HELD
            assert "close-reset-and-run" not in events
            if outcome == "success":
                assert result["ok"]
                assert memory[0x20000000] == ord("R")
                assert events == ["reset_and_halt", "resume"]
            else:
                assert not result["ok"]
                assert events[-1] == "halt"
                assert "resume" not in events and "reset" not in events
                if outcome == "halt_error":
                    assert "RAM write failed" in result["err"]
                    assert "halt failed" in result["err"]
        finally:
            held = _HELD.pop(backend.uid, None)
            if held:
                held[0].__exit__(None, None, None)

    @pytest.mark.parametrize("previously_held", [False, True])
    def test_pre_mutation_error_preserves_only_reused_session(
            self, tmp_path, monkeypatch, previously_held):
        from pod.pyocd_backend import _HELD

        image = tmp_path / "ram.hex"
        image.write_text(_hex_record(0, 4, b"\x20\x00")
                         + _hex_record(0, 0, b"R") + _hex_record(0, 1))
        backend = PyocdBackend("hex-reuse-test", caller="test")
        memory = {}
        events = []

        class Target:
            valid = True

            def get_region(self, address):
                return (SimpleNamespace(is_flash=False, is_writable=True,
                                        end=0x200000ff) if self.valid else None)

            def reset_and_halt(self):
                memory.clear()

            def write_memory_block8(self, address, data):
                memory.update((address + i, byte) for i, byte in enumerate(data))

            def read_memory_block8(self, address, length):
                return [memory[address + i] for i in range(length)]

            def resume(self):
                pass

        target = Target()
        target.memory_map = SimpleNamespace(get_region_for_address=target.get_region)

        class ProbeSession:
            def __init__(self):
                self.target = target

            def close(self):
                events.append("close-reset-and-run")
                memory.clear()

        @contextmanager
        def lock(*args, **kwargs):
            yield

        monkeypatch.setattr(backend, "_open", lambda *a, **k: ProbeSession())
        monkeypatch.setattr(locks, "hold", lock)
        try:
            if previously_held:
                assert backend.flash_dut(str(image))["ok"]
                assert memory[0x20000000] == ord("R")
            target.valid = False
            result = backend.flash_dut(str(image))
            assert not result["ok"]
            assert "no writable memory region" in result["err"]
            if previously_held:
                assert backend.uid in _HELD
                assert memory[0x20000000] == ord("R")
                assert not events
            else:
                assert backend.uid not in _HELD
                assert events == ["close-reset-and-run"]
        finally:
            held = _HELD.pop(backend.uid, None)
            if held:
                held[0].__exit__(None, None, None)


class TestRegisterNames:
    def test_register_names_and_numbers_agree(self):
        assert _regname("PC") == "pc"
        assert _regname("15") == "pc"
        assert _regname(0) == "r0"

    @pytest.mark.parametrize("bad", ["r99", 19, "-1"])
    def test_unknown_register_is_refused(self, bad):
        with pytest.raises(ValueError):
            _regname(bad)


class TestHostLock:
    def test_second_holder_is_refused_naming_the_first(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ANNEALAGE_POD_LOCK_DIR", str(tmp_path))
        with locks.hold("probe-1", "agent-a"):
            with pytest.raises(PodConflictError) as exc:
                with locks.hold("probe-1", "agent-b"):
                    pass
            assert exc.value.holder["caller"] == "agent-a"

    def test_force_proceeds_without_the_lock(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ANNEALAGE_POD_LOCK_DIR", str(tmp_path))
        with locks.hold("probe-1", "agent-a"):
            with locks.hold("probe-1", "agent-b", force=True):
                pass

    def test_lock_is_free_after_release(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ANNEALAGE_POD_LOCK_DIR", str(tmp_path))
        with locks.hold("probe-1", "agent-a"):
            pass
        with locks.hold("probe-1", "agent-b"):
            pass
        assert locks.read_holder("probe-1") == {}


class TestMpyDevSeeding:
    def _registry(self, tmp_path, monkeypatch):
        f = tmp_path / "devices.json"
        f.write_text(json.dumps({
            "devices": {
                "board": {"vid": "f055", "serial_number": "B1",
                          "by_id_path": "/dev/serial/by-id/board"},
                "board-link": {"vid": "0483", "serial_number": "STL1",
                               "by_id_path": "/dev/serial/by-id/link-if02"},
            },
            "links": [{"devices": ["board", "board-link"], "rel": "stlink"}]}))
        monkeypatch.setenv("MPY_DEV_CONFIG", str(f))

    @pytest.mark.parametrize("name", ["board", "board-link"])
    def test_either_linked_label_yields_the_same_bench(self, tmp_path, monkeypatch, name):
        self._registry(tmp_path, monkeypatch)
        assert local.from_mpy_dev(name) == {
            "uid": "STL1", "uart_tty": "/dev/serial/by-id/link-if02",
            "usb_tty": "/dev/serial/by-id/board"}

    def test_device_without_a_linked_probe_is_refused(self, tmp_path, monkeypatch):
        self._registry(tmp_path, monkeypatch)
        (tmp_path / "devices.json").write_text(json.dumps(
            {"devices": {"lone": {"vid": "f055", "serial_number": "L"}}, "links": []}))
        with pytest.raises(RouteError):
            local.from_mpy_dev("lone")


class TestUartPump:
    def test_socket_stream_ends_when_the_peer_closes(self):
        import socket
        from pod import uart
        a, b = socket.socketpair()
        a.sendall(b"hello")
        a.close()
        b.settimeout(0.1)
        chunks = []
        result = uart.pump(b, on_output=chunks.append)
        assert b"".join(chunks) == b"hello"
        assert result == {"ok": True, "bytes_received": 5}

    def test_idle_serial_read_is_not_end_of_stream(self):
        from pod import uart

        class Port:
            def __init__(self):
                self.reads = [b"a", b"", b"b"]

            def read(self, n):
                return self.reads.pop(0) if self.reads else b""

            def close(self):
                pass

        chunks = []
        ticks = iter(range(100))
        import time
        real = time.monotonic
        time.monotonic = lambda: next(ticks) * 0.1
        try:
            result = uart.pump(uart._SerialConn(Port()), duration=1.0,
                               on_output=chunks.append, eof_on_empty=False)
        finally:
            time.monotonic = real
        assert b"".join(chunks) == b"ab"
        assert result["bytes_received"] == 2


class TestDirectUsb:
    def test_direct_tty_only_for_agent_direct_usb(self):
        from pod.routes import dut_direct_tty
        direct = {"dut": {"usb": {"conn": "agent-direct", "tty": "/dev/x"}}}
        forwarded = {"dut": {"usb": {"conn": "pod-host", "tty": "/dev/x"}}}
        assert dut_direct_tty(direct) == "/dev/x"
        assert dut_direct_tty(forwarded) is None
        assert dut_direct_tty({}) is None

    @pytest.mark.parametrize("field", ["conn", "connection"])
    def test_nested_direct_tty(self, field):
        from pod.routes import dut_direct_tty
        assert dut_direct_tty({"dut": {"usb": {
            field: "agent-direct", "tty": "/dev/serial/by-id/direct",
        }}}) == "/dev/serial/by-id/direct"

    def test_top_level_direct_tty_overrides_nested_tty(self):
        from pod.routes import dut_direct_tty
        entry = {"usb": {"via": "agent-direct", "tty": "/dev/top"},
                 "dut": {"usb": {"conn": "agent-direct", "tty": "/dev/nested"}}}
        assert dut_direct_tty(entry) == "/dev/top"

    def test_top_level_direct_uses_nested_direct_tty(self):
        from pod.routes import dut_direct_tty
        entry = {"usb": {"via": "agent-direct"},
                 "dut": {"usb": {"connection": "agent-direct", "tty": "/dev/nested"}}}
        assert dut_direct_tty(entry) == "/dev/nested"

    @pytest.mark.parametrize("entry", [
        {"dut": {"usb": {"conn": "agent-direct"}}},
        {"dut": {"usb": {"connection": "agent-direct"}}},
        {"usb": {"via": "agent-direct"}},
        {"usb": {"via": "agent-direct"},
         "dut": {"usb": {"conn": "pod-host", "tty": "/dev/forwarded"}}},
        {"usb": {"via": "agent-direct"},
         "dut": {"usb": {"tty": "/dev/unknown"}}},
    ])
    def test_missing_direct_tty_is_actionable(self, entry):
        from pod.routes import dut_direct_tty
        with pytest.raises(RouteError, match=r"pod route <label> usb agent-direct --tty /dev/serial/by-id/.*dut_open"):
            dut_direct_tty(entry)

    def test_top_level_forwarded_route_does_not_use_nested_direct_tty(self):
        from pod.routes import dut_direct_tty
        entry = {"usb": {"via": "pod-host"},
                 "dut": {"usb": {"conn": "agent-direct", "tty": "/dev/direct"}}}
        assert dut_direct_tty(entry) is None
