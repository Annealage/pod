# High-level on-pod debug operations: the entry points the host `pod` tool drives
# over the REPL (USB-CDC in development, the Wi-Fi socket REPL in deployment).
#
# A single DebugPort / MEM-AP / flasher is created lazily and held in module
# globals for the VM lifetime, so repeated host commands reuse it instead of
# re-creating PIO state machines (re-creating leaks PIO instruction memory under
# a persistent REPL). Flashing reads its image from a pod-side file in bounded
# chunks, so the whole image is never held in pod RAM; the host transfers the
# image with a normal file copy and never streams target contents back unless it
# asks for an explicit dump.
#
# Every entry point that touches the shared _dp/_ap/_cm session is wrapped in
# the @_guarded re-entrancy guard (see below): interleaved transactions from
# two callers do not fail on their own, they return wrong data, so this is the
# one place legibility and guarding are the same mechanism.

import struct
import time

from . import swd_dap, swd_pio, netutil, dbgsrv
from .. import _rp2_pinmap, holders, diaglog

_dp = None
_ap = None
_cm = None
_fpb = None
_dwt = None
_flm = None
_flm_algo = None
_flm_stage = None

# Initial err of an FLM entry point. Still set when the body is left by an
# exception that is not caught (Ctrl-C), so _flm_finish treats it as a failure.
_INTERRUPTED = "interrupted"


class SwdBusy(Exception):
    """Raised by the @_guarded entry-point wrapper: another caller holds the
    shared SWD session, or held it too recently for the sticky window (below)
    to have expired. Uncaught, this propagates through the REPL exec as a
    plain traceback that client._classify_exec_failure recognises and turns
    into a busy PodExecError instead of a raw exception dump."""

    def __init__(self, holder, sticky=False):
        self.holder = holder
        who = holder.get("caller", "unknown")
        age = holder.get("since_s")
        if sticky:
            # The lease is already released; only the sticky window refuses.
            msg = ("annealage-pod: SWD BUSY - used by %s %ds ago, lease "
                   "released; retry in %ds"
                   % (who, age, max(1, STICKY_S - age)))
        else:
            msg = ("annealage-pod: SWD BUSY - held by %s%s"
                   % (who, (" %ds ago" % age) if age is not None else ""))
        super().__init__(msg)


# How long a caller's SWD use keeps a DIFFERENT caller out after the call that
# claimed it has already returned and released the mutex below. Closes the gap
# a one-shot pod_exec sequence opens: the REPL is single-holder, so two calls
# of the SAME sequence are already serialised, but each call releases the REPL
# slot on return, and without this a second caller's sequence is free to
# interleave in the gap before the first sequence's next call. Seconds, not
# minutes: enough for the same caller's next round trip, not long enough to
# lock an idle pod against everyone else (conflict-legibility.md item 5).
STICKY_S = 5

# (caller, since_ms, op) of the last guarded call, regardless of any
# _guard_exit since - the sticky window above. Private to this guard rather
# than a holders.py primitive: holders.py's one invariant is that nothing it
# tracks outlives an explicit drop(), and "swd" is the only resource that
# wants a retained-past-drop record, so that state lives here instead of
# generalising a TTL-adjacent mechanism onto repl/usbip too.
_last = None


def _guard_enter(caller, op):
    global _last
    if caller is None:
        # No caller means a human at the REPL, or ops.* called directly with
        # no client wrapper: deliberate god-mode, never gated (Non-goals).
        return
    held = holders.held("swd")
    if held and held["caller"] != caller:
        raise SwdBusy(held)
    if _last is not None:
        last_caller, last_ms, _op = _last
        if last_caller != caller and holders.age_s(last_ms) < STICKY_S:
            raise SwdBusy({"caller": last_caller, "since_s": holders.age_s(last_ms)},
                          sticky=True)
    holders.note("swd", caller, op)
    _last = (caller, holders.now_ms(), op)


def _guard_exit(caller):
    if caller is not None:
        holders.drop("swd")


def _guarded(op):
    """Wrap an ops entry point with the SWD re-entrancy guard.

    `caller`, if passed as a keyword, never reaches the wrapped function: it
    is consumed here so every guarded function's own signature stays exactly
    what the host command set already documents.
    """
    def decorate(fn):
        def wrapped(*args, **kwargs):
            caller = kwargs.pop("caller", None)
            _guard_enter(caller, op)
            try:
                return fn(*args, **kwargs)
            finally:
                _guard_exit(caller)
        return wrapped
    return decorate


# The pod carries no flash algorithm of its own: the host extracts one from the
# target's CMSIS Device Family Pack and installs it with set_flm_algo().
# flm.FLMFlasher then runs that standard CMSIS algorithm (Init / EraseSector /
# EraseChip / ProgramPage) on the target's own core, so this generalises to any
# chip with a pack rather than needing a per-family driver.
def stage_flm_blob(b64=None):
    # Accumulate an algorithm image in pod RAM across REPL round-trips. Vendor
    # algorithms run to tens of KB, and a single exec carrying all of it would
    # have to hold the source text, the decoded bytes and the compiled code at
    # once; chunking keeps the peak down. Call with no argument to start a new
    # image, then once per base64 chunk. Returns the running byte count so the
    # host can check the transfer before installing.
    global _flm_stage
    if b64 is None:
        _flm_stage = bytearray()
    else:
        import binascii
        if _flm_stage is None:
            _flm_stage = bytearray()
        _flm_stage.extend(binascii.a2b_base64(b64))
    return len(_flm_stage)


def set_flm_algo(algo):
    # Install the host-supplied CMSIS flash algorithm for subsequent flash/erase
    # operations, replacing any previous one. The algorithm stays installed for
    # the VM lifetime (one DUT per pod), so the host ships it once per target
    # rather than per flash. See flm.FLMFlasher for the dict's keys; its
    # "instructions" image may be bytes, a base64 string, or omitted to take
    # whatever stage_flm_blob() accumulated.
    global _flm, _flm_algo, _flm_stage
    image = algo.get("instructions")
    if image is None:
        if not _flm_stage:
            raise ValueError(
                "no algorithm image: stage one with stage_flm_blob() or pass "
                "it as 'instructions'")
        algo["instructions"] = bytes(_flm_stage)
    elif isinstance(image, str):
        import binascii
        algo["instructions"] = binascii.a2b_base64(image)
    _flm_stage = None    # release the staging buffer
    _flm = None          # drop any flasher cached over the previous algorithm
    _flm_algo = algo
    return flm_algo_info()


