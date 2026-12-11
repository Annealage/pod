"""Host-side unit tests for the on-pod generic CMSIS FLM runner
(annealage_pod.debug.flm).

flm imports swd_dap for the DHCSR bit constants, and swd_dap pulls in
machine/rp2, so it is stubbed in sys.modules (see _pod_stubs). The tests cover
logic that was otherwise only reachable on hardware: the blob-word conversion,
the CMSIS erase-sector map, load() idempotency, per-call timeouts, target-reset
and timeout handling in _call, and the relink and verify recovery. `_call` runs
against a scripted core with an injected clock.
"""

import types

import pytest

from ._pod_stubs import install

_swd_dap = install()

import annealage_pod.debug.flm as flm          # noqa: E402


class _FakeAP:
    def __init__(self):
        self.blocks = []

    def write_block32(self, addr, words):
        self.blocks.append((addr, list(words)))

    def write32(self, addr, value):
        pass


class _FakeCM:
    def __init__(self, halted=True):
        self._halted = halted
        self.halts = 0

    def is_halted(self):
        return self._halted

    def read_dhcsr(self):
        return 0

    def halt(self):
        self.halts += 1
        self._halted = True


# nRF52840-shaped: uniform 4 KB sectors over 1 MB at 0.
_UNIFORM = {
    "instructions": b"\x00\xbe\x00\xbe",
    "load_address": 0x20000000,
    "static_base": 0x20000400,
    "begin_stack": 0x20001000,
    "begin_data": 0x20002000,
    "pc_init": 0x20000021,
    "pc_unInit": 0x20000041,
    "pc_erase_sector": 0x20000061,
    "pc_program_page": 0x20000081,
    "flash_base": 0x00000000,
    "flash_size": 0x00100000,
    "page_size": 0x1000,
}

# STM32F4-shaped: 4x16K, 1x64K, then 128K sectors - the case a uniform
# page_size sweep gets wrong.
_NON_UNIFORM = dict(
    _UNIFORM,
    flash_base=0x08000000,
    flash_size=0x00100000,
    page_size=0x4000,
    sectors=[(0x00000, 0x4000), (0x10000, 0x10000), (0x20000, 0x20000)],
)


def _flasher(algo):
    return flm.FLMFlasher(_FakeAP(), _FakeCM(), algo)


# ── blob conversion ──────────────────────────────────────────────────────

def test_to_words_from_bytes_little_endian():
    assert flm._to_words(b"\x01\x02\x03\x04\xff\x00\x00\x00") == [0x04030201, 0xff]


def test_to_words_pads_short_tail():
    # A blob whose length is not a multiple of 4 is zero-padded, not truncated.
    assert flm._to_words(b"\x01\x02\x03") == [0x00030201]


def test_to_words_passes_through_word_sequence():
    assert flm._to_words([1, 2, 3]) == [1, 2, 3]


# ── sector map ───────────────────────────────────────────────────────────

def test_uniform_sector_map_defaults_to_page_size():
    f = _flasher(_UNIFORM)
    assert f.sectors == [(0, 0x1000)]
    assert f.sector_size(0x0) == 0x1000
    assert f.sector_size(0xF8123) == 0x1000
    assert f.sector_base(0xF8123) == 0xF8000


@pytest.mark.parametrize("addr,size,base", [
    (0x08000000, 0x4000, 0x08000000),     # first 16K sector
    (0x08003FFF, 0x4000, 0x08000000),     # last byte of it
    (0x08004000, 0x4000, 0x08004000),     # second 16K sector
    (0x08010000, 0x10000, 0x08010000),    # the 64K sector
    (0x0801FFFF, 0x10000, 0x08010000),
    (0x08020000, 0x20000, 0x08020000),    # first 128K sector
    (0x08051234, 0x20000, 0x08040000),    # inside the second 128K sector
])
def test_non_uniform_sector_geometry(addr, size, base):
    f = _flasher(_NON_UNIFORM)
    assert f.sector_size(addr) == size
    assert f.sector_base(addr) == base


