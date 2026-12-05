"""Host-side unit tests for the on-pod SWD register/memory helpers
(annealage_pod.debug.ops). ops imports machine-bound submodules (swd_dap pulls
in machine/rp2), so those are stubbed in sys.modules before import; dbgsrv stays
real (its REGSEL_MAX/MAX_DATA/FLASH_TOP and _read_mem/_write_mem are exercised).

These cover the validation/guard branches that live on the pod and were
otherwise only reachable on hardware: the regsel range check, the running-core
gate, the length cap, the bad-hex guard, the flash/protect refusal, and the
{ok: False} error shape on a transfer failure. The guard branches return before
_ensure(), so most need no fake target; the success paths monkeypatch _ensure.
"""

import sys
import types

import pytest

# Make the on-pod package importable and stub its machine-bound submodules
# (shared with test_flm_pod, see _pod_stubs).
from ._pod_stubs import install

install()

import annealage_pod.debug.ops as ops          # noqa: E402
import annealage_pod.debug.dbgsrv as dbgsrv     # noqa: E402


@pytest.fixture
def fake_clock(monkeypatch):
    """holders.py calls time.ticks_ms()/ticks_diff(), MicroPython-only names
    CPython's time module lacks. Stands in a controllable monotonic pair so
    the SWD guard tests below can advance "now" deterministically, and clears
    both holders state and the guard's own sticky-window record before/after
    so a guard claim in one test cannot leak into the next.
    """
    now = types.SimpleNamespace(ms=0)
    monkeypatch.setattr(
        ops.holders, "time",
        types.SimpleNamespace(ticks_ms=lambda: now.ms,
                              ticks_diff=lambda a, b: a - b))
    ops.holders.clear()
    ops._last = None
    yield now
    ops.holders.clear()
    ops._last = None


class _FakeCM:
    def __init__(self, halted=True, reg=0xCAFEBABE, dhcsr=0x00020000, caught=True):
        self._halted = halted
        self._reg = reg
        self._dhcsr = dhcsr
        self.caught = caught          # what reset_and_halt() reports
        self.written = {}
        self.sysreset_called = False
        self.reset_halt_called = False

    def is_halted(self):
        return self._halted

    def halt(self):
        self._halted = True

    def resume(self):
        self._halted = False

    def sysreset(self):
        self.sysreset_called = True
        self._halted = False

    def reset_and_halt(self):
        self.reset_halt_called = True
        self._halted = True
        return self.caught

    def read_dhcsr(self):
        return self._dhcsr

    def read_core_reg(self, regsel):
        return self._reg

    def write_core_reg(self, regsel, value):
        self.written[regsel] = value


def _patch_session(monkeypatch, cm=None, ap=None):
    """Make _ensure() return a fake (dp, ap, cm) without real SWD."""
    cm = cm or _FakeCM()
    monkeypatch.setattr(ops, "_ensure", lambda clkdiv=8, **kw: (object(), ap, cm))
    return cm


# ── guard branches (return before _ensure; no target needed) ──────────────


class TestGuards:
    def test_read_reg_out_of_range(self):
        r = ops.read_reg(dbgsrv.REGSEL_MAX + 1)
        assert r["ok"] is False and "out of range" in r["err"]
        assert ops.read_reg(-1)["ok"] is False

    def test_write_reg_out_of_range(self):
        assert ops.write_reg(99, 0)["ok"] is False

    def test_read_mem_length_cap(self):
        r = ops.read_mem(0x20000000, dbgsrv.MAX_DATA + 1)
        assert r["ok"] is False and "out of range" in r["err"]
        assert ops.read_mem(0x20000000, -1)["ok"] is False

    def test_write_mem_bad_hex(self):
        r = ops.write_mem(0x20000000, "zz")
        assert r["ok"] is False and "bad hex" in r["err"]

    def test_write_mem_backstop_refuses_code_region(self):
        # No protect -> the Cortex-M code-region backstop refuses addr < SRAM base.
        r = ops.write_mem(0x100, "deadbeef")
        assert r["ok"] is False and "code/flash region" in r["err"]

    def test_write_mem_protect_refuses_overlap(self):
        r = ops.write_mem(0x10000000, "deadbeef",
                          protect=[[0x10000000, 0x10200000]])
        assert r["ok"] is False and "write-protected" in r["err"]

    def test_write_mem_oversize(self):
        r = ops.write_mem(0x20000000, "00" * (dbgsrv.MAX_DATA + 1))
        assert r["ok"] is False and "exceeds" in r["err"]


# ── success / state paths (monkeypatch _ensure) ───────────────────────────


class TestRegisters:
    def test_read_reg_running_core(self, monkeypatch):
        _patch_session(monkeypatch, cm=_FakeCM(halted=False))
        r = ops.read_reg(15)
        assert r["ok"] is False and "running" in r["err"]

    def test_read_reg_halted(self, monkeypatch):
        _patch_session(monkeypatch, cm=_FakeCM(halted=True, reg=0x1234))
        r = ops.read_reg(15)
        assert r == {"ok": True, "regsel": 15, "value": 0x1234}

    def test_write_reg_masks_value(self, monkeypatch):
        cm = _patch_session(monkeypatch, cm=_FakeCM(halted=True))
        r = ops.write_reg(13, 0x1_0000_0001)            # masked to 32 bits
        assert r["ok"] is True and r["value"] == 1
        assert cm.written[13] == 1

    def test_halt_resume(self, monkeypatch):
        cm = _patch_session(monkeypatch, cm=_FakeCM(halted=False))
        assert ops.halt()["halted"] is True and cm.is_halted() is True
        assert ops.resume()["halted"] is False and cm.is_halted() is False

    def test_transfer_error_is_result_not_raise(self, monkeypatch):
        def _boom(clkdiv=8):
            raise RuntimeError("SWD TransferError")
        monkeypatch.setattr(ops, "_ensure", _boom)
        r = ops.halt()
        assert r["ok"] is False and "TransferError" in r["err"]