def flm_algo_info():
    # Summarise the installed algorithm without echoing the blob back to the host.
    if _flm_algo is None:
        return {"installed": False}
    a = _flm_algo
    return {
        "installed": True,
        "name": a.get("name"),
        "algorithm": a.get("algorithm"),
        "blob_bytes": len(a["instructions"]),
        "load_address": a["load_address"],
        "flash_base": a["flash_base"],
        "flash_size": a["flash_size"],
        "page_size": a["page_size"],
        "page_buffer": a.get("page_buffer"),
        "timeout_prog_ms": a.get("timeout_prog_ms"),
        "timeout_erase_ms": a.get("timeout_erase_ms"),
        "sectors": a.get("sectors"),
        "erase_all": "pc_eraseAll" in a,
    }


# Debug-port retry budget in _ensure. A flash or erase entry point that has to
# fall back to the nRST race adds up to _NRST_ATTEMPTS * (nrst.PULSE_MS +
# _RACE_MS) on top of it, so a dead target costs at most about 6.2 s before the
# call returns. flash_stream does not listen until _ensure returns, so a host
# connecting to it must wait at least that long.
_RESYNC_MS = 3000       # how long to retry a silent debug port before failing

# How the core came to be halted by a reset-and-halt (see _reset_halt).
_HALT_VECTOR = "vector"       # reset vector catch fired: halted at the first instruction
_HALT_NRST = "nrst_race"      # caught by the nRST race: halted just after a reset
_HALT_IN_PLACE = "in_place"   # vector catch missed: halted wherever the core was

# Set when _halt_under_nrst left the core halted just after a reset; the next
# _reset_halt then has nothing to do (a second reset could lose the halt on
# parts that clear their debug state on reset).
_held_at_reset = False

_RACE_MS = 1000         # per-attempt window for catching the DUT after nRST release
_NRST_ATTEMPTS = 3

# Longest nRST hold reset(mode="nrst", hold_ms=...) accepts, in ms.
MAX_HOLD_MS = 5000


def _halt_under_nrst(dp, ap):
    # Reset-then-race halt for a DUT whose debug port does not answer while it
    # runs (a bad or half-written image that resets or reconfigures the debug
    # pins). Some parts (a POR-style reset input) hold the whole debug logic in
    # reset while nRST is low and clear any halt request on release, so nothing
    # can be armed under reset. Pulse nRST, release it, then retry the connect
    # in a tight loop from the release instant and write the halt request as
    # soon as the port answers, before the image can disturb the pins. No
    # sleeping inside the loop: the window is tens of ms. A failed connect
    # logs one short diag record.
    #
    # If nRST is still low after an attempt, the line did not come back up (not
    # wired, no pull-up on the DUT, or the DUT holds its own reset): another
    # pulse cannot help, so the remaining attempts are skipped.
    global _held_at_reset
    from . import nrst
    halt = swd_dap.DBGKEY | swd_dap.C_DEBUGEN | swd_dap.C_HALT
    last = None
    for attempt in range(_NRST_ATTEMPTS):
        nrst.assert_reset()
        time.sleep_ms(nrst.PULSE_MS)
        nrst.release_now()
        t0 = time.ticks_ms()
        fails = 0
        dhcsr = 0
        halted = False
        while time.ticks_diff(time.ticks_ms(), t0) < _RACE_MS:
            try:
                dp.connect()
                ap.invalidate_csw()
                ap.write32(swd_dap.DHCSR, halt)
                dhcsr = ap.read32(swd_dap.DHCSR)
                if dhcsr & swd_dap.S_HALT:
                    ap.write32(swd_dap.DEMCR, swd_dap.DEMCR_TRCENA)
                    halted = True
                    break
            except swd_dap.LinkError as e:
                last = e
                fails += 1
        if halted:
            diaglog.log("nrst_halt", n=attempt, fails=fails,
                        dhcsr=diaglog.h(dhcsr))
            _held_at_reset = True
            return
        diaglog.log("nrst_no_halt", n=attempt, fails=fails,
                    err=str(last).replace(" ", "_"))
        if not nrst.levels()["nrst"]:
            diaglog.log("nrst_stuck_low", n=attempt)
            break
    raise last if last is not None else swd_dap.TransferError(
        "connect after nRST reset failed")


def _reset_halt(cm):
    # Reset the core and leave it halted. Returns how it was halted (the
    # _HALT_* values): only _HALT_VECTOR and _HALT_NRST mean the core is at the
    # start of the boot; _HALT_IN_PLACE means the part ignored the vector catch
    # and the core was halted past reset.
    global _held_at_reset
    if _held_at_reset:
        # _halt_under_nrst already reset and halted the core. The flag is only
        # trusted while the core is still halted: the DUT can have been reset
        # again since (a watchdog while the caller waited on the host).
        _held_at_reset = False
        if cm.is_halted():
            return _HALT_NRST
    return _HALT_VECTOR if cm.reset_and_halt() else _HALT_IN_PLACE


def _ensure(clkdiv=swd_pio.DEFAULT_CLKDIV, under_reset=False):
    global _dp, _ap, _cm, _fpb, _dwt, _flm, _held_at_reset
    _held_at_reset = False
    if _dp is not None and _dp.swd.clkdiv != clkdiv:
        # A prior call built the SWD stack at a different clock. A running PIO
        # state machine's divisor can't be retuned in place, so drop the whole
        # cached stack and rebuild below at the requested clkdiv - otherwise the
        # clkdiv argument would be silently ignored on a warm stack. The DUT's
        # halt / breakpoint / watchpoint state lives in the target's debug
        # hardware (DHCSR / FPB / DWT), not in these Python objects, so it
        # survives the rebuild; unlike close() we deliberately do NOT resume the
        # core here. Release only the SWD PIO program (the arbiter claim is
        # re-taken idempotently below).
        try:
            _dp.swd.release()
        except Exception:
            pass
        _dp = _ap = _cm = _fpb = _dwt = _flm = None
    if _dp is None:
        from . import pio_arbiter
        pio_arbiter.claim("swd", 1, 0)   # PIO1 sm0 (PIO2 = CYW43; PIO0 = SPI/LA)
        _dp = swd_dap.DebugPort(swdio=_rp2_pinmap.SWD_SWDIO,
                                swclk=_rp2_pinmap.SWD_SWCLK, sm_id=4, clkdiv=clkdiv)
        _ap = swd_dap.MEMAP(_dp)
        _cm = swd_dap.CortexM(_ap)
        _fpb = swd_dap.FPB(_ap)
        _dwt = swd_dap.DWT(_ap)
    # The port can be silent for a short time after a flash algorithm's UnInit
    # (ack=7); retry the connect through a line re-sync before giving up.
    t0 = None
    while True:
        try:
            _dp.connect()
            break
        except swd_dap.LinkError:
            if t0 is None:
                t0 = time.ticks_ms()
            elif time.ticks_diff(time.ticks_ms(), t0) > _RESYNC_MS:
                if not under_reset:
                    raise
                _halt_under_nrst(_dp, _ap)
                break
            time.sleep_ms(20)
    # The AP may have been reset since the last call (a DUT reset, or a port
    # that went silent), so its CSW is not what the cache says.
    _ap.invalidate_csw()
    return _dp, _ap, _cm


