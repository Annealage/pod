# SWD bit transport over an RP2350 PIO state machine (Annealage Pod, workstream D).
#
# Productionised from prototypes/rp2350-swd-spike/swd_pio.py (validated on an
# nRF52840: DPIDR 0x2BA01477, MEM-AP CPUID read, 15/15 clean at 6.25 MHz). The
# SWD line protocol (request encoding, jtag_to_swd, parity, turnaround) is
# unchanged; this module is the transport only. The DP/AP/MEM-AP layer lives in
# swd_dap.py.
#
# Wiring: pod GP14 = SWDIO, GP15 = SWCLK, common GND. Single-drop target.
#
# PIO model (after essele/pico_debug swd.pio): one program, SWCLK on side-set,
# SWDIO out/in/set with pindirs flipped in-program, LSB-first shift on OSR/ISR.
# A single control bit selects the output vs input routine (MicroPython relocates
# label jmp targets but not an `out pc` literal, so we avoid a jump table).

import time
import rp2
import micropython
from machine import Pin

from .. import diaglog

SWD_OK = 1      # ACK = 0b001, LSB-first on the wire
SWD_WAIT = 2    # 0b010
SWD_FAULT = 4   # 0b100

# A transfer answered with WAIT is re-issued until the target accepts it. An AP
# read of slow memory (a cold XIP read through the i.MX RT FlexSPI, flash busy
# during an erase) can WAIT for many transfers, so the budget is time, not a
# retry count (the cost of one retry depends on the SWD clock and the code
# path). A bus access that never completes still fails after _WAIT_MS, with
# _WAIT_MAX as a cap on the retry count. The clock is read every _WAIT_CHECK
# retries (a power of two) to keep the retry loop cheap.
_WAIT_MS = 50
_WAIT_MAX = 20000
_WAIT_CHECK = 32

# Detection-time record for ops.swd_trace (DEF-001): while trace_armed, the
# first invalid ACK is captured at detection, before _recover_invalid_ack
# drains the line. Off by default; disarmed reads/writes are unaffected.
trace_armed = False
trace_record = None


def _note_invalid_ack(op, addr, req, ack, raw, retries):
    global trace_record
    if trace_record is None:
        trace_record = {"op": op, "addr": addr, "req": req, "ack": ack,
                        "raw": raw, "retries": retries}


def _wait_over(n, t0):
    return n >= _WAIT_MAX or time.ticks_diff(time.ticks_ms(), t0) > _WAIT_MS


class SWDError(Exception):
    def __init__(self, msg, ack=None):
        super().__init__(msg)
        self.ack = ack
        diaglog.log("swd_err", msg=repr(msg))


# Control-word routine selector (bit 0); bits 1.. carry (bit count - 1).
SEL_OUTPUT = 0
SEL_INPUT = 1

# Default SWD clock divisor. The PIO clocks the output (write) phase at 2 PIO
# cycles/bit and the input (read) phase at 4 cycles/bit, so at clkdiv=16 the
# write clock is SYS/16/2 = 4.69 MHz and the read clock SYS/16/4 = 2.34 MHz -
# both inside the nRF52840's characterised 8 MHz SWDCLK maximum. A smaller
# divisor (clkdiv=8 -> 9.4 MHz write, 4.69 MHz read) runs the bus over spec and
# samples the target-driven bits in too narrow a plateau, which shows up as
# intermittent ACK=3 / parity errors, worst on a cold DUT with the least margin.
# The read phase samples late on a widened high plateau (see swd_prog) to keep a
# byte-exact read margin even as the bus rate rises.
DEFAULT_CLKDIV = 16


def parity32(v):
    v ^= v >> 16
    v ^= v >> 8
    v ^= v >> 4
    v ^= v >> 2
    v ^= v >> 1
    return v & 1