def test_sector_lookup_rejects_addr_below_flash_base():
    f = _flasher(_NON_UNIFORM)
    with pytest.raises(flm.FLMError):
        f.sector_size(0x07FFFFFF)


def test_erase_range_walks_non_uniform_sectors(monkeypatch):
    # A span crossing the 16K -> 64K -> 128K boundaries must step by each
    # region's own sector size; a page_size sweep would erase the same 64K and
    # 128K sectors repeatedly and stop short.
    f = _flasher(_NON_UNIFORM)
    erased = []
    monkeypatch.setattr(f, "erase_sector", erased.append)
    f.erase_range(0x0800C000, 0x4000 + 0x10000 + 0x20000)
    assert erased == [0x0800C000, 0x08010000, 0x08020000]


def test_erase_range_starts_at_containing_sector_base():
    # An unaligned start erases from the base of the sector that contains it.
    f = _flasher(_UNIFORM)
    erased = []
    f.erase_sector = erased.append
    f.erase_range(0x1234, 0x10)
    assert erased == [0x1000]


def test_erase_range_covers_final_partial_sector():
    f = _flasher(_UNIFORM)
    erased = []
    f.erase_sector = erased.append
    f.erase_range(0x0, 0x1001)
    assert erased == [0x0, 0x1000]


# ── load / reload ────────────────────────────────────────────────────────

def test_load_is_idempotent_within_an_operation():
    # A multi-page program must not re-upload the algorithm per page.
    f = _flasher(_UNIFORM)
    f.load()
    f.load()
    f.load()
    assert len(f.ap.blocks) == 1
    assert f.ap.blocks[0][0] == 0x20000000


def test_reload_forces_a_fresh_copy():
    # Each operation ends by resuming the DUT, which runs over the load region,
    # so the next operation must re-upload rather than trust the stale copy.
    f = _flasher(_UNIFORM)
    f.load()
    f.reload()
    assert len(f.ap.blocks) == 2


def test_load_halts_a_running_core():
    f = flm.FLMFlasher(_FakeAP(), _FakeCM(halted=False), _UNIFORM)
    f.load()
    assert f.cm.halts == 1


# ── per-operation timeouts (gap 3) ───────────────────────────────────────
# _call itself needs MicroPython's time.ticks_ms (see module docstring), so
# these stand in for it to check what timeout_ms each caller passes.

class _RecordingCall:
    def __init__(self):
        self.calls = []          # [(pc, timeout_ms), ...]

    def __call__(self, pc, r0=0, r1=0, r2=0, r3=0, timeout_ms=8000):
        self.calls.append((pc, timeout_ms))
        return 0


def test_erase_sector_uses_the_algorithms_erase_timeout():
    f = _flasher(dict(_UNIFORM, timeout_erase_ms=5000))
    f._call = _RecordingCall()
    f.erase_sector(0x1000)
    assert f._call.calls == [(_UNIFORM["pc_erase_sector"], 5000)]


def test_erase_sector_falls_back_to_8s_when_the_pack_declares_none():
    f = _flasher(_UNIFORM)
    f._call = _RecordingCall()
    f.erase_sector(0x1000)
    assert f._call.calls == [(_UNIFORM["pc_erase_sector"], 8000)]


def test_program_page_uses_the_algorithms_program_timeout_above_the_floor():
    f = _flasher(dict(_UNIFORM, timeout_prog_ms=5000))
    f._call = _RecordingCall()
    f.program_page(0x1000, b"\x00" * 16)
    assert f._call.calls == [(_UNIFORM["pc_program_page"], 5000)]


def test_program_page_raises_a_short_pack_timeout_to_the_floor():
    f = _flasher(dict(_UNIFORM, timeout_prog_ms=100))
    f._call = _RecordingCall()
    f.program_page(0x1000, b"\x00" * 16)
    assert f._call.calls == [(_UNIFORM["pc_program_page"], flm._MIN_CALL_MS)]