def _check_flm_installed():
    # Entry points call this before _ensure(under_reset=True), which can pulse
    # nRST and halt the DUT: with nothing installed to run, that would leave the
    # DUT halted with no operation to resume it.
    if _flm_algo is None:
        raise ValueError(
            "no CMSIS flash algorithm installed; call set_flm_algo() first "
            "(the host extracts one from the target's CMSIS pack)")


def _require_flm():
    # Return the cached FLM flasher, lazily building it over the algorithm
    # set_flm_algo() installed. FLMFlasher wraps the same MEM-AP / CortexM
    # _ensure built, so repeated flashes reuse the loaded algorithm session.
    # _ensure must have run first.
    global _flm
    _check_flm_installed()
    if _flm is None:
        from . import flm
        _flm = flm.FLMFlasher(_ap, _cm, _flm_algo)
    return _flm


def _flm_begin(flm_fl):
    # Reset-and-halt the core, then upload the algorithm into target SRAM. The
    # CMSIS Init entry point expects a core fresh out of reset: halting a running
    # application mid-flight leaves its peripherals live (watchdogs, clocks, DMA)
    # and the algorithm can be reset or starved under it. The reset vector catch
    # stops the core before the application's first instruction. The algorithm is
    # reloaded because the reset and any earlier resume let the DUT run its own
    # firmware over the load region.
    try:
        _reset_halt(flm_fl.cm)
    except swd_dap.LinkError as e:
        # The previous algorithm's UnInit can leave the debug port silent for a
        # short time (ack=7); re-sync the line and try once more.
        diaglog.log("begin_relink", err=str(e).replace(" ", "_"))
        try:
            flm_fl.ap.reconnect(timeout_ms=_RESYNC_MS)
            _reset_halt(flm_fl.cm)
        except swd_dap.LinkError as e2:
            # Still silent (the DUT is in reset or its AHB-AP is stuck): reset
            # it over nRST and halt it as it comes up.
            diaglog.log("begin_nrst", err=str(e2).replace(" ", "_"))
            _halt_under_nrst(flm_fl.ap.dp, flm_fl.ap)
            _reset_halt(flm_fl.cm)
    # Reading DHCSR clears the reset-status bit the catch left set, so a later
    # algorithm call reports only resets that happen during it.
    diaglog.log("flm_begin", dhcsr=diaglog.h(flm_fl.cm.read_dhcsr()))
    flm_fl.reload()


def _flm_erase_range(flm_fl, addr, length):
    # Erase the sectors covering [addr, addr+length) inside one Init(erase)/UnInit
    # bracket, so flash_file / flash_stream erase once up front and then program
    # with erase=False rather than re-erasing per page. Sector stepping comes
    # from the algorithm's CMSIS sector map (FLMFlasher.erase_range), not from
    # page_size.
    flm_fl.init(1)                                 # operation 1 = erase
    try:
        flm_fl.erase_range(addr, length)
    except BaseException:
        from .flm import _uninit_after_error
        _uninit_after_error(flm_fl, 1)
        raise
    flm_fl.uninit(1)


def _flm_restore(cm):
    # An FLM operation ends with the core parked on the algorithm's own BKPT
    # trampoline (LR = load_address|1, see flm.py's calling convention): the
    # halt is the BKPT instruction itself, not a debug C_HALT request, so a
    # plain resume re-traps on it immediately rather than continuing past it.
    # A system reset bypasses PC entirely and restarts the DUT's own firmware,
    # which is also the right outcome after a fresh flash or erase.
    try:
        cm.sysreset()
        cm.resume()
    except swd_dap.LinkError as e:
        # An algorithm's UnInit may briefly drop SWD. Reconnect and repeat the
        # full reset/resume sequence once; a failed retry remains a failure.
        diaglog.log("restore_relink", err=str(e).replace(" ", "_"))
        cm.ap.reconnect(timeout_ms=_RESYNC_MS)
        cm.sysreset()
        cm.resume()


def _flm_finish(cm, err, touched):
    # End an FLM operation. Success, or a failure before any flash was touched:
    # restart the DUT's firmware (_flm_restore). A failure after flash was
    # touched: reset-and-halt and leave the core halted, so a half-written image
    # is not booted and SWD liveness is proven or reported. Returns (err, state);
    # state = {"halted": bool, "swd": "ok" | <error>}. A restore error is
    # reported rather than swallowed.
    state = {"halted": False, "swd": "ok"}
    try:
        if err is not None and touched:
            cm.reset_and_halt()
            state["halted"] = True
        else:
            _flm_restore(cm)
    except Exception as e:  # noqa: BLE001 - return as a result, not a raise
        state["swd"] = repr(e)
        if err is None:
            err = repr(e)
    diaglog.log("flm_end", ok=int(err is None), touched=int(bool(touched)),
                halted=int(state["halted"]), swd=state["swd"].replace(" ", "_"))
    if err is not None:
        # Last events, for a caller that has no log connection open.
        state["log"] = diaglog.tail(20)
    diaglog.drain()
    return err, state


def _flm_program_file(flm_fl, addr, fileobj, verify):
    # Program target flash from an open binary file through the FLM backend,
    # holding only one page in RAM at a time. Erases the covered region once,
    # then programs page by page with erase=False. Returns bytes written.
    if addr % 4:
        raise ValueError("program addr not word-aligned")
    try:
        fileobj.seek(0, 2)
        length = fileobj.tell()
        fileobj.seek(0)
    except (OSError, AttributeError):
        raise ValueError("length required for non-seekable file")
    _flm_begin(flm_fl)
    _flm_erase_range(flm_fl, addr, length)
    page = flm_fl.page_size
    n = 0
    while True:
        buf = fileobj.read(page)
        if not buf:
            break
        flm_fl.program(addr + n, buf, erase=False, verify=verify)
        n += len(buf)
    return n


