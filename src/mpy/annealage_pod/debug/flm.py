# Generic CMSIS flash-algorithm (FLM) runner (workstream D2.2).
#
# Runs a standard CMSIS flash algorithm on the target itself, the pod's only
# flash backend: it generalises to any chip with a CMSIS pack rather than
# needing a per-family driver. The algorithm is a position-independent Thumb
# blob with fixed entry points (Init / UnInit / EraseSector / EraseChip /
# ProgramPage), the
# standard CMSIS-FLM contract (ARM's FlashOS.H); we drive it through the MEM-AP +
# core registers:
#
#   1. load the blob into target SRAM at load_address;
#   2. per call: set R0..R3 = args, R9 = static_base (PIC data), SP = begin_stack,
#      LR = load_address|1 (the blob's first halfword is BKPT, so returning there
#      halts the core), PC = entry, xPSR = Thumb;
#   3. resume, wait for the BKPT halt, read R0 = status (0 = ok).
#
# The algorithm dict is supplied by the host, which extracts it from the target's
# CMSIS Device Family Pack on demand; no algorithms are carried on the pod. Keys:
#
#   instructions    the blob, as bytes (or a sequence of 32-bit words)
#   load_address    target SRAM address the blob is loaded at
#   static_base     R9 for the algorithm's PIC data
#   begin_stack     SP for algorithm calls
#   begin_data      target SRAM buffer ProgramPage reads its payload from
#   pc_init, pc_unInit, pc_erase_sector, pc_program_page   entry addresses
#   pc_eraseAll     optional; absent means erase_all() sweeps sectors instead
#   flash_base, flash_size, page_size    device geometry (FlashDevice)
#   sectors         optional erase-sector map, ascending
#                   [(offset_from_flash_base, sector_size), ...]; each entry
#                   applies until the next one's offset. Absent means uniform
#                   sectors of page_size.
#   timeout_prog_ms, timeout_erase_ms   optional, from the pack's FlashDevice;
#                   None/absent/0 means 8000 ms per call (erase timeouts are per
#                   sector, see erase_all). ProgramPage is never given less than
#                   _MIN_CALL_MS.
#
# page_size is the *program* granularity (FlashDevice.szPage) and the sector map
# is the *erase* granularity; they differ on most parts outside the nRF52, so
# erase addresses come from the sector map, never from page_size.

import time

from .. import diaglog
from .swd_dap import (S_HALT, S_RESET_ST, DHCSR, DBGKEY, C_DEBUGEN, C_HALT,
                      C_MASKINTS, LinkError)

_RELINK_MS = 30000     # how long to wait for a debug port that dropped
# Floor for a ProgramPage call. Packs often declare a nominal toProg (100 ms on
# the i.MX RT QSPI algorithm) that a slow page can exceed on a healthy part.
_MIN_CALL_MS = 1000


class FLMError(Exception):
    pass


def _to_words(instructions):
    # The blob arrives as bytes (the host ships it base64-encoded so it stays
    # compact over the REPL); a sequence of 32-bit words is also accepted.
    if isinstance(instructions, (bytes, bytearray)):
        pad = -len(instructions) % 4
        if pad:
            instructions = bytes(instructions) + b"\x00" * pad
        return [int.from_bytes(instructions[i:i + 4], "little")
                for i in range(0, len(instructions), 4)]
    return list(instructions)


def _uninit_after_error(flasher, fnc):
    # Cleanup must not replace the operation's original failure or interrupt.
    try:
        flasher.uninit(fnc)
    except BaseException as e:
        try:
            diaglog.log("uninit_err", fnc=fnc, err=str(e).replace(" ", "_"))
        except BaseException:
            pass