@pytest.mark.parametrize("algo", [_UNIFORM,
                                  dict(_UNIFORM, timeout_prog_ms=None),
                                  dict(_UNIFORM, timeout_prog_ms=0)])
def test_program_page_without_a_declared_timeout_gets_8s(algo):
    f = _flasher(algo)
    f._call = _RecordingCall()
    f.program_page(0x1000, b"\x00" * 16)
    assert f._call.calls == [(_UNIFORM["pc_program_page"], 8000)]


def test_erase_all_scales_the_sector_timeout_by_sector_count_for_erasechip():
    # timeout_erase_ms (CMSIS FlashDevice's toErase) is documented as a single
    # sector's erase timeout; EraseChip erases every sector in one algorithm
    # call, so the timeout passed to it must scale by sector count rather than
    # reusing the per-sector value verbatim - found hardware-validating this
    # against the real nRF52840 (2026-09-03): the pack declares 3000ms, easily
    # covering one sector, nowhere near enough for all 256 sequentially.
    algo = dict(_UNIFORM, pc_eraseAll=0x200000A1, timeout_erase_ms=9000)
    f = _flasher(algo)
    f._call = _RecordingCall()
    f.erase_all()
    n_sectors = _UNIFORM["flash_size"] // _UNIFORM["page_size"]
    assert (algo["pc_eraseAll"], 9000 * n_sectors) in f._call.calls


def test_erase_all_erasechip_timeout_scales_by_the_non_uniform_sector_count():
    algo = dict(_NON_UNIFORM, pc_eraseAll=0x200000A1, timeout_erase_ms=100)
    f = _flasher(algo)
    f._call = _RecordingCall()
    f.erase_all()
    # 4x16K + 1x64K + the rest in 128K sectors, per _NON_UNIFORM's map, over
    # its 1 MB flash_size: 4 + 1 + ((0x100000 - 0x30000) // 0x20000) = 4+1+13.
    n_sectors = f._sector_count(algo["flash_base"], algo["flash_size"])
    assert (algo["pc_eraseAll"], 100 * n_sectors) in f._call.calls
    assert n_sectors > 1        # exercises the non-uniform stepping, not a fluke


# ── algorithm call: target reset detection ───────────────────────────────

class _CallCM:
    """Core stand-in whose DHCSR reads follow a script (S_RESET_ST = 1 << 25,
    S_HALT = 1 << 17); the last value repeats."""

    def __init__(self, dhcsr_script):
        self.script = list(dhcsr_script)

    def write_core_reg(self, regsel, value):
        pass

    def read_dhcsr(self):
        return self.script.pop(0) if len(self.script) > 1 else self.script[0]

    def read_core_reg(self, regsel):
        return 0

    def halt(self):
        pass


def _call_flasher(script, monkeypatch):
    monkeypatch.setattr(flm, "time", types.SimpleNamespace(
        ticks_ms=lambda: 0, ticks_diff=lambda a, b: 0, sleep_ms=lambda ms: None))
    return flm.FLMFlasher(_FakeAP(), _CallCM(script), _UNIFORM)


def test_call_raises_when_target_resets_during_algorithm(monkeypatch):
    # First read clears the pre-call sticky bit; the next shows a new reset.
    f = _call_flasher([0, 1 << 25], monkeypatch)
    with pytest.raises(flm.FLMError, match="target reset during algo call"):
        f._call(0x20000061, 0x1000)


def test_call_ignores_reset_bit_left_before_the_call(monkeypatch):
    # Set before resume (read clears it), then the algorithm halts normally.
    f = _call_flasher([1 << 25, 0, 1 << 17], monkeypatch)
    assert f._call(0x20000061, 0x1000) == 0