@_guarded('info')
def info(clkdiv=swd_pio.DEFAULT_CLKDIV):
    dp, ap, cm = _ensure(clkdiv)
    return {
        "dpidr": dp.dpidr,
        "cpuid": cm.cpuid(),
        "part": ap.read32(0x10000100),
        "flash_kb": ap.read32(0x10000110),
        "ram_kb": ap.read32(0x1000010C),
    }


@_guarded('discover')
def discover(clkdiv=swd_pio.DEFAULT_CLKDIV):
    # Identify the connected DUT with architecturally-generic ADIv5/Cortex-M
    # reads only - the DP IDCODE, the MEM-AP IDR, the Cortex-M CPUID, and the
    # debug ROM-table base. No core halt and no family-specific memory probe
    # (unlike info(), whose part/flash/ram reads are nRF52 FICR / RP2350 SYSINFO
    # and only valid per family). The host decodes core/designer/family from
    # these raw ids. Returns {"ok": False, "err": ...} if SWD does not connect.
    try:
        dp, ap, cm = _ensure(clkdiv)
        return {
            "ok": True,
            "dpidr": dp.dpidr,
            "ap_idr": ap.idr(),
            "cpuid": cm.cpuid(),
            "rom_base": ap.read_debug_base(),
        }
    except Exception as e:  # noqa: BLE001 - return as a result, not a raise
        return {"ok": False, "err": repr(e)}


@_guarded('flash_file')
def flash_file(addr, path, clkdiv=swd_pio.DEFAULT_CLKDIV, verify=True):
    # Program target flash from a pod-side file, bounded memory, then resume.
    # Runs the CMSIS algorithm set_flm_algo() installed (_require_flm).
    # FLMFlasher has no file/streaming API: seek to size, erase the whole
    # covered region once (so a multi-page image is not partially erased),
    # then feed the image in page-sized chunks with erase=False so the whole
    # file is never resident in pod RAM (_flm_program_file).
    _check_flm_installed()
    dp, ap, cm = _ensure(clkdiv, under_reset=True)
    fl = _require_flm()
    f = open(path, "rb")
    err = _INTERRUPTED
    touched = True
    n = dt = 0
    try:
        t0 = time.ticks_ms()
        n = _flm_program_file(fl, addr, f, verify)
        dt = time.ticks_diff(time.ticks_ms(), t0)
        err = None
    except ValueError as e:
        touched = False         # rejected before the DUT was touched
        err = repr(e)
        raise
    except Exception as e:  # noqa: BLE001 - re-raised below
        diaglog.exc("flash_file_exc", e)
        err = repr(e)
        raise
    finally:
        f.close()
        # In the finally so a failed or interrupted program never leaves the DUT
        # parked on the algorithm's own breakpoint. A failure after the DUT was
        # touched leaves the core halted after a reset (_flm_finish).
        err, state = _flm_finish(cm, err, touched)
    return {"ok": err is None, "addr": addr, "bytes": n, "ms": dt, "state": state}


@_guarded('flash_stream')
def flash_stream(addr, total_len, port=3333, chunk=4096, clkdiv=swd_pio.DEFAULT_CLKDIV,
                 verify=True, verify_region=None):
    # Flash a DUT image streamed over TCP straight into pod RAM, no filesystem.
    # The image is received into a RAM buffer a chunk at a time and programmed
    # to the DUT over SWD; the whole image is never resident (only one chunk
    # plus the socket receive queue). The Wi-Fi receive and the SWD write
    # overlap naturally: while the CPU programs the current chunk, lwIP fills
    # the next one into the socket receive buffer in the background, so the
    # following recv returns immediately. (An explicit two-buffer split with the
    # SWD write on core 1 was tried; MicroPython threading + PIO from the second
    # core deadlocked, and since Wi-Fi is much faster than SWD the gain was
    # marginal, so this single-buffer-plus-lwIP form is used.)
    import socket

    diaglog.log("flash_stream", addr=diaglog.h(addr), len=total_len, chunk=chunk)
    _check_flm_installed()
    dp, ap, cm = _ensure(clkdiv, under_reset=True)
    fl = _require_flm()
    page = fl.page_size
    err = _INTERRUPTED
    # Flash touched so far: erase range attempted, whether it completed, and
    # bytes programmed. Reported on every result so a failure names the damage.
    prog = {"erase_start": None, "erase_len": 0, "erase_complete": False,
            "programmed": 0}

    # AF_INET6 + "::" = dual-stack (v4+v6) via modlwip's listen() promotion.
    srv = socket.socket(socket.AF_INET6)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    cl = None
    try:
        try:
            srv.bind(("::", port))
            srv.listen(1)
            cl, _ = netutil.accept(srv, 30)   # bounded + Ctrl-C-interruptible
            _flm_begin(fl)

            # erase the covered region once (host is connected; its stream
            # buffers in TCP while we erase)
            start = addr & ~(page - 1)
            span = ((addr & (page - 1)) + total_len + page - 1) & ~(page - 1)
            prog["erase_start"] = start
            prog["erase_len"] = span
            diaglog.log("erase_start", addr=diaglog.h(start), len=span)
            _flm_erase_range(fl, start, span)
            prog["erase_complete"] = True
            diaglog.log("erase_done", addr=diaglog.h(start), len=span)

            buf = bytearray(chunk)
            mv = memoryview(buf)
            a = addr
            left = total_len
            while left > 0:
                n = chunk if left > chunk else left
                got = netutil.recv_into(cl, mv[:n])
                if got == 0:
                    err = "short read"
                    break
                try:
                    fl.program(a, bytes(mv[:got]), erase=False, verify=verify)
                finally:
                    prog["programmed"] += fl.written
                a += got
                left -= got
                diaglog.drain()
            if err == _INTERRUPTED:
                if verify and verify_region is not None:
                    prog["verify_crc"] = fl.verify_crc(*verify_region)
                err = None
        except Exception as e:  # noqa: BLE001 - return as a result, not a raise
            diaglog.exc("flash_stream_exc", e)
            err = repr(e)
        finally:
            if cl is not None:
                try:
                    netutil.send_all(
                        cl, b"\x01" if err is None else b"\x00", timeout_s=5)
                except Exception:
                    pass
                cl.close()
            srv.close()
    finally:
        # An interrupt leaves err at _INTERRUPTED, which _flm_finish treats as a
        # failure; the exception then continues to propagate.
        err, state = _flm_finish(cm, err, prog["erase_start"] is not None)
    prog["ok"] = err is None
    prog["addr"] = addr
    prog["bytes"] = prog["programmed"]
    prog["err"] = err
    prog["state"] = state
    return prog


