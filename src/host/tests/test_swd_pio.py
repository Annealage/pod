"""Host-side tests for the on-pod SWD transport's WAIT handling
(annealage_pod.debug.swd_pio).

The module needs rp2/machine/micropython, so those are stubbed while the real
file is loaded under a private name; the PIO state machine is replaced by a
double that answers the SWD wire protocol with a scripted ACK sequence. Retry
budgets are time based, so each test drives its own clock.
"""

import importlib.util
import os
import sys
import types

import pytest

_PATH = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "mpy", "annealage_pod", "debug",
    "swd_pio.py"))
_MPY = os.path.dirname(os.path.dirname(os.path.dirname(_PATH)))
if _MPY not in sys.path:
    sys.path.insert(0, _MPY)

WAIT, OK, FAULT = 2, 1, 4
DATA = 0x12345678


@pytest.fixture
def pio(monkeypatch):
    import annealage_pod.debug  # noqa: F401 - parent package for the relative import
    rp2 = types.ModuleType("rp2")
    rp2.PIO = types.SimpleNamespace(OUT_HIGH=0, OUT_LOW=0, SHIFT_RIGHT=0)
    rp2.asm_pio = lambda *a, **k: (lambda f: f)
    mp = types.ModuleType("micropython")
    mp.native = lambda f: f
    machine = types.ModuleType("machine")
    machine.Pin = object
    for name, mod in (("rp2", rp2), ("micropython", mp), ("machine", machine)):
        monkeypatch.setitem(sys.modules, name, mod)
    spec = importlib.util.spec_from_file_location(
        "annealage_pod.debug._swd_pio_under_test", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeSM:
    """Answers the transport's put/get protocol: a control word selects output
    (followed by a data word) or input; each 3-bit input is an ACK taken from
    `acks` (the last one repeats), a 32-bit input carries DATA."""

    def __init__(self, acks):
        self.acks = list(acks)
        self.outputs = []        # data words written to the wire
        self.events = []
        self.requests = 0
        self._want_data = False
        self._input_bits = None

    def put(self, v):
        if self._want_data:
            self._want_data = False
            self.outputs.append(v)
            self.events.append(("out", self._output_bits, v))
            return
        if v & 1:
            self._input_bits = (v >> 1) + 1
            self.events.append(("in", self._input_bits))
        else:
            self._output_bits = (v >> 1) + 1
            self._want_data = True

    def get(self):
        n = self._input_bits
        if n == 3:
            self.requests += 1
            ack = self.acks.pop(0) if len(self.acks) > 1 else self.acks[0]
            return ack << 29
        if n == 32:
            return DATA
        if n == 1:
            return (bin(DATA).count("1") & 1) << 31
        return 0


def _swd(pio, acks):
    swd = object.__new__(pio.SWDPio)
    swd.sm = _FakeSM(acks)
    swd.reset_seq = 0
    swd.needs_dpidr = False
    return swd


@pytest.fixture
def clock(pio, monkeypatch):
    """Clock that advances `step` ms per read."""
    state = types.SimpleNamespace(now=0, step=0)

    def ticks_ms():
        state.now += state.step
        return state.now
    monkeypatch.setattr(pio, "time", types.SimpleNamespace(
        ticks_ms=ticks_ms, ticks_diff=lambda a, b: a - b))
    return state


def test_read_retries_a_wait_until_the_target_answers(pio, clock):
    swd = _swd(pio, [WAIT] * 5 + [OK])
    assert swd.read(1, 0x0C) == (OK, DATA)
    assert swd.sm.requests == 6


def test_read_wait_budget_is_time_not_a_retry_count(pio, clock):
    # A slow cold read WAITs for far more than the old 1000-retry cap; with the
    # clock standing still the budget has not run out.
    swd = _swd(pio, [WAIT] * 5000 + [OK])
    assert swd.read(1, 0x0C) == (OK, DATA)


def test_read_gives_up_on_a_wait_that_outlasts_the_time_budget(pio, clock):
    clock.step = pio._WAIT_MS
    swd = _swd(pio, [WAIT])
    ack, val = swd.read(1, 0x0C)
    assert ack == WAIT and val is None
    assert swd.sm.requests < pio._WAIT_MAX


def test_read_gives_up_on_a_wait_after_the_retry_cap_even_if_time_stands_still(
        pio, clock):
    swd = _swd(pio, [WAIT])
    ack, _ = swd.read(1, 0x0C)
    assert ack == WAIT
    assert swd.sm.requests == pio._WAIT_MAX


def test_read_does_not_retry_a_fault(pio, clock):
    swd = _swd(pio, [FAULT])
    assert swd.read(1, 0x0C) == (FAULT, None)
    assert swd.sm.requests == 1


def test_write_retries_a_wait_and_sends_the_data_once(pio, clock):
    swd = _swd(pio, [WAIT, WAIT, OK])
    assert swd.write(1, 0x0C, 0xCAFEF00D) == OK
    assert swd.sm.requests == 3
    assert swd.sm.outputs.count(0xCAFEF00D) == 1


def test_write_gives_up_on_a_wait_that_outlasts_the_time_budget(pio, clock):
    clock.step = pio._WAIT_MS
    swd = _swd(pio, [WAIT])
    assert swd.write(1, 0x0C, 1) == WAIT


def test_block_read_retries_waits_on_both_transfers(pio, clock):
    swd = _swd(pio, [WAIT, WAIT, OK, WAIT, OK])
    assert swd.read_drw_block(1) == [DATA]


class _BlockReadSM(_FakeSM):
    def __init__(self, words, bad_parity=None):
        super().__init__([OK])
        self.words = iter(words)
        self.bad_parity = bad_parity
        self.phase = 0
        self.inputs = []

    def get(self):
        n = self._input_bits
        self.inputs.append(n)
        if n == 32:
            self.word = next(self.words)
            return self.word
        if n == 1:
            parity = bin(self.word).count("1") & 1
            parity ^= self.phase == self.bad_parity
            self.phase += 1
            return parity << 31
        return super().get()


def test_block_read_returns_words_with_valid_parity(pio, clock):
    swd = _swd(pio, [OK])
    swd.sm = _BlockReadSM([0, 0x12345678, 0x12345678, 0x80000000])
    assert swd.read_drw_block(2) == [0x12345678, 0x80000000]


@pytest.mark.parametrize("phase, message, requests", [
    (0, "DRW read parity", 1),
    (1, "RDBUFF read parity", 2),
    (2, "DRW read parity", 3),
    (3, "RDBUFF read parity", 4),
])
def test_block_read_rejects_bad_parity_after_turnaround(
        pio, clock, phase, message, requests):
    swd = _swd(pio, [OK])
    swd.sm = _BlockReadSM([0, 0x12345678, 0x12345678, 0x80000000], phase)
    with pytest.raises(pio.SWDError, match=message):
        swd.read_drw_block(2)
    assert swd.sm.requests == requests
    assert swd.sm.inputs[-2:] == [1, swd.TRN_RW]
    assert swd.write(0, 0, 0xA5A5A5A5) == OK
    assert 0xA5A5A5A5 in swd.sm.outputs


def test_block_read_raises_when_a_wait_outlasts_the_time_budget(pio, clock):
    clock.step = pio._WAIT_MS
    swd = _swd(pio, [WAIT])
    with pytest.raises(pio.SWDError) as e:
        swd.read_drw_block(1)
    assert e.value.ack == WAIT


def test_block_read_raises_on_a_fault_at_once(pio, clock):
    swd = _swd(pio, [OK, FAULT])
    with pytest.raises(pio.SWDError) as e:
        swd.read_drw_block(1)
    assert e.value.ack == FAULT


def test_block_write_retries_a_wait_without_dropping_or_repeating_a_word(pio, clock):
    swd = _swd(pio, [OK, WAIT, WAIT, OK])
    swd.write_drw_block([0xAAAA0001, 0xBBBB0002])
    words = [w for w in swd.sm.outputs if w in (0xAAAA0001, 0xBBBB0002)]
    assert words == [0xAAAA0001, 0xBBBB0002]


def test_block_write_raises_when_a_wait_outlasts_the_time_budget(pio, clock):
    clock.step = pio._WAIT_MS
    swd = _swd(pio, [WAIT])
    with pytest.raises(pio.SWDError):
        swd.write_drw_block([1])


@pytest.mark.parametrize("ack", [0, 3, 5, 6, 7])
@pytest.mark.parametrize("operation", ["read", "write", "posted", "rdbuff", "block_write"])
def test_invalid_ack_drains_before_reset_and_preserves_failure(pio, clock, ack, operation):
    swd = _swd(pio, [OK, ack] if operation == "rdbuff" else [ack])
    if operation == "read":
        assert swd.read(1, 12) == (ack, None)
    elif operation == "write":
        assert swd.write(1, 12, 0xabcdef01) == ack
    else:
        with pytest.raises(pio.SWDError) as exc:
            if operation == "block_write":
                swd.write_drw_block([0xabcdef01])
            else:
                swd.read_drw_block(1)
        assert exc.value.ack == ack

    events = swd.sm.events
    last_ack = max(i for i, event in enumerate(events) if event == ("in", 3))
    assert events[last_ack + 1:last_ack + 4] == [
        ("in", 32), ("in", 1), ("in", swd.TRN_RW)]
    assert events[last_ack + 4:] == [
        ("out", 32, 0xffffffff), ("out", 28, 0x0fffffff),
        ("out", 2, 0)]
    assert swd.sm.requests == (2 if operation == "rdbuff" else 1)
    assert swd.reset_seq == 1
    assert swd.needs_dpidr


def test_line_reset_gates_transfers_until_valid_dpidr(pio):
    swd = _swd(pio, [OK])
    swd.line_reset()
    assert swd.reset_seq == 1 and swd.needs_dpidr
    for operation in (
            lambda: swd.read(1, 0),
            lambda: swd.read(0, 4),
            lambda: swd.write(0, 0, 0),
            lambda: swd.read_drw_block(0),
            lambda: swd.write_drw_block([])):
        with pytest.raises(pio.SWDError, match="DPIDR"):
            operation()
    assert swd.sm.requests == 0
    assert swd.read(0, 0) == (OK, DATA)
    assert not swd.needs_dpidr
    assert swd.reset_seq == 1
    assert swd.read(1, 12) == (OK, DATA)


def test_failed_dpidr_does_not_clear_gate(pio):
    swd = _swd(pio, [FAULT])
    swd.line_reset()
    assert swd.read(0, 0) == (FAULT, None)
    assert swd.needs_dpidr
    swd.sm = _BlockReadSM([DATA], bad_parity=0)
    assert swd.read(0, 0) == (OK, ("PARITY", DATA))
    assert swd.needs_dpidr