@rp2.asm_pio(
    out_init=rp2.PIO.OUT_HIGH,        # SWDIO
    set_init=rp2.PIO.OUT_HIGH,        # SWDIO (set group)
    sideset_init=rp2.PIO.OUT_LOW,     # SWCLK starts low
    out_shiftdir=rp2.PIO.SHIFT_RIGHT, # LSB first
    in_shiftdir=rp2.PIO.SHIFT_RIGHT,  # LSB first
    autopull=False,
    autopush=False,
)
def swd_prog():
    # Control word: bit 0 = routine select (0 output, 1 input); bits 1..27 =
    # (bit count - 1). Output routine also pulls one data word after the count.
    wrap_target()
    label("start")
    pull()                                  # control word into OSR
    out(x, 1)                               # x = routine select bit
    jmp(not_x, "output")

    # ---- input routine: 4 PIO cycles/bit, sample LATE on a widened SWCLK-high
    #      plateau. Two settle cycles before the sample give a target-driven bit
    #      time to settle - especially a 1->0 fall, which fights the SWDIO
    #      pull-up and so falls slower than it rises - so a late/runt edge is not
    #      sampled one bit off (the #71 single-bit-flip-HIGH). Only the first nop
    #      raises SWCLK; the other high cycles add no edge, so the target still
    #      advances one bit per iteration and the write->read turnaround framing
    #      (TRN_WR=0, ACK[0] is the first sampled bit) is unchanged. Read wire
    #      time is a negligible fraction of the per-word cost, so the extra cycle
    #      does not matter for throughput. ----
    out(x, 27)                              # bit count - 1
    set(pindirs, 0)             .side(0)    # release SWDIO (input), clk low
    label("in_loop")
    nop()                       .side(1)    # rising edge; clk high
    nop()                       .side(1)    # settle (clk high, no new edge)
    in_(pins, 1)                .side(1)    # sample late in the high plateau
    jmp(x_dec, "in_loop")       .side(0)    # falling edge; clk low, next bit
    push()
    jmp("start")

    # ---- output routine: present on clk low, rising edge latches ----
    label("output")
    out(x, 27)                              # bit count - 1
    pull()                                  # data word
    set(pindirs, 1)             .side(0)    # drive SWDIO
    label("out_loop")
    out(pins, 1)                .side(0)    # present bit, clk low
    jmp(x_dec, "out_loop")      .side(1)    # rising edge latches
    set(pins, 0)                .side(0)    # leave SWDIO low, clk low
    jmp("start")