@_guarded('flash_image_stream')
def flash_image_stream(port=3333, verify=True, flash_ranges=None):
    """Run a sector-safe image transaction, retaining the socket through restore."""
    import socket
    from . import flash_transaction

    _check_flm_installed()
    dp, ap, cm = _ensure(under_reset=True)
    fl = _require_flm()
    progress = {"erased": [], "programmed": 0, "received": 0, "ram": False,
                "ram_modified": False, "ram_halt": None, "cleanup_errors": []}
    err = _INTERRUPTED
    state = {"halted": False, "swd": "ok"}
    cleanup_error = None
    srv = None
    cl = None
    try:
        srv = socket.socket(socket.AF_INET6)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("::", port))
        srv.listen(1)
        cl, _ = netutil.accept(srv, 30)
        _flm_begin(fl)
        flash_transaction.run(cl, fl, ap, cm, flash_ranges, verify, progress)
        if progress["ram"]:
            cm.resume()
        else:
            _flm_restore(cm)
        err = None
        netutil.send_all(cl, b"\x00", timeout_s=5)
    except BaseException as e:
        err = repr(e)
        diaglog.exc("flash_image_stream_exc", e)
        try:
            if (progress["erased"] or progress["ram_modified"] or
                    progress["ram_halt"] == "in_place"):
                cm.halt()
                state["halted"] = True
            else:
                _flm_restore(cm)
        except BaseException as cleanup_exc:
            cleanup_error = repr(cleanup_exc)
            progress["cleanup_errors"].append(cleanup_error)
            state["halted"] = None
            state["swd"] = cleanup_error
        if cl is not None:
            try:
                netutil.send_all(cl, b"\x01", timeout_s=5)
            except Exception:
                pass
    finally:
        if cl is not None:
            cl.close()
        if srv is not None:
            srv.close()
    progress.update({"ok": err is None, "bytes": progress["programmed"],
                     "err": err, "cleanup_error": cleanup_error, "state": state})
    return progress


@_guarded('erase_all')
def erase_all(clkdiv=swd_pio.DEFAULT_CLKDIV):
    # Erase the entire DUT flash, returning timing. Runs the CMSIS
    # FLMFlasher.erase_all() against the algorithm installed by set_flm_algo(),
    # using its EraseChip entry point if it has one and a sector sweep
    # otherwise. _require_flm runs before the try (matching flash_stream):
    # raising there (no algorithm installed) means nothing has touched the DUT
    # yet. Past it, _flm_finish always runs, including on Ctrl-C: it restarts
    # the DUT if the erase never began, and otherwise reset-halts it (see
    # _flm_finish). Setup and erase errors are returned, not raised.
    _check_flm_installed()
    dp, ap, cm = _ensure(clkdiv, under_reset=True)
    fl = _require_flm()
    err = _INTERRUPTED
    touched = False
    t0 = time.ticks_ms()
    try:
        try:
            _flm_begin(fl)
            touched = True
            fl.erase_all()
            err = None
        except Exception as e:  # noqa: BLE001 - return as a result, not a raise
            diaglog.exc("erase_all_exc", e)
            err = repr(e)
    finally:
        err, state = _flm_finish(cm, err, touched)
    dt = time.ticks_diff(time.ticks_ms(), t0)
    return {"ok": err is None, "ms": dt, "err": err, "state": state}


@_guarded('write_mem_stream')
def write_mem_stream(addr, total_len, port=3333, chunk=4096, clkdiv=swd_pio.DEFAULT_CLKDIV,
                     protect=None):
    # Write a raw byte stream received over TCP directly into target memory via
    # the MEM-AP. No erase, no flash involvement. Uses the same dual-stack
    # socket setup and \x01/\x00 status-byte protocol as flash_stream, and the
    # same protect check as write_mem (applied up front against the whole range).
    import socket

    # Protect check against the whole [addr, addr+total_len) range before
    # binding the socket (mirrors write_mem:387-402).
    end = addr + total_len
    if protect:
        for lo, hi in protect:
            if addr < hi and end > lo:
                return {"ok": False, "addr": addr, "bytes": 0,
                        "err": "addr 0x%08x..0x%08x overlaps a write-protected "
                               "range 0x%08x..0x%08x" % (addr, end, lo, hi)}
    elif addr < dbgsrv.FLASH_TOP:
        return {"ok": False, "addr": addr, "bytes": 0,
                "err": "addr 0x%08x is in the code/flash region "
                       "(< 0x%08x, the Cortex-M SRAM base) and is not "
                       "word-writable" % (addr, dbgsrv.FLASH_TOP)}

    dp, ap, cm = _ensure(clkdiv)
    err = None

    # AF_INET6 + "::" = dual-stack (v4+v6) via modlwip's listen() promotion.
    srv = socket.socket(socket.AF_INET6)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    cl = None
    try:
        srv.bind(("::", port))
        srv.listen(1)
        cl, _ = netutil.accept(srv, 30)   # bounded + Ctrl-C-interruptible

        buf = bytearray(chunk)
        mv = memoryview(buf)
        a = addr
        left = total_len
        while left > 0:
            n = chunk if left > chunk else left
            got = netutil.recv_into(cl, mv[:n])
            if got == 0:
                err = "short read"
                break
            dbgsrv._write_mem(ap, a, bytes(mv[:got]))
            a += got
            left -= got
    except Exception as e:  # noqa: BLE001 - return as a result, not a raise
        err = repr(e)
    finally:
        if cl is not None:
            try:
                netutil.send_all(cl, b"\x01" if err is None else b"\x00", timeout_s=5)
            except Exception:
                pass
            cl.close()
        srv.close()
        cm.resume()
    return {"ok": err is None, "addr": addr, "bytes": total_len, "err": err}


@_guarded('dump_stream')
def dump_stream(addr, length, port=3334, clkdiv=swd_pio.DEFAULT_CLKDIV):
    # Explicit read of target memory streamed to the host over TCP, no
    # filesystem (the reverse of flash_stream). Reads the DUT in bounded
    # 256-word blocks and sends each over the socket; nothing is written to the
    # pod FS and nothing is held whole in pod RAM. This is the only path that
    # returns target contents, and only when explicitly invoked.
    import socket
    import struct

    dp, ap, cm = _ensure(clkdiv)
    if not cm.is_halted():
        cm.halt()
    err = None
    # AF_INET6 + "::" = dual-stack (v4+v6) via modlwip's listen() promotion.
    srv = socket.socket(socket.AF_INET6)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    cl = None
    try:
        srv.bind(("::", port))
        srv.listen(1)
        cl, _ = netutil.accept(srv, 30)   # bounded + Ctrl-C-interruptible
        a = addr
        left = length
        while left > 0:
            nwords = 256 if left >= 1024 else (left + 3) // 4
            buf = b"".join(struct.pack("<I", w)
                           for w in ap.read_block32(a, nwords))
            if len(buf) > left:
                buf = buf[:left]
            netutil.send_all(cl, buf)   # EAGAIN-robust: raw sendall aborts under backpressure
            a += len(buf)
            left -= len(buf)
    except Exception as e:  # noqa: BLE001 - return as a result, not a raise
        err = repr(e)
    finally:
        if cl is not None:
            cl.close()
        srv.close()
        cm.resume()
    return {"ok": err is None, "addr": addr, "bytes": length, "err": err}