def test_call_yields_only_while_algorithm_is_running(monkeypatch):
    f = _call_flasher([0, 0, 0, 1 << 17], monkeypatch)
    events = []
    read_dhcsr = f.cm.read_dhcsr

    def read():
        value = read_dhcsr()
        events.append(("read", value))
        return value

    f.cm.read_dhcsr = read
    monkeypatch.setattr(flm.time, "sleep_ms", lambda ms: events.append(("sleep", ms)))
    assert f._call(0x20000061) == 0
    assert events == [("read", 0), ("read", 0), ("sleep", 1),
                      ("read", 0), ("sleep", 1), ("read", 1 << 17)]


def test_uninit_after_reset_is_skipped_and_the_reset_error_survives(monkeypatch):
    # erase_range's finally calls uninit; it must not replace the reset error.
    f = _call_flasher([0, 1 << 25], monkeypatch)
    with pytest.raises(flm.FLMError, match="target reset during algo call"):
        try:
            f._call(0x20000061, 0x1000)
        finally:
            f.uninit(1)
    with pytest.raises(flm.FLMError, match="state lost"):
        f._call(0x20000061)           # no further calls until reload()


class _StuckCM(_CallCM):
    """Algorithm never halts; the halt request itself fails on a dead port."""

    def halt(self):
        raise _swd_dap.TransferError("write_ap 0x4: ack=7")


def test_a_timed_out_call_marks_the_algorithm_lost_even_if_the_halt_fails(monkeypatch):
    monkeypatch.setattr(flm, "time", types.SimpleNamespace(
        ticks_ms=lambda: 0, ticks_diff=lambda a, b: 10 ** 6))
    f = flm.FLMFlasher(_FakeAP(), _StuckCM([0]), _UNIFORM)
    with pytest.raises(_swd_dap.TransferError):
        f._call(0x20000061, 0x1000, timeout_ms=10)
    with pytest.raises(flm.FLMError, match="state lost"):
        f._call(0x20000061)


class _DropCM(_CallCM):
    def __init__(self):
        super().__init__([0])
        self.reset_halted = 0

    def reset_and_halt(self):
        self.reset_halted += 1


class _DropAP(_FakeAP):
    def __init__(self):
        super().__init__()
        self.timeout = None

    def reconnect(self, timeout_ms=500):
        self.timeout = timeout_ms


def _dropping(exc_cls=None):
    """fn that raises ack=7 until reconnect() was called."""
    exc_cls = exc_cls or _swd_dap.TransferError
    cm = _DropCM()
    ap = _DropAP()
    f = flm.FLMFlasher(ap, cm, _UNIFORM)
    f._loaded = True
    calls = []

    def fn():
        calls.append(1)
        if ap.timeout is None:
            raise exc_cls("write_ap 0x0: ack=7")
        return "done"
    return f, ap, cm, fn, calls


def test_resilient_resyncs_a_port_that_died_after_uninit():
    # RT1052: SWD answers ack=7 after UnInit(program). The access that follows
    # must re-sync, reset-halt, mark the blob for re-upload and run again.
    f, ap, cm, fn, calls = _dropping(None)
    assert f._resilient(fn) == "done"
    assert ap.timeout == flm._RELINK_MS
    assert cm.reset_halted == 1
    assert f._loaded is False
    assert len(calls) == 2


def test_resilient_does_not_touch_a_healthy_port():
    f, ap, cm, fn, calls = _dropping(None)
    ap.timeout = 0                      # already "up"
    assert f._resilient(fn) == "done"
    assert cm.reset_halted == 0 and f._loaded is True and len(calls) == 1


def test_resilient_also_recovers_from_a_pio_block_transfer_error():
    # read_block32 raises SWDError (RDBUFF ack=2), not TransferError.
    f, ap, cm, fn, calls = _dropping(_swd_dap.SWDError)
    assert f._resilient(fn) == "done"
    assert cm.reset_halted == 1


def test_init_without_recovery_propagates_link_failure():
    f, ap, cm, fn, calls = _dropping()
    error = _swd_dap.TransferError("init link lost")

    def call(*args):
        calls.append(args)
        raise error

    f._call = call
    with pytest.raises(_swd_dap.TransferError) as exc:
        f.init(3, recover=False)
    assert exc.value is error
    assert len(calls) == 1
    assert ap.timeout is None and cm.reset_halted == 0