class TestMemory:
    def test_read_mem_success(self, monkeypatch):
        _patch_session(monkeypatch)
        monkeypatch.setattr(dbgsrv, "_read_mem", lambda ap, addr, n: b"\xde\xad\xbe\xef")
        r = ops.read_mem(0x20000000, 4)
        assert r["ok"] is True and r["hex"] == "deadbeef" and r["length"] == 4

    def test_write_mem_success_in_ram(self, monkeypatch):
        _patch_session(monkeypatch)
        seen = {}
        monkeypatch.setattr(dbgsrv, "_write_mem",
                            lambda ap, addr, data: seen.update(addr=addr, data=bytes(data)))
        r = ops.write_mem(0x20000000, "deadbeef")
        assert r["ok"] is True and r["length"] == 4
        assert seen["addr"] == 0x20000000 and seen["data"] == b"\xde\xad\xbe\xef"


class _FakeSWDPio:
    def __init__(self, clkdiv):
        self.clkdiv = clkdiv
        self.released = False

    def release(self):
        self.released = True


class _FakeDP:
    """Fake DebugPort recording its build clkdiv + connect count."""
    built = []            # every instance, in build order
    fail_connects = 0     # the first N connects of a fresh instance raise

    def __init__(self, swdio=None, swclk=None, sm_id=None, clkdiv=None):
        self.swd = _FakeSWDPio(clkdiv)
        self.connects = 0
        _FakeDP.built.append(self)

    def connect(self):
        self.connects += 1
        if self.connects <= _FakeDP.fail_connects:
            raise ops.swd_dap.LinkError("read_dp 0x0: ack=7")
        return 0x2BA01477


class _FakeMemAP:
    """MEM-AP whose CSW cache is a plain flag: True while it may be stale."""
    def __init__(self, dp):
        self.csw_cached = True

    def invalidate_csw(self):
        self.csw_cached = False


class TestEnsureClkdiv:
    """ops._ensure must honour a changed clkdiv on a warm stack by rebuilding
    the SWD transport (the #2 caching bug), and reuse it when unchanged."""

    def _wire_fakes(self, monkeypatch):
        import annealage_pod.debug.pio_arbiter as pio_arbiter
        _FakeDP.built = []
        _FakeDP.fail_connects = 0
        monkeypatch.setattr(ops.swd_dap, "LinkError",
                            type("LinkError", (Exception,), {}), raising=False)
        # Fresh, torn-down session each time.
        for g in ("_dp", "_ap", "_cm", "_fpb", "_dwt", "_flm"):
            monkeypatch.setattr(ops, g, None)
        monkeypatch.setattr(ops._rp2_pinmap, "SWD_SWDIO", 14, raising=False)
        monkeypatch.setattr(ops._rp2_pinmap, "SWD_SWCLK", 15, raising=False)
        monkeypatch.setattr(ops.swd_dap, "DebugPort", _FakeDP, raising=False)
        monkeypatch.setattr(ops.swd_dap, "MEMAP", _FakeMemAP, raising=False)
        monkeypatch.setattr(ops.swd_dap, "CortexM", lambda ap: object(), raising=False)
        monkeypatch.setattr(ops.swd_dap, "FPB", lambda ap: object(), raising=False)
        monkeypatch.setattr(ops.swd_dap, "DWT", lambda ap: object(), raising=False)
        monkeypatch.setattr(pio_arbiter, "claim", lambda *a, **k: None)

    def test_same_clkdiv_reuses_session(self, monkeypatch):
        self._wire_fakes(monkeypatch)
        ops._ensure(16)
        ops._ensure(16)
        assert len(_FakeDP.built) == 1          # not rebuilt
        assert _FakeDP.built[0].connects == 2   # reconnected each call

    def test_changed_clkdiv_rebuilds_transport(self, monkeypatch):
        self._wire_fakes(monkeypatch)
        ops._ensure(16)
        first = _FakeDP.built[0]
        ops._ensure(32)
        assert len(_FakeDP.built) == 2          # rebuilt at the new clock
        assert first.swd.released is True        # old transport released
        assert _FakeDP.built[1].swd.clkdiv == 32
        assert ops._dp.swd.clkdiv == 32

    def test_default_clkdiv_is_spec_compliant(self, monkeypatch):
        self._wire_fakes(monkeypatch)
        ops._ensure()                            # no arg -> module default
        assert _FakeDP.built[0].swd.clkdiv == ops.swd_pio.DEFAULT_CLKDIV

    def test_csw_cache_is_dropped_after_a_port_that_went_silent_reconnects(
            self, monkeypatch):
        # A part that resets its MEM-AP while the port is silent comes back with
        # CSW at its reset value, so the cached one must not skip the rewrite.
        self._wire_fakes(monkeypatch)
        now = [0]
        monkeypatch.setattr(ops, "time", types.SimpleNamespace(
            ticks_ms=lambda: now[0], ticks_diff=lambda a, b: a - b,
            sleep_ms=lambda ms: now.__setitem__(0, now[0] + ms)))
        _FakeDP.fail_connects = 3
        _, ap, _ = ops._ensure(16)
        assert _FakeDP.built[0].connects == 4
        assert ap.csw_cached is False

    def test_dead_port_fails_after_the_resync_budget_without_nrst(self, monkeypatch):
        self._wire_fakes(monkeypatch)
        now = [0]
        monkeypatch.setattr(ops, "time", types.SimpleNamespace(
            ticks_ms=lambda: now[0], ticks_diff=lambda a, b: a - b,
            sleep_ms=lambda ms: now.__setitem__(0, now[0] + ms)))
        _FakeDP.fail_connects = 10 ** 9
        with pytest.raises(ops.swd_dap.LinkError):
            ops._ensure(16)
        assert ops._RESYNC_MS <= now[0] <= ops._RESYNC_MS + 100