@_guarded('flash_crc')
def flash_crc(addr, length, clkdiv=swd_pio.DEFAULT_CLKDIV):
    # Standalone CRC32 diagnostic of a DUT region over SWD. Unlike stream
    # verification, this does not configure the target using the flash algorithm.
    # Read in bounded blocks; the host compares the result with its source.
    import binascii
    import struct
    dp, ap, cm = _ensure(clkdiv)
    if not cm.is_halted():
        cm.halt()
    err = None
    crc = 0
    try:
        a = addr
        left = length
        while left > 0:
            nwords = 256 if left >= 1024 else (left + 3) // 4
            buf = b"".join(struct.pack("<I", w)
                           for w in ap.read_block32(a, nwords))
            if len(buf) > left:
                buf = buf[:left]
            crc = binascii.crc32(buf, crc)
            a += len(buf)
            left -= len(buf)
    except Exception as e:  # noqa: BLE001 - return as a result, not a raise
        err = repr(e)
    finally:
        cm.resume()
    return {"ok": err is None, "crc": crc & 0xFFFFFFFF, "addr": addr,
            "length": length, "err": err}


@_guarded('reset')
def reset(mode="sysreset", clkdiv=swd_pio.DEFAULT_CLKDIV, hold_ms=None):
    # "nrst" is handled before _ensure() because it is the reset path of last
    # resort: it drives the dedicated reset wire and must work when SWD does not
    # (unpowered, wedged, or locked target), so it must not require a debug
    # session. "level" reports the line after release - 0 means it did not come
    # back up, i.e. the DUT has no reset pull-up or is holding its own reset.
    # hold_ms (nrst only) is how long the line is held low: a whole number of
    # ms in 1..MAX_HOLD_MS, default nrst.PULSE_MS. Mode "halt" reports under
    # "halt" how the core was halted (the _HALT_* values); "in_place" means the
    # part ignored the reset vector catch and the core was halted past reset.
    if hold_ms is not None:
        if mode != "nrst":
            raise ValueError("hold_ms applies to mode 'nrst' only")
        if (isinstance(hold_ms, bool) or not isinstance(hold_ms, int)
                or not 1 <= hold_ms <= MAX_HOLD_MS):
            raise ValueError(
                "hold_ms must be an integer 1..%d (got %r)" % (MAX_HOLD_MS, hold_ms))
    if mode == "nrst":
        from . import nrst as _nrst

        level = _nrst.pulse(_nrst.PULSE_MS if hold_ms is None else hold_ms)
        return {"ok": True, "mode": mode, "level": level,
                "pins": _nrst.levels()}
    if mode not in ("sysreset", "halt"):
        raise ValueError("ops.reset() unknown mode: {!r}".format(mode))
    dp, ap, cm = _ensure(clkdiv, under_reset=(mode == "halt"))
    if mode == "halt":
        return {"ok": True, "mode": mode, "halt": _reset_halt(cm)}
    cm.sysreset()
    cm.resume()
    return {"ok": True, "mode": mode}


# -- Single-shot register / memory access over the SWD debug interface --------
# The peek/poke surface the host pod tool (and its MCP tools) drive over the
# REPL, distinct from gdb_serve: each call reuses the cached DP/AP/CM session,
# touches the target once, and returns - no TCP server, no gdb session, and (the
# key difference from gdb_serve) it never auto-resumes the core, so a halt holds
# across calls until resume() is called.
#
# Core registers are read/written through the debug DCRSR/DCRDR, which require a
# halted core; these helpers report STATUS-style {"ok": False} rather than
# halting behind the caller's back (mirrors dbgsrv's _require_halted). Memory
# goes over the MEM-AP and works whether the core runs or is halted - a live bus
# access (a read of a location the running core is mutating may be non-coherent;
# halt() first for a coherent snapshot). The aligned/unaligned memory access and
# the flash-region write guard are reused from dbgsrv so there is one
# implementation of each.

@_guarded('halt')
def halt(clkdiv=swd_pio.DEFAULT_CLKDIV):
    # Halt the core where it is and hold it (no auto-resume). Required before a
    # register read/write; also freezes the DUT (incl. its USB) for the duration.
    try:
        dp, ap, cm = _ensure(clkdiv)
        cm.halt()
        return {"ok": True, "halted": True, "dhcsr": cm.read_dhcsr()}
    except Exception as e:  # noqa: BLE001 - return as a result, not a raise
        return {"ok": False, "err": repr(e)}


@_guarded('resume')
def resume(clkdiv=swd_pio.DEFAULT_CLKDIV):
    # Resume a core halted by halt() / reset(mode="halt").
    try:
        dp, ap, cm = _ensure(clkdiv)
        cm.resume()
        return {"ok": True, "halted": False}
    except Exception as e:  # noqa: BLE001 - return as a result, not a raise
        return {"ok": False, "err": repr(e)}


@_guarded('read_reg')
def read_reg(regsel, clkdiv=swd_pio.DEFAULT_CLKDIV):
    # Validate the (cheap) argument before _ensure, which line-resets the DP.
    if regsel < 0 or regsel > dbgsrv.REGSEL_MAX:
        return {"ok": False, "err": "regsel out of range 0..%d" % dbgsrv.REGSEL_MAX}
    try:
        dp, ap, cm = _ensure(clkdiv)
        if not cm.is_halted():
            return {"ok": False, "err": "core is running; halt() it first "
                    "(registers need a halted core)"}
        return {"ok": True, "regsel": regsel, "value": cm.read_core_reg(regsel)}
    except Exception as e:  # noqa: BLE001 - return as a result, not a raise
        return {"ok": False, "err": repr(e)}