class FLMFlasher:
    def __init__(self, memap, cortexm, algo):
        self.ap = memap
        self.cm = cortexm
        self.algo = algo
        self.page_size = algo["page_size"]
        # Normalise the erase-sector map once: ascending [(offset, size), ...].
        sectors = algo.get("sectors")
        if not sectors:
            sectors = [(0, self.page_size)]
        self.sectors = sorted((int(o), int(s)) for o, s in sectors)
        self._loaded = False
        self._lost = False      # set when a call is lost to a reset or timeout
        self.written = 0

    # ── blob loading ─────────────────────────────────────────────────────

    def load(self):
        # Write the algorithm into target SRAM. Idempotent: the blob stays
        # resident for the life of this flasher, so a multi-page program() does
        # not re-upload it per page. reload() forces a fresh copy.
        if self._loaded:
            return
        a = self.algo
        if not self.cm.is_halted():
            self.cm.halt()
        self.ap.write_block32(a["load_address"], _to_words(a["instructions"]))
        self._loaded = True
        self._lost = False

    def reload(self):
        # Re-write the blob, restoring the algorithm's initialised RW data. Only
        # needed if the target's SRAM has been disturbed since load() (a reset,
        # or the DUT running its own firmware over the load region).
        self._loaded = False
        self._lost = False
        self.load()

    # ── sector geometry ──────────────────────────────────────────────────

    def sector_size(self, addr):
        # Erase-sector size covering addr, from the CMSIS sector map.
        off = addr - self.algo["flash_base"]
        if off < 0:
            raise FLMError("addr 0x%08x below flash_base" % addr)
        size = None
        for s_off, s_size in self.sectors:
            if off >= s_off:
                size = s_size
            else:
                break
        if not size:
            raise FLMError("no sector covers 0x%08x" % addr)
        return size

    def sector_base(self, addr):
        # Base address of the erase sector containing addr. Sector runs are
        # uniform within a map entry, so align relative to that entry's start.
        off = addr - self.algo["flash_base"]
        entry_off, size = 0, None
        for s_off, s_size in self.sectors:
            if off >= s_off:
                entry_off, size = s_off, s_size
            else:
                break
        if not size:
            raise FLMError("no sector covers 0x%08x" % addr)
        return self.algo["flash_base"] + entry_off + ((off - entry_off) // size) * size

    # ── algorithm calls ──────────────────────────────────────────────────

    def _call(self, pc, r0=0, r1=0, r2=0, r3=0, timeout_ms=8000):
        if self._lost:
            raise FLMError("algorithm state lost after a reset or timeout; "
                           "reload before the next call")
        a = self.algo
        cm = self.cm
        cm.write_core_reg(0, r0)
        cm.write_core_reg(1, r1)
        cm.write_core_reg(2, r2)
        cm.write_core_reg(3, r3)
        cm.write_core_reg(9, a["static_base"])      # static base for PIC data
        cm.write_core_reg(13, a["begin_stack"])     # SP
        cm.write_core_reg(14, a["load_address"] | 1)  # LR -> BKPT trampoline
        cm.write_core_reg(15, pc)                    # PC
        cm.write_core_reg(16, 0x01000000)            # xPSR: Thumb bit
        # Resume with interrupts masked (C_MASKINTS): the algo runs with the
        # target's own vector table, so an interrupt would vector into the
        # target's firmware and never return to the BKPT trampoline. C_MASKINTS
        # must be set while halted and held across the resume; changing it in
        # the same write that clears C_HALT is UNPREDICTABLE (ARMv7-M), so do it
        # in two writes.
        self.ap.write32(DHCSR, DBGKEY | C_DEBUGEN | C_HALT | C_MASKINTS)
        # DHCSR.S_RESET_ST is sticky and cleared by a read: read it now so a
        # set bit after the resume means the target reset during this call
        # (a watchdog, a brown-out), which the algorithm cannot survive.
        rst_before = bool(cm.read_dhcsr() & S_RESET_ST)
        self.ap.write32(DHCSR, DBGKEY | C_DEBUGEN | C_MASKINTS)
        t0 = time.ticks_ms()
        while True:
            d = cm.read_dhcsr()
            if d & S_RESET_ST:
                diaglog.log("algo_reset", pc=diaglog.h(pc), r0=diaglog.h(r0),
                            dhcsr=diaglog.h(d),
                            ms=time.ticks_diff(time.ticks_ms(), t0))
                self._lost = True
                raise FLMError("target reset during algo call at pc=0x%08x" % pc)
            if d & S_HALT:
                break
            if time.ticks_diff(time.ticks_ms(), t0) > timeout_ms:
                # Mark the state lost before touching the target: if the halt
                # raises, the next call must not run on a stuck algorithm.
                self._lost = True
                cm.halt()
                # Where the algorithm was stuck, for diagnosing a hang (for
                # example a flash status poll that never completes).
                try:
                    at = diaglog.h(cm.read_core_reg(15))
                    lr = diaglog.h(cm.read_core_reg(14))
                except Exception:
                    at = lr = "?"
                diaglog.log("algo_timeout", pc=diaglog.h(pc), r0=diaglog.h(r0),
                            dhcsr=diaglog.h(d), ms=timeout_ms, at=at, lr=lr)
                raise FLMError("algo call timed out at pc=0x%08x (stuck at %s)"
                               % (pc, at))
            time.sleep_ms(1)
        rc = cm.read_core_reg(0)
        diaglog.log("algo", pc=diaglog.h(pc), r0=diaglog.h(r0), r1=diaglog.h(r1),
                    rc=rc, rst_before=int(rst_before),
                    ms=time.ticks_diff(time.ticks_ms(), t0))
        diaglog.drain()
        return rc

    def init(self, fnc, addr=None, clk=0, recover=True):
        def _init():
            a = self.algo
            self.load()
            if "pc_init" in a:
                base = a["flash_base"] if addr is None else addr
                r = self._call(a["pc_init"], base, clk, fnc)
                if r:
                    raise FLMError("Init(fnc=%d) returned %d" % (fnc, r))
        if recover:
            self._resilient(_init)
        else:
            _init()

    def uninit(self, fnc):
        # After a reset or timeout the algorithm's state is gone, so UnInit can
        # only fail and would replace the error that matters.
        if self._lost:
            return
        if "pc_unInit" in self.algo:
            diaglog.log("uninit_begin", fnc=fnc)
            r = self._call(self.algo["pc_unInit"], fnc)
            diaglog.log("uninit_end", fnc=fnc, rc=r)
            if r:
                raise FLMError("UnInit(fnc=%d) returned %d" % (fnc, r))

    def _resilient(self, fn):
        # Some algorithms' UnInit leaves the debug port dead for a while, or
        # resets the target (i.MX RT1052 FlexSPI: SWD answers ack=7 from
        # shortly after UnInit(program) returns). The first access that follows
        # an UnInit (the next Init, or the verify) runs through here: on a
        # dropped port it re-syncs the line (up to _RELINK_MS), reset-halts the
        # core, marks the algorithm blob for re-upload and runs fn once more.
        try:
            return fn()
        except LinkError as e:
            diaglog.log("relink", err=str(e).replace(" ", "_"))
        self.ap.reconnect(timeout_ms=_RELINK_MS)
        self.cm.reset_and_halt()
        self._loaded = False
        diaglog.log("relink_ok")
        return fn()

    def _verify_attempt(self, read, recover=True):
        # A relink resets the target and loses the flash mapping, so retry the
        # entire Init/read/UnInit sequence rather than just the memory read.
        def attempt():
            if recover:
                self.init(3)
            else:
                self.init(3, recover=False)
            try:
                result = read()
            except BaseException:
                _uninit_after_error(self, 3)
                raise
            try:
                self.uninit(3)
            except LinkError as e:
                if not recover:
                    raise
                raise FLMError("UnInit(verify) failed: %s" % e)
            return result
        return self._resilient(attempt) if recover else attempt()

    def _verify(self, addr, data):
        self._verify_attempt(lambda: self.verify(addr, data))

    def verify_crc(self, start, length, source_crc, recover=True, attempts=3):
        if attempts < 1:
            raise ValueError("attempts must be positive")
        # Read aligned blocks into one reusable buffer, trimming the first and
        # last words to the exact requested byte range.
        import binascii
        import struct

        block = bytearray(1024)
        view = memoryview(block)

        def read_crc():
            crc = 0
            addr = start & ~3
            skip = start - addr
            left = length
            while left:
                n = min(1024 - skip, left)
                words = self.ap.read_block32(addr, (skip + n + 3) // 4)
                for i in range(len(words)):
                    struct.pack_into("<I", block, i * 4, words[i])
                crc = binascii.crc32(view[skip:skip + n], crc)
                addr += (skip + n + 3) & ~3
                left -= n
                skip = 0
            return crc & 0xffffffff

        for attempt in range(attempts):
            try:
                actual = self._verify_attempt(read_crc, recover=recover)
            except FLMError:
                raise
            except LinkError as e:
                if not recover:
                    raise
                raise FLMError("verify CRC read failed: %s" % e)
            except Exception as e:
                raise FLMError("verify CRC read failed: %s" % e)
            if actual == source_crc:
                return actual
        raise FLMError("verify CRC mismatch: got 0x%08x want 0x%08x"
                       % (actual, source_crc))

    def erase_sector(self, addr):
        r = self._call(self.algo["pc_erase_sector"], addr,
                       timeout_ms=self.algo.get("timeout_erase_ms") or 8000)
        if r:
            raise FLMError("EraseSector(0x%08x) returned %d" % (addr, r))

    def erase_range(self, addr, length):
        # Erase every sector covering [addr, addr+length), walking the sector
        # map so non-uniform devices step by the right size. The caller supplies
        # the Init(1)/UnInit(1) bracket.
        p = self.sector_base(addr)
        end = addr + length
        while p < end:
            self.erase_sector(p)
            p += self.sector_size(p)

    def _sector_count(self, addr, length):
        # Number of erase sectors covering [addr, addr+length), walking the
        # sector map exactly like erase_range does but only counting.
        p = self.sector_base(addr)
        end = addr + length
        n = 0
        while p < end:
            n += 1
            p += self.sector_size(p)
        return n

    def erase_all(self):
        # Erase the entire flash: load the blob, bracket with Init/UnInit(1),
        # call EraseChip if the algo supplies it, otherwise sweep every sector.
        a = self.algo
        self.load()
        self.init(1)                                  # operation 1 = erase
        try:
            if "pc_eraseAll" in a:
                # timeout_erase_ms is CMSIS FlashDevice's toErase, documented as
                # a single sector's erase timeout - EraseChip erases every
                # sector in one algorithm call, so scale by sector count rather
                # than reusing it verbatim. Unscaled, a real multi-sector chip
                # erase times out even though every individual sector easily
                # meets the declared timeout (observed on the live nRF52840:
                # the pack declares 3000ms, comfortably covering one ~85ms
                # sector erase, nowhere near enough for all 256 back to back).
                # Deliberately uncapped rather than clamped to a fixed ceiling:
                # a cap sized for the nRF52840's ~13-minute worst case could
                # cut off a legitimately slower device this has not run against
                # yet, and the SWD holder record (ops._guard_enter) already
                # ages a live claim for the duration, so another caller sees
                # "busy, held by X for Ns" rather than a wedge - the failure
                # mode a fixed cap would be trying to prevent.
                n_sectors = max(1, self._sector_count(a["flash_base"], a["flash_size"]))
                r = self._call(a["pc_eraseAll"],
                               timeout_ms=(a.get("timeout_erase_ms") or 8000) * n_sectors)
                if r:
                    raise FLMError("EraseChip returned %d" % r)
            else:
                self.erase_range(a["flash_base"], a["flash_size"])
        except BaseException:
            _uninit_after_error(self, 1)
            raise
        self.uninit(1)

    def program_page(self, addr, data):
        a = self.algo
        if len(data) % 4:
            data = data + b"\xff" * (4 - (len(data) % 4))
        words = [int.from_bytes(data[i:i + 4], "little")
                 for i in range(0, len(data), 4)]
        self.ap.write_block32(a["begin_data"], words)
        r = self._call(a["pc_program_page"], addr, len(data), a["begin_data"],
                       timeout_ms=max(a.get("timeout_prog_ms") or 8000, _MIN_CALL_MS))
        if r:
            raise FLMError("ProgramPage(0x%08x) returned %d" % (addr, r))

    def program(self, addr, data, erase=True, verify=True):
        # self.written counts bytes the algorithm accepted, so a caller can
        # report them even when UnInit or the verify fails afterwards.
        page = self.page_size
        self.written = 0
        self.load()
        if erase:
            self.init(1)                       # operation 1 = erase
            try:
                self.erase_range(addr, len(data))
            except BaseException:
                _uninit_after_error(self, 1)
                raise
            self.uninit(1)
        self.init(2)                           # operation 2 = program
        off = 0
        while off < len(data):
            chunk = data[off:off + page]
            self.program_page(addr + off, chunk)
            off += len(chunk)
            self.written += len(chunk)
        self.uninit(2)
        if verify:
            self._verify(addr, data)
        return True

    def verify(self, addr, data, chunk_words=256):
        n = (len(data) + 3) // 4
        w = 0
        while w < n:
            c = min(chunk_words, n - w)
            read = self.ap.read_block32(addr + w * 4, c)
            for i in range(c):
                chunk = data[(w + i) * 4:(w + i) * 4 + 4]
                if len(chunk) < 4:
                    chunk = chunk + b"\xff" * (4 - len(chunk))
                want = int.from_bytes(chunk, "little")
                if read[i] != want:
                    raise FLMError(
                        "verify mismatch at 0x%08x: got 0x%08x want 0x%08x"
                        % (addr + (w + i) * 4, read[i], want))
            w += c
        return True