class TestFlmAlgoInstall:
    """The host-supplied CMSIS algorithm seam.

    The pod carries no flash algorithms; the host extracts one from the target's
    CMSIS pack and installs it. These cover the install/replace bookkeeping and
    the refusal when nothing is installed - the failure a user hits flashing or
    erasing before the host has resolved a pack.
    """

    _ALGO = {
        "name": "nRF52840xxAA",
        "instructions": b"\x00\xbe\x00\xbe",
        "load_address": 0x20000000,
        "static_base": 0x20000400,
        "begin_stack": 0x20001000,
        "begin_data": 0x20002000,
        "pc_init": 0x20000021,
        "pc_erase_sector": 0x20000061,
        "pc_program_page": 0x20000081,
        "flash_base": 0x0,
        "flash_size": 0x100000,
        "page_size": 0x1000,
    }

    @pytest.fixture(autouse=True)
    def _clean_algo(self):
        saved = (ops._flm_algo, ops._flm)
        ops._flm_algo, ops._flm = None, None
        yield
        ops._flm_algo, ops._flm = saved

    def test_no_algo_installed_reports_not_installed(self):
        assert ops.flm_algo_info() == {"installed": False}

    def test_install_summarises_without_echoing_the_blob(self):
        info = ops.set_flm_algo(dict(self._ALGO))
        assert info["installed"] is True
        assert info["name"] == "nRF52840xxAA"
        assert info["blob_bytes"] == 4
        assert info["page_size"] == 0x1000
        assert info["erase_all"] is False        # no pc_eraseAll in this algo
        assert "instructions" not in info

    def test_install_reports_erase_all_when_algo_has_erasechip(self):
        algo = dict(self._ALGO, pc_eraseAll=0x200000A1)
        assert ops.set_flm_algo(algo)["erase_all"] is True

    def test_reinstall_drops_the_flasher_cached_over_the_old_algo(self):
        ops.set_flm_algo(dict(self._ALGO))
        ops._flm = object()                      # stand in for a built flasher
        ops.set_flm_algo(dict(self._ALGO, name="other"))
        assert ops._flm is None
        assert ops.flm_algo_info()["name"] == "other"

    def test_require_flm_without_an_algo_refuses(self):
        with pytest.raises(ValueError, match="no CMSIS flash algorithm installed"):
            ops._require_flm()


