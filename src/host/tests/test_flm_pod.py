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
        ticks_ms=lambda: 0, ticks_diff=lambda a, b: 0))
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


def _verify_flasher(remapped_ok=True):
    """Flasher whose first verify() hits a dead port (forcing a relink), whose
    second reads an unmapped flash (a mismatch), and whose third, after
    Init(verify), matches or mismatches per `remapped_ok`."""
    f = flm.FLMFlasher(_DropAP(), _DropCM(), _UNIFORM)
    f._loaded = True
    events = []
    state = {"n": 0}

    def verify(addr, data):
        state["n"] += 1
        events.append("verify")
        if state["n"] == 1:
            raise _swd_dap.SWDError("RDBUFF read ack=2")
        if state["n"] == 2 or not remapped_ok:
            raise flm.FLMError("verify mismatch")
    f.verify = verify
    f.init = lambda fnc, **k: events.append("init%d" % fnc)
    f.uninit = lambda fnc: events.append("uninit%d" % fnc)
    return f, events


def test_verify_remaps_the_flash_after_a_relink():
    f, events = _verify_flasher()
    f._verify(0x1000, b"\x00" * 8)
    assert events.index("init3") < events.index("verify", events.index("init3"))
    assert events[-1] == "uninit3"


def test_verify_that_still_mismatches_after_init_reports_the_resync():
    f, events = _verify_flasher(remapped_ok=False)
    with pytest.raises(flm.FLMError, match="verify mismatch.*re-synced"):
        f._verify(0x1000, b"\x00" * 8)
    assert events[-1] == "uninit3"


def test_verify_mismatch_survives_a_dead_port_during_uninit():
    f, events = _verify_flasher(remapped_ok=False)

    def dead_uninit(fnc):
        raise _swd_dap.SWDError("write_ap 0x0: ack=7")
    f.uninit = dead_uninit
    with pytest.raises(flm.FLMError, match="verify mismatch"):
        f._verify(0x1000, b"\x00" * 8)


def test_verify_mismatch_without_a_relink_is_not_retried():
    f = _flasher(_UNIFORM)
    calls = []
    f.init = lambda fnc, **k: calls.append("init")

    def mismatch(addr, data):
        calls.append("verify")
        raise flm.FLMError("verify mismatch")
    f.verify = mismatch
    with pytest.raises(flm.FLMError, match="verify mismatch"):
        f._verify(0x1000, b"\x00" * 8)
    assert calls == ["verify"]