@_guarded('write_reg')
def write_reg(regsel, value, clkdiv=swd_pio.DEFAULT_CLKDIV):
    if regsel < 0 or regsel > dbgsrv.REGSEL_MAX:
        return {"ok": False, "err": "regsel out of range 0..%d" % dbgsrv.REGSEL_MAX}
    value &= 0xFFFFFFFF
    try:
        dp, ap, cm = _ensure(clkdiv)
        if not cm.is_halted():
            return {"ok": False, "err": "core is running; halt() it first "
                    "(registers need a halted core)"}
        cm.write_core_reg(regsel, value)
        return {"ok": True, "regsel": regsel, "value": value}
    except Exception as e:  # noqa: BLE001 - return as a result, not a raise
        return {"ok": False, "err": repr(e)}


@_guarded('read_mem')
def read_mem(addr, length, clkdiv=swd_pio.DEFAULT_CLKDIV):
    import binascii
    if length < 0 or length > dbgsrv.MAX_DATA:
        return {"ok": False, "err": "length out of range 0..%d "
                "(use read_dut/dump_stream for bulk)" % dbgsrv.MAX_DATA}
    try:
        dp, ap, cm = _ensure(clkdiv)
        data = dbgsrv._read_mem(ap, addr, length)
        return {"ok": True, "addr": addr, "length": length,
                "hex": binascii.hexlify(data).decode()}
    except Exception as e:  # noqa: BLE001 - return as a result, not a raise
        return {"ok": False, "err": repr(e)}


@_guarded('write_mem')
def write_mem(addr, data_hex, protect=None, clkdiv=swd_pio.DEFAULT_CLKDIV):
    import binascii
    try:
        data = binascii.unhexlify(data_hex)
    except ValueError as e:
        return {"ok": False, "err": "bad hex data: %r" % e}
    if len(data) > dbgsrv.MAX_DATA:
        return {"ok": False, "err": "data exceeds %d bytes" % dbgsrv.MAX_DATA}
    # `protect` is the host's authoritative set of write-protected [lo, hi)
    # ranges (the declared DUT flash geometry + the Cortex-M code-region floor).
    # Without it (a direct REPL caller), fall back to the coarse code-region
    # backstop: everything below the architectural Cortex-M SRAM base is
    # flash/ROM and not word-writable.
    end = addr + len(data)
    if protect:
        for lo, hi in protect:
            if addr < hi and end > lo:
                return {"ok": False, "err": "addr 0x%08x..0x%08x overlaps a "
                        "write-protected range 0x%08x..0x%08x"
                        % (addr, end, lo, hi)}
    elif addr < dbgsrv.FLASH_TOP:
        return {"ok": False, "err": "addr 0x%08x is in the code/flash region "
                "(< 0x%08x, the Cortex-M SRAM base) and is not word-writable"
                % (addr, dbgsrv.FLASH_TOP)}
    try:
        dp, ap, cm = _ensure(clkdiv)
        dbgsrv._write_mem(ap, addr, data)
    except Exception as e:  # noqa: BLE001 - return as a result, not a raise
        return {"ok": False, "err": repr(e)}
    return {"ok": True, "addr": addr, "length": len(data)}


@_guarded('gdb_serve')
def gdb_serve(port=3335, clkdiv=swd_pio.DEFAULT_CLKDIV, reset_halt=True):
    # Bring the DP up ONCE, halt, and hand the live session to the binary debug
    # server (dbgsrv). The dbgsrv loop runs against this session and never calls
    # _ensure/connect again: a per-command _dp.connect() would line-reset the DP
    # mid-session. _ensure's per-call connect() is tolerable only because this
    # entry point calls it exactly once at session start.
    #
    # Blocks for the session, then returns a result dict the host scrapes from
    # the REPL stdout (as flash_stream does).
    #
    # The finally puts the DUT in a defined state on EVERY exit path (clean
    # detach, socket drop, EOF, exception): the FPB comparators and the DWT
    # data watchpoints are unconditionally disabled and cleared and the core is
    # resumed. Without this, an abnormal teardown (gdb killed, Wi-Fi drop) would
    # leave the core halted with live FPB comparators in flash or DWT
    # comparators armed, which a later flash_stream (it never inits the FPB/DWT)
    # would inherit and spuriously trap on. The host 'D' detach still issues its
    # own clear/resume; this is the backstop for the paths 'D' never reaches.
    dp, ap, cm = _ensure(clkdiv)
    # "halt" in the result is how the core was halted by the reset (the _HALT_*
    # values, see _reset_halt), None when reset_halt is off.
    halt = None
    if reset_halt:
        halt = _reset_halt(cm)
    elif not cm.is_halted():
        cm.halt()
    err = None
    try:
        dbgsrv.serve(dp, ap, cm, _fpb, _dwt, port=port)
    except Exception as e:  # noqa: BLE001 - return as a result, not a raise
        err = repr(e)
    finally:
        # Defined post-session DUT state, independent of how the session ended.
        try:
            if _fpb is not None:
                _fpb.disable()
                _fpb.clear_all()
        except Exception:
            pass
        try:
            if _dwt is not None:
                _dwt.disable()
        except Exception:
            pass
        try:
            cm.resume()
        except Exception:
            pass
    return {"ok": err is None, "port": port, "err": err, "halt": halt}


@_guarded('close')
def close():
    # Resume the target, fully release the SWD PIO (so PIO1 is reclaimable, e.g.
    # by the analyser swap), and drop the cached session (next call re-creates it).
    global _dp, _ap, _cm, _fpb, _dwt, _flm
    try:
        if _cm is not None:
            _cm.resume()
    except Exception:
        pass
    try:
        if _dp is not None:
            _dp.swd.release()
    except Exception:
        pass
    try:
        from . import pio_arbiter
        pio_arbiter.release("swd")
    except Exception:
        pass
    _dp = None
    _ap = None
    _cm = None
    _fpb = None
    _dwt = None
    _flm = None
    return {"ok": True}


# -- Logic analyser (Track 2): capture DUT pins on PIO0 -----------------------
# The analyser runs on PIO0 (the free block; SWD is PIO1, CYW43 Wi-Fi is PIO2).
# It must never touch PIO2: building a state machine there while Wi-Fi is live
# corrupts the running CYW43 SM and hard-wedges the chip (the bug that made
# la_stream hang over Wi-Fi).
#
# la_capture / la_stream do NOT close the SWD session: PIO0 (LA) and PIO1 (SWD)
# are independent blocks and coexist (hardware-validated - all three of LA/SWD/
# Wi-Fi held at once, SWD reads unchanged across a capture), so a capture can run
# mid-debug-session without losing halt/breakpoint state. Call close() explicitly
# if you do want to tear the SWD session down (e.g. to free PIO1 or resume the DUT).