class TestFlmRestore:
    """Gap 1 of cmsis-flash-completion.md: an FLM operation ends with the core
    parked on the algorithm's own BKPT trampoline, and a plain resume cannot
    move it past that (the halt is the BKPT instruction, not a debug C_HALT
    request) - only a system reset restarts the DUT's own firmware."""

    @pytest.fixture(autouse=True)
    def _clean_algo(self):
        saved = (ops._flm_algo, ops._flm)
        ops._flm_algo = {"name": "stub"}     # the entry points refuse without one
        yield
        ops._flm_algo, ops._flm = saved

    def test_restore_resets_before_resuming(self):
        cm = _FakeCM()
        ops._flm_restore(cm)
        assert cm.sysreset_called is True
        assert cm.is_halted() is False

    def test_erase_all_flm_restore_failure_is_reported_not_swallowed(
            self, monkeypatch):
        # The bug this closes: erase_all's finally used to swallow a restore
        # failure with a bare `except Exception: pass`, so a DUT left parked on
        # the algorithm's breakpoint looked like a clean {"ok": True} erase.
        # ops.py's own `import time` is CPython's real module here, which lacks
        # ticks_ms/ticks_diff (MicroPython-only names); stub them for the
        # elapsed-time bookkeeping erase_all does around the operation.
        monkeypatch.setattr(ops, "time", types.SimpleNamespace(
            ticks_ms=lambda: 0, ticks_diff=lambda a, b: 0))
        cm = _FakeCM()

        def _boom():
            raise RuntimeError("sysreset failed")
        cm.sysreset = _boom
        _patch_session(monkeypatch, cm=cm)
        fake_flasher = types.SimpleNamespace(
            cm=cm, reload=lambda: None, erase_all=lambda: None)
        monkeypatch.setattr(ops, "_require_flm", lambda: fake_flasher)

        result = ops.erase_all()

        assert result["ok"] is False
        assert "sysreset failed" in result["err"]

    def test_flash_file_flm_loader_resets_before_resuming(
            self, monkeypatch, tmp_path):
        monkeypatch.setattr(ops, "time", types.SimpleNamespace(
            ticks_ms=lambda: 0, ticks_diff=lambda a, b: 0))
        cm = _patch_session(monkeypatch, cm=_FakeCM())
        img = tmp_path / "img.bin"
        img.write_bytes(b"\x00" * 16)
        fake_flasher = types.SimpleNamespace()
        monkeypatch.setattr(ops, "_require_flm", lambda: fake_flasher)
        monkeypatch.setattr(
            ops, "_flm_program_file", lambda fl, addr, f, verify: len(f.read()))

        result = ops.flash_file(0x1000, str(img))

        assert result["ok"] is True
        assert cm.sysreset_called is True

    def test_erase_all_does_not_restore_when_no_algorithm_is_installed(
            self, monkeypatch):
        # _require_flm raising (no algorithm installed) means nothing has
        # touched the DUT yet - the finally must not sysreset a DUT that was
        # never halted. Reproduces a real bug: the equivalent lookup used to
        # be called inside the try, so this refusal still triggered a restore.
        monkeypatch.setattr(ops, "time", types.SimpleNamespace(
            ticks_ms=lambda: 0, ticks_diff=lambda a, b: 0))
        cm = _patch_session(monkeypatch, cm=_FakeCM())
        ops._flm_algo = None

        with pytest.raises(ValueError, match="no CMSIS flash algorithm installed"):
            ops.erase_all()

        assert cm.sysreset_called is False
        assert cm.is_halted() is True     # neither sysreset nor resume ran

    @pytest.mark.parametrize("call", [
        lambda: ops.flash_file(0x1000, "unused"),
        lambda: ops.flash_stream(0x1000, 4, port=0),
        lambda: ops.erase_all(),
    ])
    def test_no_algorithm_is_refused_before_the_dut_is_touched(
            self, monkeypatch, call):
        # _ensure(under_reset=True) can pulse nRST and halt the DUT; with no
        # algorithm to run, nothing would resume it.
        def _touch(*a, **k):
            raise AssertionError("_ensure ran with no algorithm installed")
        monkeypatch.setattr(ops, "_ensure", _touch)
        ops._flm_algo = None

        with pytest.raises(ValueError, match="no CMSIS flash algorithm installed"):
            call()

    def test_erase_all_erase_and_restore_both_failing_reports_the_erase_error(
            self, monkeypatch):
        # The erase's own error must survive a subsequent reset-and-halt
        # failure; the SWD failure is reported in state instead.
        monkeypatch.setattr(ops, "time", types.SimpleNamespace(
            ticks_ms=lambda: 0, ticks_diff=lambda a, b: 0))
        cm = _FakeCM()
        calls = []

        def _halt_boom():
            calls.append(1)
            if len(calls) > 1:       # first call is _flm_begin's
                raise RuntimeError("reset-and-halt failed too")
            cm._halted = True
        cm.reset_and_halt = _halt_boom
        _patch_session(monkeypatch, cm=cm)

        def _erase_boom():
            raise RuntimeError("erase failed")
        fake_flasher = types.SimpleNamespace(
            cm=cm, reload=lambda: None, erase_all=_erase_boom)
        monkeypatch.setattr(ops, "_require_flm", lambda: fake_flasher)

        result = ops.erase_all()

        assert result["ok"] is False
        assert "erase failed" in result["err"]
        assert "reset-and-halt failed too" not in result["err"]
        assert "reset-and-halt failed too" in result["state"]["swd"]

    def test_flash_file_failure_leaves_core_halted_at_reset(
            self, monkeypatch, tmp_path):
        # A failed program must not leave the DUT parked on the algorithm's
        # breakpoint, and must not boot the half-written image.
        monkeypatch.setattr(ops, "time", types.SimpleNamespace(
            ticks_ms=lambda: 0, ticks_diff=lambda a, b: 0))
        cm = _patch_session(monkeypatch, cm=_FakeCM())
        img = tmp_path / "img.bin"
        img.write_bytes(b"\x00" * 16)
        fake_flasher = types.SimpleNamespace()
        monkeypatch.setattr(ops, "_require_flm", lambda: fake_flasher)

        def _boom(fl, addr, f, verify):
            raise RuntimeError("program failed")
        monkeypatch.setattr(ops, "_flm_program_file", _boom)

        with pytest.raises(RuntimeError, match="program failed"):
            ops.flash_file(0x1000, str(img))

        assert cm.reset_halt_called is True
        assert cm.is_halted() is True

    def test_flash_stream_restore_failure_is_reported_not_swallowed(
            self, monkeypatch):
        # Mirrors erase_all's equivalent test: flash_stream's restore call was
        # unguarded, so a restore failure would replace the {"ok": ..., "err":
        # ...} result with a raw exception instead of surfacing in it.
        # netutil is an empty stub module for these tests (see the top of this
        # file) - fake its accept/recv_into/send_all rather than driving real
        # sockets, so a bind to an ephemeral port is the only real I/O needed.
        cm = _FakeCM()

        def _boom():
            raise RuntimeError("sysreset failed")
        cm.sysreset = _boom
        _patch_session(monkeypatch, cm=cm)
        fake_flasher = types.SimpleNamespace(
            page_size=64, written=4,
            program=lambda addr, data, erase, verify: None)
        monkeypatch.setattr(ops, "_require_flm", lambda: fake_flasher)
        monkeypatch.setattr(ops, "_flm_begin", lambda fl: None)
        monkeypatch.setattr(ops, "_flm_erase_range", lambda fl, a, n: None)
        monkeypatch.setattr(
            ops.netutil, "accept",
            lambda srv, timeout: (types.SimpleNamespace(close=lambda: None), None),
            raising=False)
        # A full read (== the requested length), so the transfer itself
        # succeeds and err is still None when the finally's restore runs.
        monkeypatch.setattr(ops.netutil, "recv_into", lambda cl, buf: len(buf),
                            raising=False)
        monkeypatch.setattr(ops.netutil, "send_all", lambda *a, **k: None,
                            raising=False)

        result = ops.flash_stream(0x1000, 4, port=0)

        assert "sysreset failed" in result["err"]

    def test_flash_stream_failure_reports_progress_and_leaves_core_halted(
            self, monkeypatch):
        cm = _FakeCM()
        _patch_session(monkeypatch, cm=cm)
        calls = []

        def _program(addr, data, erase, verify):
            calls.append(addr)
            fake_flasher.written = len(data)
            if len(calls) == 2:
                fake_flasher.written = 0
                raise RuntimeError("write_dp 0x8: ack=7")
        fake_flasher = types.SimpleNamespace(page_size=64, written=0,
                                             program=_program)
        monkeypatch.setattr(ops, "_require_flm", lambda: fake_flasher)
        monkeypatch.setattr(ops, "_flm_begin", lambda fl: None)
        monkeypatch.setattr(ops, "_flm_erase_range", lambda fl, a, n: None)
        monkeypatch.setattr(
            ops.netutil, "accept",
            lambda srv, timeout: (types.SimpleNamespace(close=lambda: None), None),
            raising=False)
        monkeypatch.setattr(ops.netutil, "recv_into", lambda cl, buf: len(buf),
                            raising=False)
        monkeypatch.setattr(ops.netutil, "send_all", lambda *a, **k: None,
                            raising=False)

        result = ops.flash_stream(0x1000, 8192, port=0, chunk=4096)

        assert result["ok"] is False
        assert result["programmed"] == 4096 and result["bytes"] == 4096
        assert result["erase_start"] == 0x1000 and result["erase_len"] == 8192
        assert result["erase_complete"] is True
        assert result["state"]["halted"] is True and result["state"]["swd"] == "ok"
        assert any("flm_end ok=0" in ln for ln in result["state"]["log"])
        assert cm.reset_halt_called is True
        assert cm.is_halted() is True     # not resumed into a half-written image