@pytest.mark.parametrize("failure_stage", ["init", "read", "uninit"])
def test_crc_without_recovery_propagates_link_failure(failure_stage):
    f, ap, cm, _, _ = _dropping()
    events = []
    error = _swd_dap.TransferError("link lost")

    def call(pc, *args):
        stage = "init" if pc == _UNIFORM["pc_init"] else "uninit"
        events.append(stage)
        if stage == failure_stage:
            raise error
        return 0

    def read(addr, count):
        events.append("read")
        if failure_stage == "read":
            raise error
        return [0] * count

    f._call = call
    ap.read_block32 = read
    with pytest.raises(_swd_dap.TransferError) as exc:
        f.verify_crc(0x1000, 4, 0, recover=False, attempts=1)
    assert exc.value is error
    assert events == (["init"] if failure_stage == "init"
                      else ["init", "read", "uninit"])
    assert ap.timeout is None and cm.reset_halted == 0


def test_verify_crc_one_attempt_does_not_retry_mismatch():
    f = _flasher(_UNIFORM)
    events = []
    f.init = lambda fnc, **kw: events.append("init")
    f.uninit = lambda fnc: events.append("uninit")
    f.ap.read_block32 = lambda addr, count: [0] * count
    with pytest.raises(flm.FLMError, match="CRC mismatch"):
        f.verify_crc(0x1000, 4, 123, recover=False, attempts=1)
    assert events == ["init", "uninit"]


def test_verify_reinitialises_after_link_failure():
    f = flm.FLMFlasher(_DropAP(), _DropCM(), _UNIFORM)
    events = []
    f.init = lambda fnc: events.append("init")
    f.uninit = lambda fnc: events.append("uninit")

    def verify(addr, data):
        events.append("read")
        if events.count("read") == 1:
            raise _swd_dap.SWDError("link lost")
    f.verify = verify
    f._verify(0x1000, b"abc")
    assert events == ["init", "read", "uninit", "init", "read", "uninit"]
    assert f.cm.reset_halted == 1


def test_verify_preserves_mismatch_when_cleanup_fails():
    f = _flasher(_UNIFORM)
    f.init = lambda fnc: None
    def mismatch(addr, data):
        raise flm.FLMError("verify mismatch")
    def cleanup(fnc):
        raise RuntimeError("cleanup failed")
    f.verify, f.uninit = mismatch, cleanup
    with pytest.raises(flm.FLMError, match="verify mismatch"):
        f._verify(0x1000, b"abc")


def test_verify_surfaces_cleanup_failure_after_success():
    f = _flasher(_UNIFORM)
    f.init = lambda fnc: None
    f.verify = lambda addr, data: True
    def cleanup(fnc):
        raise flm.FLMError("uninit failed")
    f.uninit = cleanup
    with pytest.raises(flm.FLMError, match="uninit failed"):
        f._verify(0x1000, b"abc")


def test_verify_crc_reads_bounded_blocks_and_excludes_tail_padding():
    import zlib
    data = bytes(range(251)) * 9 + b"xyz"
    f = _flasher(_UNIFORM)
    events = []
    f.init = lambda fnc: events.append(("init", fnc))
    f.uninit = lambda fnc: events.append(("uninit", fnc))
    def read(addr, count):
        events.append(("read", count))
        part = data[addr - 0x1000:addr - 0x1000 + count * 4]
        part += b"\xff" * (-len(part) % 4)
        return [int.from_bytes(part[i:i + 4], "little")
                for i in range(0, len(part), 4)]
    f.ap.read_block32 = read
    crc = zlib.crc32(data)
    assert f.verify_crc(0x1000, len(data), crc) == crc
    assert events[0] == ("init", 3) and events[-1] == ("uninit", 3)
    assert all(count <= 256 for op, count in events if op == "read")


