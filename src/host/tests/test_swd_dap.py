"""Host-side tests for the on-pod Cortex-M debug helpers
(annealage_pod.debug.swd_dap.CortexM).

swd_dap imports swd_pio (rp2 PIO) for its ACK constants only, so a stub carrying
those is swapped into sys.modules while the real swd_dap is loaded under a
private name; the shared swd_dap stub the ops/flm tests use is left alone.
"""

import importlib.util
import os
import sys
import types

import pytest

_PATH = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "mpy", "annealage_pod", "debug",
    "swd_dap.py"))
_MPY = os.path.dirname(os.path.dirname(os.path.dirname(_PATH)))
if _MPY not in sys.path:
    sys.path.insert(0, _MPY)


@pytest.fixture
def swd_dap(monkeypatch):
    import annealage_pod.debug  # noqa: F401 - parent package for the relative import
    pio = types.ModuleType("annealage_pod.debug.swd_pio")
    pio.SWD_OK, pio.SWD_WAIT, pio.SWD_FAULT = 1, 2, 4
    pio.SWDError = type("SWDError", (Exception,), {})
    monkeypatch.setitem(sys.modules, "annealage_pod.debug.swd_pio", pio)
    spec = importlib.util.spec_from_file_location(
        "annealage_pod.debug._swd_dap_under_test", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _CortexM7AP:
    """DHCSR as a Cortex-M7 behaves: C_MASKINTS only changes in a write that
    leaves the core halted; a write that also clears C_HALT keeps the old
    value (the architecture calls that combination UNPREDICTABLE)."""

    def __init__(self, d, halted, maskints):
        self.d = d
        self.halted = halted
        self.maskints = maskints
        self.writes = []

    def read32(self, addr):
        assert addr == self.d.DHCSR
        return (self.d.C_DEBUGEN | (self.d.C_HALT if self.halted else 0)
                | (self.d.C_MASKINTS if self.maskints else 0)
                | (self.d.S_HALT if self.halted else 0))

    def write32(self, addr, value):
        assert addr == self.d.DHCSR and value >> 16 == 0xA05F
        self.writes.append(value)
        halt = bool(value & self.d.C_HALT)
        if halt:
            self.maskints = bool(value & self.d.C_MASKINTS)
        self.halted = halt


def test_resume_after_an_flm_call_unmasks_interrupts(swd_dap):
    # The FLM runner leaves the core halted on its BKPT with C_MASKINTS set.
    ap = _CortexM7AP(swd_dap, halted=True, maskints=True)
    swd_dap.CortexM(ap).resume()
    assert not ap.halted
    assert not ap.maskints, "target left running with interrupts masked"


def test_resume_recovers_a_core_already_running_masked(swd_dap):
    ap = _CortexM7AP(swd_dap, halted=False, maskints=True)
    swd_dap.CortexM(ap).resume()
    assert not ap.halted and not ap.maskints


def test_plain_resume_is_a_single_write(swd_dap):
    ap = _CortexM7AP(swd_dap, halted=True, maskints=False)
    swd_dap.CortexM(ap).resume()
    assert ap.writes == [swd_dap.DBGKEY | swd_dap.C_DEBUGEN]
    assert not ap.halted


class _ResettingDP:
    """A debug port that NAKs every access for `down` reconnect attempts, as
    an i.MX RT105x does while a system reset holds its SW-DP."""

    def __init__(self, d, down):
        self.d = d
        self.down = down
        self.connects = 0
        self.ap_writes = []

    def connect(self):
        self.connects += 1
        if self.connects <= self.down:
            raise self.d.TransferError("read_dp 0x0: ack=7", 7)

    def write_ap(self, reg, value, apsel=0):
        self.ap_writes.append((reg, value))

    def read_ap(self, reg, apsel=0):
        return 0


@pytest.fixture
def clock(swd_dap, monkeypatch):
    now = [0]
    monkeypatch.setattr(swd_dap, "time", types.SimpleNamespace(
        ticks_ms=lambda: now[0], ticks_diff=lambda a, b: a - b,
        sleep_ms=lambda ms: now.__setitem__(0, now[0] + ms)))
    return now


def test_reconnect_waits_out_a_reset_and_rewrites_csw(swd_dap, clock):
    dp = _ResettingDP(swd_dap, down=3)
    ap = swd_dap.MEMAP(dp)
    ap._csw = swd_dap.CSW_WORD      # what was set before the reset
    ap.reconnect()
    assert dp.connects == 4
    # The AP came back with its reset CSW, so the cached value must not
    # suppress rewriting it.
    assert dp.ap_writes[0] == (swd_dap.AP_CSW, swd_dap.CSW_WORD)


def test_reconnect_gives_up_after_its_timeout(swd_dap, clock):
    ap = swd_dap.MEMAP(_ResettingDP(swd_dap, down=10 ** 6))
    with pytest.raises(swd_dap.TransferError):
        ap.reconnect(timeout_ms=50)
    assert clock[0] <= 60


class _PostedReadSwd:
    def __init__(self, d, posted):
        self.d = d
        self.posted = posted
        self.reads = []
        self.writes = []

    def read(self, apndp, addr):
        self.reads.append((apndp, addr))
        if apndp:
            return self.posted
        return self.d.SWD_OK, 0x12345678

    def write(self, apndp, addr, value):
        self.writes.append((apndp, addr, value))
        return self.d.SWD_OK


@pytest.mark.parametrize("ack", [2, 4, 7])
def test_posted_ap_read_failure_does_not_fetch_rdbuff(swd_dap, ack):
    swd = _PostedReadSwd(swd_dap, (ack, None))
    with pytest.raises(swd_dap.TransferError) as exc:
        swd_dap.DebugPort(swd=swd).read_ap(swd_dap.AP_IDR, apsel=2)
    assert exc.value.ack == ack
    assert swd.reads == [(1, swd_dap.AP_IDR & 0xC)]
    assert swd.writes == [(0, swd_dap.DP_SELECT, 0x020000F0)]


def test_posted_ap_read_parity_error_does_not_fetch_rdbuff(swd_dap):
    swd = _PostedReadSwd(swd_dap, (swd_dap.SWD_OK, ("PARITY", 0xDEADBEEF)))
    with pytest.raises(swd_dap.TransferError, match="parity error") as exc:
        swd_dap.DebugPort(swd=swd).read_ap(swd_dap.AP_IDR)
    assert exc.value.ack is None
    assert swd.reads == [(1, swd_dap.AP_IDR & 0xC)]


def test_posted_ap_read_returns_rdbuff_not_previous_result(swd_dap):
    swd = _PostedReadSwd(swd_dap, (swd_dap.SWD_OK, 0xDEADBEEF))
    assert swd_dap.DebugPort(swd=swd).read_ap(swd_dap.AP_IDR, apsel=2) == 0x12345678
    assert swd.reads == [(1, swd_dap.AP_IDR & 0xC), (0, swd_dap.DP_RDBUFF)]
    assert swd.writes == [(0, swd_dap.DP_SELECT, 0x020000F0)]


class _RecordingSwd:
    """SWD transport double: answers DPIDR and the power handshake and records
    every DP write."""

    def __init__(self, d):
        self.d = d
        self.dp_writes = []

    def jtag_to_swd(self):
        pass

    def read(self, apndp, addr):
        if addr == self.d.DP_CTRL_STAT:
            return self.d.SWD_OK, self.d.PWRUP_ACK
        return self.d.SWD_OK, 0x2BA01477

    def write(self, apndp, addr, value):
        self.dp_writes.append((addr, value))
        return self.d.SWD_OK


def test_connect_recovery_cancels_a_pending_ap_transaction(swd_dap):
    # A line reset may leave the AP transaction a WAIT-exhausted access started
    # pending, so the connect's ABORT must carry DAPABORT as well.
    swd = _RecordingSwd(swd_dap)
    swd_dap.DebugPort(swd=swd).connect()
    aborts = [v for a, v in swd.dp_writes if a == swd_dap.DP_ABORT]
    assert aborts == [swd_dap.ABORT_CLEAR_ALL | swd_dap.DAPABORT]


class _GenerationSwd:
    def __init__(self, d):
        self.d = d
        self.reset_seq = 0
        self.needs_dpidr = False
        self.events = []
        self.dpidr_ack = d.SWD_OK
        self.abort_ack = d.SWD_OK

    def line_reset(self):
        self.reset_seq += 1
        self.needs_dpidr = True
        self.events.append(("reset",))

    def jtag_to_swd(self):
        self.line_reset()

    def read(self, apndp, addr):
        self.events.append(("read", apndp, addr))
        if not apndp and addr == self.d.DP_DPIDR:
            if self.dpidr_ack == self.d.SWD_OK:
                self.needs_dpidr = False
            return self.dpidr_ack, 0x2BA01477
        if not apndp and addr == self.d.DP_CTRL_STAT:
            return self.d.SWD_OK, self.d.PWRUP_ACK
        return self.d.SWD_OK, 0x12345678

    def write(self, apndp, addr, value):
        self.events.append(("write", apndp, addr, value))
        if not apndp and addr == self.d.DP_ABORT:
            return self.abort_ack
        return self.d.SWD_OK


def test_repeated_invalid_dpidr_fails_without_recursive_reconnect(swd_dap):
    swd = _GenerationSwd(swd_dap)
    dp = swd_dap.DebugPort(swd)
    swd.line_reset()
    swd.dpidr_ack = 7
    for _ in range(2):
        with pytest.raises(swd_dap.TransferError) as exc:
            dp.read_ap(swd_dap.AP_IDR)
        assert exc.value.ack == 7
    assert sum(event == ("reset",) for event in swd.events) == 3
    assert dp.ready_seq is None
    assert not any(event[0] == "write" for event in swd.events)


def test_raw_dpidr_does_not_validate_cached_select(swd_dap):
    swd = _GenerationSwd(swd_dap)
    dp = swd_dap.DebugPort(swd)
    dp.read_ap(swd_dap.AP_IDR, 2)
    swd.line_reset()
    swd.read(0, swd_dap.DP_DPIDR)
    swd.events.clear()
    dp.read_ap(swd_dap.AP_IDR, 2)
    assert swd.events[0] == ("reset",)
    assert ("write", 0, swd_dap.DP_SELECT, 0x020000F0) in swd.events
    assert dp.ready_seq == swd.reset_seq


def test_failed_abort_does_not_mark_connection_ready(swd_dap):
    swd = _GenerationSwd(swd_dap)
    dp = swd_dap.DebugPort(swd)
    swd.line_reset()
    swd.abort_ack = swd_dap.SWD_FAULT
    with pytest.raises(swd_dap.TransferError) as exc:
        dp.write_ap(swd_dap.AP_TAR, 0x20000000)
    assert exc.value.ack == swd_dap.SWD_FAULT
    assert dp.ready_seq is None
    assert not any(event[0:2] == ("write", 1) for event in swd.events)
    swd.abort_ack = swd_dap.SWD_OK
    dp.write_ap(swd_dap.AP_TAR, 0x20000000)
    assert dp.ready_seq == swd.reset_seq


def test_each_memap_reinitialises_csw_after_recovery(swd_dap):
    swd = _GenerationSwd(swd_dap)
    dp = swd_dap.DebugPort(swd)
    aps = [swd_dap.MEMAP(dp, 0), swd_dap.MEMAP(dp, 1)]
    for ap in aps:
        ap.read32(0x20000000)
    swd.line_reset()
    swd.read(0, swd_dap.DP_DPIDR)
    swd.events.clear()
    for ap in aps:
        ap.read32(0x20000000)
    csw = ("write", 1, swd_dap.AP_CSW, swd_dap.CSW_WORD)
    assert swd.events.count(csw) == 2
    assert swd.events[0] == ("reset",)


def test_failed_recovery_does_not_use_cached_csw(swd_dap):
    swd = _GenerationSwd(swd_dap)
    dp = swd_dap.DebugPort(swd)
    ap = swd_dap.MEMAP(dp)
    ap.read32(0x20000000)
    swd.line_reset()
    swd.dpidr_ack = 7
    swd.events.clear()
    with pytest.raises(swd_dap.TransferError):
        ap.read32(0x20000000)
    assert not any(event[0:2] == ("write", 1) for event in swd.events)


class _ResetAP:
    """Core behind a system reset: the reset vector catch holds it halted only
    when `catches`; otherwise the reset clears the halt and a later halt request
    stops it wherever it is."""

    def __init__(self, d, catches, clock):
        self.d = d
        self.catches = catches
        self.clock = clock
        self.halted = False
        self.halt_writes_at = []

    def read32(self, addr):
        assert addr == self.d.DHCSR
        return self.d.S_HALT if self.halted else 0

    def write32(self, addr, value):
        if addr == self.d.DHCSR and value & self.d.C_HALT:
            self.halted = True
            self.halt_writes_at.append(self.clock[0])
        elif addr == self.d.AIRCR:
            self.halted = self.catches

    def reconnect(self):
        pass


@pytest.fixture
def ticking(swd_dap, monkeypatch):
    """Clock that advances 5 ms per read."""
    now = [0]

    def ticks_ms():
        now[0] += 5
        return now[0]
    monkeypatch.setattr(swd_dap, "time", types.SimpleNamespace(
        ticks_ms=ticks_ms, ticks_diff=lambda a, b: a - b))
    return now


def test_reset_and_halt_reports_a_caught_vector(swd_dap, ticking):
    ap = _ResetAP(swd_dap, catches=True, clock=ticking)
    assert swd_dap.CortexM(ap).reset_and_halt() is True


def test_reset_and_halt_halts_in_place_and_says_so_after_the_catch_window(
        swd_dap, ticking):
    ap = _ResetAP(swd_dap, catches=False, clock=ticking)
    assert swd_dap.CortexM(ap).reset_and_halt(catch_ms=150) is False
    assert ap.halted
    # The in-place halt is the last halt request and comes only after the
    # catch window: a slow-booting part is given time to reach its vector.
    assert ap.halt_writes_at[-1] - ap.halt_writes_at[0] >= 150


def test_reset_and_halt_raises_when_the_core_cannot_be_halted(swd_dap, ticking):
    ap = _ResetAP(swd_dap, catches=False, clock=ticking)
    ap.write32 = lambda addr, value: None
    with pytest.raises(swd_dap.TransferError):
        swd_dap.CortexM(ap).reset_and_halt(catch_ms=20)


@pytest.mark.parametrize("method", ["sysreset", "reset_and_halt"])
@pytest.mark.parametrize("failure", [None, "write", "reconnect"])
def test_reset_diagnostics_bracket_write_and_reconnect(
        swd_dap, ticking, monkeypatch, method, failure):
    events = []
    error = RuntimeError("link failure")
    ap = _ResetAP(swd_dap, catches=True, clock=ticking)
    write32 = ap.write32

    def write(addr, value):
        if addr == swd_dap.AIRCR:
            events.append(("write", addr, value))
            if failure == "write":
                raise error
        write32(addr, value)

    def reconnect():
        events.append(("reconnect",))
        if failure == "reconnect":
            raise error

    monkeypatch.setattr(ap, "write32", write)
    monkeypatch.setattr(ap, "reconnect", reconnect)
    monkeypatch.setattr(swd_dap.diaglog, "log",
                        lambda tag, **fields: events.append((tag, fields)))
    reset = getattr(swd_dap.CortexM(ap), method)
    if failure:
        with pytest.raises(RuntimeError) as exc:
            reset()
        assert exc.value is error
    else:
        assert reset() is (True if method == "reset_and_halt" else None)

    fields = {"path": method}
    expected = [
        ("sysreset_write_begin", fields),
        ("write", swd_dap.AIRCR, swd_dap.AIRCR_VECTKEY | swd_dap.AIRCR_SYSRESETREQ),
    ]
    if failure != "write":
        expected += [("sysreset_write_end", fields),
                     ("sysreset_reconnect_begin", fields), ("reconnect",)]
        if failure != "reconnect":
            expected.append(("sysreset_reconnect_end", fields))
    assert events == expected