@pytest.mark.parametrize("verify,fail", [(True, False), (True, True), (False, False)])
def test_stream_region_verification_precedes_status_and_restore(monkeypatch, verify, fail):
    import socket

    events = []
    cm = _FakeCM()
    _patch_session(monkeypatch, cm=cm)
    monkeypatch.setattr(ops, "_flm_algo", {"name": "stub"})
    monkeypatch.setattr(ops, "_flm_begin", lambda fl: events.append("begin"))
    monkeypatch.setattr(ops, "_flm_erase_range", lambda *args: events.append("erase"))
    class Server:
        def setsockopt(self, *args): pass
        def bind(self, *args): pass
        def listen(self, *args): pass
        def close(self): pass
    monkeypatch.setattr(socket, "socket", lambda *args: Server())
    client = types.SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(ops.netutil, "accept", lambda *args: (client, None), raising=False)
    monkeypatch.setattr(ops.netutil, "recv_into", lambda cl, buf: len(buf), raising=False)
    monkeypatch.setattr(ops.netutil, "send_all",
                        lambda cl, data, **kw: events.append(data), raising=False)
    fl = types.SimpleNamespace(page_size=64, written=4)
    fl.program = lambda *args, **kw: events.append(("program", kw["verify"]))
    def verify_crc(*args):
        events.append(("crc", args))
        if fail:
            raise RuntimeError("CRC mismatch")
        return args[2]
    fl.verify_crc = verify_crc
    monkeypatch.setattr(ops, "_require_flm", lambda: fl)
    original_finish = ops._flm_finish
    def finish(*args):
        events.append("finish")
        return original_finish(*args)
    monkeypatch.setattr(ops, "_flm_finish", finish)

    region = (0x1000, 65540, 123)
    result = ops.flash_stream(0x11000, 4, port=0, verify=verify, verify_region=region)
    assert result["programmed"] == 4 and result["erase_complete"]
    assert result["ok"] is not fail
    assert ("program", verify) in events
    if verify:
        assert events.index(("crc", region)) < events.index(b"\x00" if fail else b"\x01")
        if fail:
            assert "CRC mismatch" in result["err"]
            assert result["state"]["halted"]
            assert cm.is_halted()
        else:
            assert result["verify_crc"] == 123
    else:
        assert not any(isinstance(e, tuple) and e[0] == "crc" for e in events)
        assert "verify_crc" not in result
    assert events.index(b"\x00" if fail else b"\x01") < events.index("finish")