def test_verify_crc_retries_mismatch_three_times():
    f = _flasher(_UNIFORM)
    events = []
    f.init = lambda fnc: events.append("init")
    f.uninit = lambda fnc: events.append("uninit")
    f.ap.read_block32 = lambda addr, count: [0] * count
    with pytest.raises(flm.FLMError, match="CRC mismatch"):
        f.verify_crc(0x1000, 4, 123)
    assert events == ["init", "uninit"] * 3


def test_verify_crc_empty_region():
    f = _flasher(_UNIFORM)
    events = []
    f.init = lambda fnc: events.append("init")
    f.uninit = lambda fnc: events.append("uninit")
    assert f.verify_crc(0x1000, 0, 0) == 0
    assert events == ["init", "uninit"]


def test_crc_reinitialises_after_read_link_failure():
    import zlib
    f = flm.FLMFlasher(_DropAP(), _DropCM(), _UNIFORM)
    events = []
    f.init = lambda fnc: events.append("init")
    f.uninit = lambda fnc: events.append("uninit")
    def read(addr, count):
        events.append("read")
        if events.count("read") == 1:
            raise _swd_dap.SWDError("link lost")
        return [0x64636261]
    f.ap.read_block32 = read
    assert f.verify_crc(0x1000, 4, zlib.crc32(b"abcd")) == zlib.crc32(b"abcd")
    assert events == ["init", "read", "uninit", "init", "read", "uninit"]
    assert f.cm.reset_halted == 1


def test_crc_read_failure_is_not_masked_by_uninit():
    f = _flasher(_UNIFORM)
    f.init = lambda fnc: None
    def read(addr, count):
        raise ValueError("read failed")
    def cleanup(fnc):
        raise RuntimeError("cleanup failed")
    f.ap.read_block32, f.uninit = read, cleanup
    with pytest.raises(flm.FLMError, match="read failed"):
        f.verify_crc(0x1000, 4, 0)


def test_crc_unaligned_start_and_tail_across_blocks():
    import zlib
    data = bytes(range(251)) * 9
    f = _flasher(_UNIFORM)
    f.init = lambda fnc: None
    f.uninit = lambda fnc: None
    reads = []
    def read(addr, count):
        assert addr % 4 == 0
        reads.append(count)
        part = data[addr - 0x1000:addr - 0x1000 + count * 4]
        part += b"\xff" * (-len(part) % 4)
        return [int.from_bytes(part[i:i + 4], "little")
                for i in range(0, len(part), 4)]
    f.ap.read_block32 = read
    source = data[1:2054]
    assert f.verify_crc(0x1001, len(source), zlib.crc32(source)) == zlib.crc32(source)
    assert len(reads) > 1 and max(reads) <= 256


@pytest.mark.parametrize("operation", ["program", "erase_all"])
@pytest.mark.parametrize("erase_fails", [False, True])
def test_erase_cleanup_preserves_primary_failure(operation, erase_fails):
    f = _flasher(_UNIFORM)
    f.init = lambda fnc: None
    def erase(addr, length):
        if erase_fails:
            raise ValueError("erase failed")
    def cleanup(fnc):
        raise RuntimeError("uninit failed")
    f.erase_range, f.uninit = erase, cleanup
    with pytest.raises(ValueError if erase_fails else RuntimeError,
                       match="erase failed" if erase_fails else "uninit failed"):
        if operation == "program":
            f.program(0x1000, b"abcd", verify=False)
        else:
            f.erase_all()


def test_relink_reload_clears_lost_algorithm_state():
    f, ap, cm, _, calls = _dropping()
    cm.is_halted = lambda: True
    def operation():
        calls.append(1)
        if len(calls) == 1:
            f._lost = True
            raise _swd_dap.TransferError("halt link failed")
        f.load()
        if f._lost:
            raise flm.FLMError("state lost")
        return "ok"
    assert f._resilient(operation) == "ok"
    assert cm.reset_halted == 1 and len(ap.blocks) == 1