_la_last = None   # last capture buffer, kept for in-pod inspection


def la_capture(base_pin, width=1, rate=1000000, depth=8000, trigger=None,
               sm_id=1):
    # Capture into pod RAM and return a summary (the buffer is kept in _la_last
    # rather than shipped over the REPL). Use la_stream for the host path.
    #
    # Default PIO0 sm1 (not sm0): sm0 is the SPI target's default, so the LA and a
    # live SPI target coexist on PIO0 out of the box (per-SM arbiter + per-program
    # teardown). Any PIO0 SM works - the FIFO/DREQ addresses derive from sm_id.
    global _la_last
    from . import logic_analyser, pio_arbiter
    pio_arbiter.claim("la", sm_id // 4, sm_id % 4)
    a = logic_analyser.LogicAnalyser(base_pin, width=width, sm_id=sm_id)
    try:
        r = a.capture(rate, depth, trigger)
    finally:
        a.release()
        pio_arbiter.release("la")
    _la_last = r.pop("buf", None)
    return r


def la_stream(base_pin, width=1, rate=1000000, depth=8000, trigger=None,
              port=3336, sm_id=1, accept_timeout=20):
    # sm_id defaults to PIO0 sm1 so the LA coexists with the SPI target (sm0) on
    # PIO0 by default (see la_capture).
    # Capture and stream the raw packed words to the host over TCP, no pod FS.
    # Wire: a 16-byte little-endian header (words, width, clkdiv, complete) then
    # words*4 bytes of samples. The host computes rate = 150e6 / clkdiv.
    #
    # accept() is bounded by accept_timeout: a blocking lwIP accept cannot be
    # interrupted by Ctrl-C, so without a timeout a host that never connects
    # (wrong IP, Wi-Fi drop) would wedge the REPL until a power-cycle. On
    # timeout the capture is skipped and the call returns an error.
    import socket
    import struct as _struct
    from . import logic_analyser, pio_arbiter
    pio_arbiter.claim("la", sm_id // 4, sm_id % 4)
    a = logic_analyser.LogicAnalyser(base_pin, width=width, sm_id=sm_id)
    err = None
    r = None
    # AF_INET6 + "::" = dual-stack (v4+v6) via modlwip's listen() promotion.
    srv = socket.socket(socket.AF_INET6)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    cl = None
    try:
        srv.bind(("::", port))
        srv.listen(1)
        cl, _ = netutil.accept(srv, accept_timeout)   # bounded + Ctrl-C-interruptible
        # Bound the data phase too: a half-open / flaky Wi-Fi connection could
        # otherwise wedge sendall forever. A capture streams in well under this.
        cl.settimeout(accept_timeout)
        r = a.capture(rate, depth, trigger)
        cl.sendall(_struct.pack("<IIII", r["words"], r["width"], r["clkdiv"],
                                1 if r["complete"] else 0))
        cl.sendall(bytes(memoryview(r["buf"])))
    except Exception as e:  # noqa: BLE001 - return as a result, not a raise
        err = repr(e)
    finally:
        try:
            a.release()
        except Exception:
            pass
        pio_arbiter.release("la")
        if cl is not None:
            cl.close()
        srv.close()
    out = {"ok": err is None, "err": err, "port": port}
    if r is not None:
        out.update({"width": r["width"], "rate": r["rate"], "clkdiv": r["clkdiv"],
                    "depth": r["depth"], "words": r["words"],
                    "complete": r["complete"]})
    return out


# Bracket one SWD operation with a PIO0 LA trace of the SWD lines for the
# DEF-001 intermittent ACK=7 investigation. The swd_pio detection record is
# armed only inside the trace; samples stream to the host in the la_stream wire
# format on `port` (16-byte LE header then packed samples).
@_guarded('swd-trace')
def swd_trace(action="sysreset", pins=(14, 15), rate=12_500_000, depth=320000,
              sm_id=1, port=3337, accept_timeout=20):
    import socket
    import struct as _struct
    from . import logic_analyser, pio_arbiter
    if action not in ("info", "sysreset", "halt"):
        raise ValueError("swd_trace() unknown action: %r" % (action,))
    base, last = pins
    width = last - base + 1
    if not (1 <= width <= 32):
        raise ValueError("swd_trace() pins must be contiguous GPIOs, width 1..32")
    mark = diaglog.seq()
    swd_pio.trace_armed = True
    swd_pio.trace_record = None
    err = None
    r = None
    act = None
    a = None
    cl = None
    srv = socket.socket(socket.AF_INET6)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind(("::", port))
        srv.listen(1)
        cl, _ = netutil.accept(srv, accept_timeout)   # bounded + Ctrl-C-interruptible
        # Bound the data phase too: a half-open / flaky Wi-Fi connection could
        # otherwise wedge sendall forever. A capture streams in well under this.
        cl.settimeout(accept_timeout)
        # Distinct owner name: a concurrent plain LA capture (owner "la") on
        # the same SM is refused.
        pio_arbiter.claim("swd-trace", sm_id // 4, sm_id % 4)
        a = logic_analyser.LogicAnalyser(base, width=width, sm_id=sm_id,
                                         name="swd-trace")
        # Input-only sampling begins now: PIO0 samples the GP pins while PIO1
        # drives them.
        a.start(rate, depth)
        dp, ap, cm = _ensure()
        if action == "info":
            act = {"dpidr": dp.dpidr, "cpuid": cm.cpuid()}
        elif action == "sysreset":
            cm.sysreset()
            cm.resume()
        else:
            cm.reset_and_halt()
        r = a.finish()
        cl.sendall(_struct.pack("<IIII", r["words"], r["width"], r["clkdiv"],
                                1 if r["complete"] else 0))
        cl.sendall(bytes(memoryview(r["buf"])))
    except Exception as e:  # noqa: BLE001 - return as a result, not a raise
        err = repr(e)
    finally:
        swd_pio.trace_armed = False
        record = swd_pio.trace_record
        if a is not None:
            try:
                a.release()
            except Exception:
                pass
        pio_arbiter.release("swd-trace")
        if cl is not None:
            cl.close()
        srv.close()
    out = {"ok": err is None, "err": err, "action": action, "port": port,
           "events": diaglog.since(mark), "detection": record}
    if act is not None:
        out["info"] = act
    if r is not None:
        out.update({"width": r["width"], "rate": r["rate"], "clkdiv": r["clkdiv"],
                    "depth": r["depth"], "words": r["words"],
                    "complete": r["complete"]})
    return out