@pytest.mark.parametrize("erase_fails", [False, True])
def test_flm_erase_range_preserves_primary_error(erase_fails, monkeypatch):
    events = []
    monkeypatch.setattr(ops.diaglog, "log",
                        lambda event, **fields: events.append((event, fields)))
    def erase(addr, length):
        if erase_fails:
            raise ValueError("erase failed")
    def uninit(fnc):
        raise RuntimeError("uninit failed")
    fl = types.SimpleNamespace(init=lambda fnc: None, erase_range=erase, uninit=uninit)
    with pytest.raises(ValueError if erase_fails else RuntimeError,
                       match="erase failed" if erase_fails else "uninit failed"):
        ops._flm_erase_range(fl, 0x1000, 4)
    if erase_fails:
        assert events == [("uninit_err", {"fnc": 1, "err": "uninit_failed"})]


@pytest.mark.parametrize("retry_fails", [False, True])
def test_flm_restore_reconnects_once_after_link_failure(retry_fails):
    events = []
    def reconnect(timeout_ms):
        events.append(("reconnect", timeout_ms))
    def sysreset():
        events.append("reset")
        if events.count("reset") == 1 or retry_fails:
            raise ops.swd_dap.TransferError("reset link lost")
    cm = types.SimpleNamespace(ap=types.SimpleNamespace(reconnect=reconnect),
                               sysreset=sysreset,
                               resume=lambda: events.append("resume"))
    if retry_fails:
        with pytest.raises(ops.swd_dap.TransferError, match="reset link lost"):
            ops._flm_restore(cm)
        assert events == ["reset", ("reconnect", ops._RESYNC_MS), "reset"]
    else:
        ops._flm_restore(cm)
        assert events == ["reset", ("reconnect", ops._RESYNC_MS), "reset", "resume"]


class TestSwdGuard:
    """The phase-7 re-entrancy guard (conflict-legibility.md item 5): a plain
    mutex on holders "swd" for genuinely concurrent entry, plus a short sticky
    window (ops.STICKY_S) that keeps refusing a DIFFERENT caller for a few
    seconds after the previous caller's last guarded call - closing the gap a
    one-shot pod_exec sequence opens between calls, where each call releases
    the REPL slot and would otherwise let a second caller's sequence interleave
    before the first sequence's next call runs.
    """

    def test_no_caller_is_never_gated(self, fake_clock):
        # A human at the REPL, or ops.* called directly with no client
        # wrapper: deliberate god-mode: never gated (Non-goals).
        ops._guard_enter(None, "reset")
        ops._guard_enter(None, "reset")           # a second one still no-ops
        assert ops.holders.who("swd") == {}

    def test_first_caller_claims_and_releases_on_exit(self, fake_clock):
        ops._guard_enter("agent-a", "reset")
        assert ops.holders.who("swd")["swd"]["caller"] == "agent-a"
        ops._guard_exit("agent-a")
        assert ops.holders.who("swd") == {}

    def test_concurrent_entry_by_a_different_caller_is_refused(self, fake_clock):
        # Held right now, never exited: the plain-mutex half of the guard, not
        # the sticky one - refused with no regard for elapsed time.
        ops._guard_enter("agent-a", "reset")
        with pytest.raises(ops.SwdBusy, match="held by agent-a"):
            ops._guard_enter("agent-b", "reset")

    def test_a_different_caller_right_after_exit_is_still_refused(self, fake_clock):
        ops._guard_enter("agent-a", "reset")
        ops._guard_exit("agent-a")
        with pytest.raises(ops.SwdBusy, match="used by agent-a .*lease released") as exc:
            ops._guard_enter("agent-b", "flash_file")
        assert "held by" not in str(exc.value)
        assert exc.value.holder["caller"] == "agent-a"

    def test_the_same_caller_reconnecting_is_refreshed_not_refused(self, fake_clock):
        ops._guard_enter("agent-a", "reset")
        ops._guard_exit("agent-a")
        fake_clock.ms += 1000                     # next call of the same sequence
        ops._guard_enter("agent-a", "flash_file")
        assert ops.holders.who("swd")["swd"]["caller"] == "agent-a"

    def test_a_different_caller_is_admitted_once_the_sticky_window_elapses(self, fake_clock):
        ops._guard_enter("agent-a", "reset")
        ops._guard_exit("agent-a")
        fake_clock.ms += (ops.STICKY_S + 1) * 1000
        ops._guard_enter("agent-b", "reset")      # does not raise
        assert ops.holders.who("swd")["swd"]["caller"] == "agent-b"

    def test_guard_exit_releases_the_mutex_even_when_the_call_raises(self, fake_clock):
        @ops._guarded("dummy")
        def _op(caller=None):
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            _op(caller="agent-a")
        assert ops.holders.who("swd") == {}       # mutex released
        # but the sticky window still remembers agent-a was just here
        with pytest.raises(ops.SwdBusy, match="agent-a"):
            ops._guard_enter("agent-b", "reset")

    def test_a_guarded_ops_function_releases_on_its_normal_exit_path(
            self, monkeypatch, fake_clock):
        _patch_session(monkeypatch, cm=_FakeCM(halted=False))
        r = ops.halt(caller="agent-a")
        assert r["ok"] is True
        assert ops.holders.who("swd") == {}

    def test_a_guarded_ops_function_raises_swdbusy_for_a_different_caller(
            self, monkeypatch, fake_clock):
        _patch_session(monkeypatch, cm=_FakeCM(halted=False))
        ops.halt(caller="agent-a")
        with pytest.raises(ops.SwdBusy, match="agent-a"):
            ops.halt(caller="agent-b")

    def test_a_guarded_ops_function_still_works_with_no_caller_at_all(
            self, monkeypatch, fake_clock):
        # Existing callers (direct REPL use, and every test above this class)
        # never pass caller=; the decorator must not change that contract.
        _patch_session(monkeypatch, cm=_FakeCM(halted=False))
        assert ops.halt()["ok"] is True