class SWDPio:
    # Turnaround, empirically derived on this PIO (see prototype notes):
    #   write->read: the output tail and input head each clock one SWCLK-low
    #     cycle without an edge the target counts, so ACK[0] is the first sampled
    #     bit -> TRN_WR = 0.
    #   read->write: clock 2 cycles with SWDIO released before the next drive.
    TRN_WR = 0
    TRN_RW = 2

    # PIO clock base (RP2350 sys clock). f_swclk(write) = SYS / clkdiv / 2.
    SYS_HZ = 150_000_000

    def __init__(self, swdio=14, swclk=15, sm_id=4, clkdiv=DEFAULT_CLKDIV):
        # clkdiv sets the SWCLK rate (see DEFAULT_CLKDIV for the spec envelope).
        # sm_id 4..7 = PIO1. (CYW43 Wi-Fi runs on PIO2, not PIO0, on the RP2350
        # Pico 2 W; PIO0 is free and used by the logic analyser. Authoritative
        # block map: annealage_pod.debug.pio_arbiter.PIO_MAP.)
        # Enable the SWDIO pad pull-up BEFORE StateMachine() grabs the pin;
        # reconfiguring the Pin to SIO afterwards would disconnect PIO from the
        # pad (a real bug found in bring-up), so do not.
        Pin(swdio, Pin.IN, Pin.PULL_UP)
        self.swdio_num = swdio
        self.swclk_num = swclk
        self.swdio = Pin(swdio)
        self.swclk = Pin(swclk)
        self.sm_id = sm_id
        self.clkdiv = clkdiv
        self.reset_seq = 0
        self.needs_dpidr = False
        # Defensively clear this block's 32-word instruction memory before
        # adding swd_prog. A prior SWDPio dropped WITHOUT release() (a GC'd
        # session, a crash, a soft reset) frees the StateMachine object but not
        # its loaded PIO program - rp2 has no GC finalizer for that - so a stale
        # swd_prog copy lingers and this build would otherwise raise ENOMEM
        # ("no room in PIO instruction memory"). SWD is the sole PIO1 user and a
        # fresh SWDPio is only built when no session is live, so clearing here is
        # safe; it mirrors what release() does on the way out.
        try:
            rp2.PIO(sm_id // 4).remove_program()
        except Exception:
            pass
        self.sm = rp2.StateMachine(
            sm_id, swd_prog,
            freq=int(self.SYS_HZ / clkdiv),
            out_base=self.swdio,
            set_base=self.swdio,
            in_base=self.swdio,
            sideset_base=self.swclk,
        )
        self.sm.active(1)

    @property
    def f_swclk(self):
        # Write-phase clock only (2 PIO cyc/bit). The input phase runs slower at
        # 4 cyc/bit = SYS / clkdiv / 4 and samples late on a widened plateau, so
        # the read side carries ample margin; the write ACK sample is the tighter
        # one.
        return int(self.SYS_HZ / self.clkdiv / 2)

    def deinit(self):
        self.sm.active(0)

    def release(self):
        # Full teardown so this PIO block is reclaimable (e.g. by the logic
        # analyser swap): stop the SM and clear the block's instruction memory.
        # The SM is freed when the last reference is dropped (the caller drops
        # it), so a later SWDPio re-creates it cleanly; remove_program stops the
        # swd_prog leaking instruction memory across repeated swaps (see the
        # PIO-instruction-memory caveat in dev-notes.md).
        try:
            self.sm.active(0)
        except Exception:
            pass
        try:
            rp2.PIO(self.sm_id // 4).remove_program()
        except Exception:
            pass

    # --- bit primitives (LSB-first) -------------------------------------
    def write_bits(self, value, n):
        self.sm.put((n - 1) << 1 | SEL_OUTPUT)
        self.sm.put(value & 0xFFFFFFFF)

    def read_bits(self, n):
        self.sm.put((n - 1) << 1 | SEL_INPUT)
        word = self.sm.get()
        # ISR shifted right; the n collected bits land high, so right-justify.
        return word >> (32 - n)

    # --- reset / switch sequences ---------------------------------------
    def line_reset(self, clocks=60):
        self.reset_seq += 1
        self.needs_dpidr = True
        while clocks > 0:
            c = 32 if clocks > 32 else clocks
            self.write_bits((1 << c) - 1, c)
            clocks -= c

    def idle(self, n=8):
        self.write_bits(0, n)

    def jtag_to_swd(self):
        self.line_reset()
        self.write_bits(0xE79E, 16)
        self.line_reset()
        self.idle(2)

    def dormant_to_swd(self):
        # SWD multidrop wake from dormant (RP2040/RP2350): not yet validated on
        # an RP target (no RP DUT wired). Left for D1 multidrop work.
        raise NotImplementedError("dormant/multidrop wake not yet validated")

    # --- raw DP/AP transfers --------------------------------------------
    def _request(self, apndp, rnw, addr):
        a2 = (addr >> 2) & 1
        a3 = (addr >> 3) & 1
        bits = (apndp & 1) | ((rnw & 1) << 1) | (a2 << 2) | (a3 << 3)
        par = (apndp ^ rnw ^ a2 ^ a3) & 1
        return 1 | (bits << 1) | (par << 5) | (0 << 6) | (1 << 7)

    def _trn_read_to_write(self):
        if self.TRN_RW:
            self.read_bits(self.TRN_RW)

    def _ensure_dpidr(self):
        if self.needs_dpidr:
            raise SWDError("DPIDR read or reconnect required after line reset")

    def _recover_invalid_ack(self):
        # The target may have accepted the request despite the observed ACK.
        # Leave SWDIO released through its possible data and parity phase.
        self.read_bits(32)
        self.read_bits(1)
        self._trn_read_to_write()
        self.line_reset()
        self.idle(2)

    def read(self, apndp, addr):
        # Retry on WAIT (ack=2) until the _WAIT_MS budget runs out, matching
        # pico_debug's do/while(WAIT) loop. Returns (ack, value); on any ack
        # other than OK, value is None.
        if apndp != 0 or addr != 0:
            self._ensure_dpidr()
        req = self._request(apndp, 1, addr)
        n = 0
        t0 = 0
        while True:
            self.write_bits(req, 8)
            raw = self.read_bits(self.TRN_WR + 3)
            ack = (raw >> self.TRN_WR) & 0x7
            if ack == SWD_OK:
                break
            if ack != SWD_WAIT and ack != SWD_FAULT:
                if trace_armed:
                    _note_invalid_ack("read", addr, req, ack, raw, n + 1)
                self._recover_invalid_ack()
                return ack, None
            self._trn_read_to_write()
            if ack != SWD_WAIT:
                return ack, None
            if n == 0:
                t0 = time.ticks_ms()
            n += 1
            if not n & (_WAIT_CHECK - 1) and _wait_over(n, t0):
                return ack, None
        value = self.read_bits(32)
        par = self.read_bits(1)
        self._trn_read_to_write()
        if parity32(value) != par:
            return SWD_OK, ("PARITY", value)
        if apndp == 0 and addr == 0:
            self.needs_dpidr = False
        return SWD_OK, value

    def write(self, apndp, addr, value):
        # Retry on WAIT like read(). Returns the final ack.
        self._ensure_dpidr()
        req = self._request(apndp, 0, addr)
        n = 0
        t0 = 0
        while True:
            self.write_bits(req, 8)
            raw = self.read_bits(self.TRN_WR + 3)
            ack = (raw >> self.TRN_WR) & 0x7
            if ack != SWD_OK and ack != SWD_WAIT and ack != SWD_FAULT:
                if trace_armed:
                    _note_invalid_ack("write", addr, req, ack, raw, n + 1)
                self._recover_invalid_ack()
                return ack
            self._trn_read_to_write()
            if ack == SWD_OK:
                break
            if ack != SWD_WAIT:
                return ack
            if n == 0:
                t0 = time.ticks_ms()
            n += 1
            if not n & (_WAIT_CHECK - 1) and _wait_over(n, t0):
                return ack
        self.write_bits(value, 32)
        self.write_bits(parity32(value), 1)
        self.idle(8)
        return SWD_OK

    @micropython.native
    def write_drw_block(self, words):
        # Fast inner loop for flash programming: stream AP DRW writes with the
        # request precomputed and the whole SWD write sequence (request, ACK,
        # 32-bit data, parity, read->write turnaround, idle) inlined, avoiding
        # the per-word method-call chain that dominates the cost (~99% of the
        # per-word time is Python/transaction overhead, not wire time). The
        # caller must have set CSW to 32-bit auto-increment and written TAR; the
        # SELECT bank must be AP bank 0 (CSW/TAR/DRW all live there). A WAIT
        # (ack=2) means the AP has not accepted the request, so no data phase
        # follows and the request is re-issued until the _WAIT_MS budget runs
        # out. Any other non-OK ACK raises. The caller verifies by read-back and
        # checks sticky errors.
        self._ensure_dpidr()
        sm = self.sm
        req = self._request(1, 0, 0x0C)   # AP write, DRW
        trn = self.TRN_RW
        trn_ctl = ((trn - 1) << 1 | 1) if trn else 0
        wait_ms = _WAIT_MS
        wait_max = _WAIT_MAX
        wait_mask = _WAIT_CHECK - 1
        ticks_ms = time.ticks_ms
        ticks_diff = time.ticks_diff
        for w in words:
            w = w & 0xFFFFFFFF
            n = 0
            t0 = 0
            while True:
                sm.put(14)                # 8-bit output (request)
                sm.put(req)
                sm.put(5)                 # 3-bit input (ACK)
                ack = (sm.get() >> 29) & 7
                if ack != 1 and ack != 2 and ack != 4:
                    self._recover_invalid_ack()
                    raise SWDError("DRW write ack=%d" % ack, ack)
                if trn:
                    sm.put(trn_ctl)       # read->write turnaround
                    sm.get()
                if ack == 1:              # SWD_OK
                    break
                if ack != 2:
                    raise SWDError("DRW write ack=%d" % ack, ack)
                if n == 0:
                    t0 = ticks_ms()
                n += 1
                if (n & wait_mask) == 0 and (
                        n >= wait_max or ticks_diff(ticks_ms(), t0) > wait_ms):
                    raise SWDError("DRW write ack=%d" % ack, ack)
            sm.put(62)                    # 32-bit output (data)
            sm.put(w)
            # inline parity32(w)
            v = w
            v ^= v >> 16
            v ^= v >> 8
            v ^= v >> 4
            v ^= v >> 2
            v ^= v >> 1
            sm.put(0)                     # 1-bit output (parity)
            sm.put(v & 1)
            sm.put(14)                    # 8-bit output (idle)
            sm.put(0)

    @micropython.native
    def read_drw_block(self, count):
        # Fast inner loop for block reads (verify / dump). Same inlining win as
        # write_drw_block. Each word is a posted AP DRW read (returns the
        # previous result, latches the current one and auto-increments TAR)
        # followed by a DP RDBUFF read that yields that word, mirroring
        # MEMAP.read_ap but without the per-word method chain. Caller sets CSW to
        # 32-bit auto-increment and writes TAR; SELECT must be AP bank 0 with
        # DPBANKSEL=0 (so RDBUFF reads the AP result). Both data phases have
        # their parity checked, including the discarded posted response.
        # A WAIT (ack=2) means the AP has not finished the bus read yet (slow
        # memory, e.g. the first XIP read through the i.MX RT FlexSPI); the
        # request is not accepted, so it is re-issued until the _WAIT_MS budget
        # runs out. Any other non-OK ACK raises.
        self._ensure_dpidr()
        sm = self.sm
        req_drw = self._request(1, 1, 0x0C)   # AP read, DRW (posted)
        req_rb = self._request(0, 1, 0x0C)    # DP read, RDBUFF
        trn = self.TRN_RW
        trn_ctl = ((trn - 1) << 1 | 1) if trn else 0
        wait_ms = _WAIT_MS
        wait_max = _WAIT_MAX
        wait_mask = _WAIT_CHECK - 1
        ticks_ms = time.ticks_ms
        ticks_diff = time.ticks_diff
        out = []
        push = out.append
        for _ in range(count):
            # posted DRW read: discard return, latches current word, TAR += 4
            n = 0
            t0 = 0
            while True:
                sm.put(14)
                sm.put(req_drw)
                sm.put(5)
                a = (sm.get() >> 29) & 7
                if a == 1:
                    break
                if a != 2 and a != 4:
                    self._recover_invalid_ack()
                    raise SWDError("DRW read ack=%d" % a, a)
                if trn:
                    sm.put(trn_ctl)       # read->write turnaround
                    sm.get()
                if a != 2:
                    raise SWDError("DRW read ack=%d" % a, a)
                if n == 0:
                    t0 = ticks_ms()
                n += 1
                if (n & wait_mask) == 0 and (
                        n >= wait_max or ticks_diff(ticks_ms(), t0) > wait_ms):
                    raise SWDError("DRW read ack=%d" % a, a)
            sm.put(63)                    # 32-bit input (posted data)
            value = sm.get()
            sm.put(1)                     # 1-bit input (parity)
            par = sm.get() >> 31
            if trn:
                sm.put(trn_ctl)           # read->write turnaround
                sm.get()
            if parity32(value) != par:
                raise SWDError("DRW read parity")
            # RDBUFF read: yields the word the posted read latched
            n = 0
            t0 = 0
            while True:
                sm.put(14)
                sm.put(req_rb)
                sm.put(5)
                a = (sm.get() >> 29) & 7
                if a == 1:
                    break
                if a != 2 and a != 4:
                    self._recover_invalid_ack()
                    raise SWDError("RDBUFF read ack=%d" % a, a)
                if trn:
                    sm.put(trn_ctl)
                    sm.get()
                if a != 2:
                    raise SWDError("RDBUFF read ack=%d" % a, a)
                if n == 0:
                    t0 = ticks_ms()
                n += 1
                if (n & wait_mask) == 0 and (
                        n >= wait_max or ticks_diff(ticks_ms(), t0) > wait_ms):
                    raise SWDError("RDBUFF read ack=%d" % a, a)
            sm.put(63)                    # 32-bit input (data)
            value = sm.get() & 0xFFFFFFFF
            sm.put(1)
            par = sm.get() >> 31
            if trn:
                sm.put(trn_ctl)
                sm.get()
            if parity32(value) != par:
                raise SWDError("RDBUFF read parity")
            push(value)
        return out


# Known DPIDR / IDR values for sanity-checks during bring-up.
KNOWN_DPIDR = {
    0x0BC12477: "RP2040 (DPv2 multidrop)",
    0x4C013477: "RP2350 (DPv2 multidrop)",
    0x2BA01477: "Cortex-M3/M4 DPv1 (e.g. nRF52840)",
}