@pytest.mark.parametrize("method", ["bytes", "crc"])
@pytest.mark.parametrize("failed_entry", ["pc_init", "pc_unInit"])
def test_verify_reports_real_init_or_uninit_failure(method, failed_entry):
    import zlib
    f = _flasher(_UNIFORM)
    calls = []
    def call(pc, r0=0, r1=0, r2=0, r3=0, timeout_ms=8000):
        calls.append((pc, r0, r2))
        return 7 if pc == _UNIFORM[failed_entry] else 0
    f._call = call
    f.ap.read_block32 = lambda addr, count: [0x64636261] * count
    name = "Init" if failed_entry == "pc_init" else "UnInit"
    with pytest.raises(flm.FLMError, match=name + r"\(fnc=3\) returned 7"):
        if method == "bytes":
            f._verify(0x1000, b"abcd")
        else:
            f.verify_crc(0x1000, 4, zlib.crc32(b"abcd"))
    assert calls[0] == (_UNIFORM["pc_init"], _UNIFORM["flash_base"], 3)
    if failed_entry == "pc_unInit":
        assert calls[-1] == (_UNIFORM["pc_unInit"], 3, 0)
    else:
        assert len(calls) == 1


@pytest.mark.parametrize("primary", [ValueError, KeyboardInterrupt])
def test_verify_logs_cleanup_failure_without_masking_primary(monkeypatch, primary):
    f = _flasher(_UNIFORM)
    events = []
    monkeypatch.setattr(flm.diaglog, "log",
                        lambda event, **fields: events.append((event, fields)))
    def call(pc, r0=0, r1=0, r2=0, r3=0, timeout_ms=8000):
        return 9 if pc == _UNIFORM["pc_unInit"] else 0
    f._call = call
    def read(addr, data):
        raise primary("read interrupted")
    f.verify = read
    with pytest.raises(primary, match="read interrupted"):
        f._verify(0x1000, b"abcd")
    assert events == [
        ("uninit_begin", {"fnc": 3}),
        ("uninit_end", {"fnc": 3, "rc": 9}),
        ("uninit_err", {"fnc": 3, "err": "UnInit(fnc=3)_returned_9"}),
    ]


@pytest.mark.parametrize("outcome", ["success", "status", "exception"])
def test_uninit_diagnostics_bracket_actual_call(monkeypatch, outcome):
    f = _flasher(_UNIFORM)
    events = []
    error = RuntimeError("link failure")
    monkeypatch.setattr(flm.diaglog, "log",
                        lambda tag, **fields: events.append((tag, fields)))

    def call(pc, fnc):
        events.append(("call", pc, fnc))
        if outcome == "exception":
            raise error
        return 9 if outcome == "status" else 0

    f._call = call
    if outcome == "exception":
        with pytest.raises(RuntimeError) as exc:
            f.uninit(3)
        assert exc.value is error
    elif outcome == "status":
        with pytest.raises(flm.FLMError, match=r"UnInit\(fnc=3\) returned 9"):
            f.uninit(3)
    else:
        assert f.uninit(3) is None

    expected = [("uninit_begin", {"fnc": 3}),
                ("call", _UNIFORM["pc_unInit"], 3)]
    if outcome != "exception":
        expected.append(("uninit_end", {"fnc": 3, "rc": 9 if outcome == "status" else 0}))
    assert events == expected


@pytest.mark.parametrize("lost", [False, True])
def test_uninit_skipped_without_call_has_no_diagnostics(monkeypatch, lost):
    algo = _UNIFORM if lost else {k: v for k, v in _UNIFORM.items() if k != "pc_unInit"}
    f = _flasher(algo)
    f._lost = lost
    events = []
    monkeypatch.setattr(flm.diaglog, "log",
                        lambda tag, **fields: events.append((tag, fields)))
    assert f.uninit(3) is None
    assert events == []