class TestFlmFailureFinish:
    """_flm_finish runs on every exit of an FLM entry point: a setup failure is a
    result, and an interrupt after flash was touched halts instead of resuming."""

    @pytest.fixture(autouse=True)
    def _clock(self, monkeypatch):
        monkeypatch.setattr(ops, "time", types.SimpleNamespace(
            ticks_ms=lambda: 0, ticks_diff=lambda a, b: 0))
        monkeypatch.setattr(ops, "_flm_algo", {"name": "stub"})

    def test_erase_all_reports_dead_swd_as_a_result(self, monkeypatch):
        cm = _FakeCM()

        def _dead():
            raise RuntimeError("read_dp 0x0: ack=7")
        cm.reset_and_halt = _dead
        cm.sysreset = _dead
        _patch_session(monkeypatch, cm=cm)
        fl = types.SimpleNamespace(cm=cm, reload=lambda: None,
                                   erase_all=lambda: None)
        monkeypatch.setattr(ops, "_require_flm", lambda: fl)

        result = ops.erase_all()

        assert result["ok"] is False
        assert "ack=7" in result["err"]
        assert "ack=7" in result["state"]["swd"]

    def test_flash_stream_interrupt_halts_instead_of_resuming(self, monkeypatch):
        cm = _FakeCM()
        _patch_session(monkeypatch, cm=cm)
        fl = types.SimpleNamespace(cm=cm, page_size=64, written=0, reload=lambda: None,
                                   program=lambda *a, **k: None)
        monkeypatch.setattr(ops, "_require_flm", lambda: fl)
        monkeypatch.setattr(ops, "_flm_erase_range", lambda f, a, n: None)
        monkeypatch.setattr(
            ops.netutil, "accept",
            lambda srv, timeout: (types.SimpleNamespace(close=lambda: None), None),
            raising=False)

        def _ctrl_c(cl, buf):
            raise KeyboardInterrupt
        monkeypatch.setattr(ops.netutil, "recv_into", _ctrl_c, raising=False)
        monkeypatch.setattr(ops.netutil, "send_all", lambda *a, **k: None,
                            raising=False)

        with pytest.raises(KeyboardInterrupt):
            ops.flash_stream(0x1000, 8, port=0)

        assert cm.is_halted() is True
        assert cm.sysreset_called is False

    def test_flash_file_rejected_input_leaves_core_running(
            self, monkeypatch, tmp_path):
        cm = _patch_session(monkeypatch, cm=_FakeCM())
        img = tmp_path / "img.bin"
        img.write_bytes(b"\x00" * 16)
        monkeypatch.setattr(ops, "_require_flm", lambda: types.SimpleNamespace())

        def _bad(fl, addr, f, verify):
            raise ValueError("program addr not word-aligned")
        monkeypatch.setattr(ops, "_flm_program_file", _bad)

        with pytest.raises(ValueError):
            ops.flash_file(0x1001, str(img))

        assert cm.reset_halt_called is False
        assert cm.sysreset_called is True      # DUT restarted, not left halted


class TestConnectAfterNrst:
    """_halt_under_nrst pulses nRST, releases it, then races the connect and halt."""

    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch):
        clock = [0]

        def ticks():
            clock[0] += 1
            return clock[0]

        monkeypatch.setattr(ops, "time", types.SimpleNamespace(
            ticks_ms=ticks, ticks_diff=lambda a, b: a - b,
            sleep_ms=lambda n: None))
        for name, val in (("DHCSR", 0xE000EDF0), ("DBGKEY", 0xA05F << 16),
                          ("DEMCR", 0xE000EDFC), ("DEMCR_TRCENA", 1 << 24),
                          ("C_DEBUGEN", 1), ("C_HALT", 2), ("S_HALT", 1 << 17),
                          ("TransferError", type("TransferError", (Exception,), {}))):
            monkeypatch.setattr(ops.swd_dap, name, val, raising=False)
        monkeypatch.setattr(ops.swd_dap, "LinkError", ops.swd_dap.TransferError,
                            raising=False)
        self.events = ev = []
        self.nrst_level = 1          # nRST level read after an attempt
        nrst = types.ModuleType("annealage_pod.debug.nrst")
        nrst.PULSE_MS = 50
        nrst.assert_reset = lambda: ev.append("low")
        nrst.release_now = lambda: ev.append("release")
        nrst.levels = lambda: {"nrst": self.nrst_level, "swdio": 1, "swclk": 1}
        monkeypatch.setitem(sys.modules, "annealage_pod.debug.nrst", nrst)
        monkeypatch.setattr(ops, "_held_at_reset", False)

    def _dp_ap(self, dead_connects, halts=True, demcr_fails=0):
        ev = self.events
        err = ops.swd_dap.TransferError
        left = [demcr_fails]

        class DP:
            n = 0

            def connect(self):
                DP.n += 1
                if DP.n <= dead_connects:
                    raise err("read_dp 0x0: ack=7")
                ev.append("connect")

        class AP:
            def invalidate_csw(self):
                ev.append("invalidate")

            def write32(self, a, v):
                if a == 0xE000EDFC and left[0] > 0:
                    left[0] -= 1
                    raise err("write_ap 0xc: ack=7")
                ev.append(("w", a, v))

            def read32(self, a):
                return (1 << 17) if halts else 0

        return DP(), AP()

    def test_connect_is_attempted_only_after_release_and_retried_until_it_answers(self):
        dp, ap = self._dp_ap(5)
        ops._halt_under_nrst(dp, ap)
        assert self.events[:2] == ["low", "release"]
        assert self.events.index("release") < self.events.index("connect")
        assert any(e[0] == "w" and e[1] == 0xE000EDF0
                   for e in self.events if isinstance(e, tuple))

    def test_raises_the_link_error_when_the_port_never_answers(self):
        dp, ap = self._dp_ap(10 ** 9)
        with pytest.raises(ops.swd_dap.TransferError):
            ops._halt_under_nrst(dp, ap)

    def test_gives_up_after_one_pulse_when_nrst_does_not_come_back_up(self):
        # Not wired, no DUT pull-up, or the DUT holds its own reset: more
        # pulses cannot help.
        self.nrst_level = 0
        dp, ap = self._dp_ap(10 ** 9)
        with pytest.raises(ops.swd_dap.TransferError):
            ops._halt_under_nrst(dp, ap)
        assert self.events.count("low") == 1

    def test_a_flap_on_the_write_after_the_halt_does_not_lose_the_halt(self):
        dp, ap = self._dp_ap(0, demcr_fails=1)
        ops._halt_under_nrst(dp, ap)       # does not raise
        assert self.events.count("low") == 1

    @pytest.mark.parametrize("still_halted", [True, False])
    def test_flash_setup_resets_again_only_if_the_core_left_the_nrst_halt(
            self, still_halted):
        # After the race the core is halted just after a reset, so the flash
        # setup must not reset it a second time (a part that clears its debug
        # state on reset would lose the halt). A watchdog reset while the
        # caller waited on the host leaves the core running: reset it then.
        dp, ap = self._dp_ap(0)
        ops._halt_under_nrst(dp, ap)
        cm = _FakeCM(halted=still_halted)
        ops._flm_begin(types.SimpleNamespace(cm=cm, ap=ap, reload=lambda: None))
        assert cm.reset_halt_called is (not still_halted)
        assert cm.is_halted() is True


class TestResetHaltReport:
    @pytest.mark.parametrize("caught, halt", [(True, "vector"),
                                              (False, "in_place")])
    def test_reset_halt_mode_reports_how_the_core_was_halted(
            self, monkeypatch, caught, halt):
        _patch_session(monkeypatch, cm=_FakeCM(caught=caught))
        monkeypatch.setattr(ops, "_held_at_reset", False)
        assert ops.reset(mode="halt") == {"ok": True, "mode": "halt", "halt": halt}

    def test_gdb_serve_reports_how_it_halted_the_core(self, monkeypatch):
        _patch_session(monkeypatch, cm=_FakeCM(caught=False))
        monkeypatch.setattr(ops, "_held_at_reset", False)
        monkeypatch.setattr(dbgsrv, "serve", lambda *a, **k: None)
        r = ops.gdb_serve(reset_halt=True)
        assert r["ok"] is True and r["halt"] == "in_place"
        assert ops.gdb_serve(reset_halt=False)["halt"] is None


class TestResetHoldMs:
    @pytest.fixture(autouse=True)
    def _nrst(self, monkeypatch):
        self.holds = holds = []
        nrst = types.ModuleType("annealage_pod.debug.nrst")
        nrst.PULSE_MS = 50
        nrst.pulse = lambda ms: holds.append(ms) or 1
        nrst.levels = lambda: {"nrst": 1, "swdio": 1, "swclk": 1}
        monkeypatch.setitem(sys.modules, "annealage_pod.debug.nrst", nrst)

    def test_default_hold_is_the_pulse_width(self):
        assert ops.reset(mode="nrst")["level"] == 1
        assert self.holds == [50]

    def test_an_explicit_hold_is_used(self):
        ops.reset(mode="nrst", hold_ms=200)
        assert self.holds == [200]

    @pytest.mark.parametrize("bad", [0, -1, ops.MAX_HOLD_MS + 1, 1.5, "50", True])
    def test_a_bad_hold_is_rejected_before_touching_the_line(self, bad):
        with pytest.raises(ValueError, match="hold_ms"):
            ops.reset(mode="nrst", hold_ms=bad)
        assert self.holds == []

    def test_a_hold_with_another_mode_is_rejected(self):
        with pytest.raises(ValueError, match="hold_ms"):
            ops.reset(mode="sysreset", hold_ms=50)

