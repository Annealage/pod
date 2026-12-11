# Bounded, stop-and-wait image transaction over the pod's MEM-AP and FLM.
import struct
import binascii
import time

from . import dbgsrv, netutil
from .. import diaglog

READ = 1
WRITE = 2
MASS_ERASE = 3
RAM = 4
FINISH = 5
_CHUNK = 4096
_OK = b"\x00"


def _geometry(fl):
    algo = fl.algo
    base = algo["flash_base"]
    size = algo["flash_size"]
    page = fl.page_size
    runs = algo.get("sectors") or [(0, page)]
    if base < 0 or size <= 0 or base + size > 0x100000000 or page <= 0:
        raise ValueError("invalid FLM geometry")
    previous = None
    for offset, sector in runs:
        if (offset < 0 or offset >= size or sector <= 0 or
                (previous is None and offset != 0) or
                (previous is not None and
                 (offset <= previous[0] or (offset - previous[0]) % previous[1]))):
            raise ValueError("invalid FLM sector map")
        previous = (offset, sector)
    if (size - previous[0]) % previous[1]:
        raise ValueError("invalid FLM sector map end")
    return base, size, runs


def _sector(addr, length, geometry, flash_ranges):
    base, size, runs = geometry
    end = addr + length
    if length <= 0 or addr < base or end > base + size:
        raise ValueError("sector outside FLM flash")
    offset = addr - base
    for start, sector_size in reversed(runs):
        if offset >= start:
            if (offset - start) % sector_size or length != sector_size:
                raise ValueError("request is not one whole sector")
            break
    if flash_ranges is not None and not any(addr >= lo and end <= hi for lo, hi in flash_ranges):
        raise ValueError("sector outside declared flash ranges")


def _recv(cl, view, progress=None):
    got = netutil.recv_into(cl, view)
    if progress is not None:
        progress["received"] += got
    if got != len(view):
        raise EOFError("short transaction read")


def _ack(cl):
    netutil.send_all(cl, _OK)


def _cleanup_uninit(fl, fnc, progress):
    try:
        fl.uninit(fnc)
    except BaseException as exc:
        progress.setdefault("cleanup_errors", []).append(
            "UnInit(%d): %r" % (fnc, exc))


def _check_page_buffer(fl):
    capacity = fl.algo.get("page_buffer")
    if capacity is None:
        raise ValueError("FLM page_buffer capacity is missing")
    if capacity < fl.page_size:
        raise ValueError("FLM page_buffer capacity %d is smaller than page_size %d"
                         % (capacity, fl.page_size))


def _read_sector(cl, fl, ap, addr, length, progress):
    fl.init(3, recover=False)
    try:
        _ack(cl)
        while length:
            n = min(length, 1024)
            netutil.send_all(cl, dbgsrv._read_mem(ap, addr, n))
            addr += n
            length -= n
            time.sleep_ms(1)
    except BaseException:
        _cleanup_uninit(fl, 3, progress)
        raise
    fl.uninit(3)
    _ack(cl)


def _write_sector(cl, fl, ap, addr, length, crc, verify, progress, buf, mass_erased):
    _check_page_buffer(fl)
    if not mass_erased:
        progress["erased"].append((addr, addr + length))
        fl.init(1, recover=False)
        try:
            fl.erase_sector(addr)
        except BaseException:
            _cleanup_uninit(fl, 1, progress)
            raise
        fl.uninit(1)
    _ack(cl)

    # Stage each complete program unit in target RAM. A transport chunk can
    # cross unit boundaries, and a unit can span multiple transport chunks.
    fl.init(2, recover=False)
    try:
        received = 0
        staged = 0
        page_start = addr
        page = fl.page_size
        base = fl.algo["flash_base"]
        unit = min(page - ((page_start - base) % page), length)
        while received < length:
            n = min(_CHUNK, length - received)
            view = memoryview(buf)[:n]
            _recv(cl, view, progress)
            off = 0
            while off < n:
                take = min(n - off, unit - staged)
                dbgsrv._write_mem(ap, fl.algo["begin_data"] + staged, view[off:off + take])
                staged += take
                off += take
                if staged == unit:
                    algo = fl.algo
                    rc = fl._call(algo["pc_program_page"], page_start, unit,
                                  algo["begin_data"],
                                  timeout_ms=max(algo.get("timeout_prog_ms") or 8000, 1000))
                    if rc:
                        raise ValueError("ProgramPage(0x%08x) returned %d" % (page_start, rc))
                    progress["programmed"] += unit
                    page_start += unit
                    staged = 0
                    unit = min(page, addr + length - page_start)
            received += n
            diaglog.drain()
            time.sleep_ms(1)
            _ack(cl)
    except BaseException:
        _cleanup_uninit(fl, 2, progress)
        raise
    fl.uninit(2)
    if verify:
        _verify_sector(fl, ap, addr, length, crc, progress)
    _ack(cl)


def _verify_sector(fl, ap, addr, length, expected, progress):
    fl.init(3, recover=False)
    try:
        crc = 0
        while length:
            n = min(length, 1024)
            crc = binascii.crc32(dbgsrv._read_mem(ap, addr, n), crc)
            addr += n
            length -= n
            time.sleep_ms(1)
    except BaseException:
        _cleanup_uninit(fl, 3, progress)
        raise
    fl.uninit(3)
    if crc & 0xffffffff != expected:
        raise ValueError("verify CRC mismatch: got 0x%08x want 0x%08x"
                         % (crc & 0xffffffff, expected))


def _mass_erase(fl, geometry, progress):
    base, size, runs = geometry
    _check_page_buffer(fl)
    fl.init(1, recover=False)
    try:
        if "pc_eraseAll" in fl.algo:
            progress["erased"].append((base, base + size))
            count = sum(((runs[i + 1][0] if i + 1 < len(runs) else size) - offset)
                        // sector_size for i, (offset, sector_size) in enumerate(runs))
            rc = fl._call(fl.algo["pc_eraseAll"],
                          timeout_ms=(fl.algo.get("timeout_erase_ms") or 8000) * count)
            if rc:
                raise ValueError("EraseChip returned %d" % rc)
        else:
            _erase_sectors(fl, base, size, runs, progress)
    except BaseException:
        _cleanup_uninit(fl, 1, progress)
        raise
    fl.uninit(1)


def _erase_sectors(fl, base, size, runs, progress):
    for i, (offset, sector_size) in enumerate(runs):
        end = runs[i + 1][0] if i + 1 < len(runs) else size
        while offset < end:
            addr = base + offset
            progress["erased"].append((addr, addr + sector_size))
            fl.erase_sector(addr)
            offset += sector_size


def run(cl, fl, ap, cm, flash_ranges, verify, progress):
    geometry = _geometry(fl)
    header = bytearray(13)
    buf = bytearray(_CHUNK)
    written_sectors = set()
    mass_erased = False
    while True:
        _recv(cl, memoryview(header))
        op, addr, length, argument = struct.unpack('<BIII', header)
        if op == FINISH:
            if addr or length or argument:
                raise ValueError("invalid FINISH")
            return
        if op in (READ, WRITE):
            if progress["ram"]:
                raise ValueError("flash operation after RAM")
            _sector(addr, length, geometry, flash_ranges)
            if op == READ:
                if argument:
                    raise ValueError("invalid READ argument")
                _read_sector(cl, fl, ap, addr, length, progress)
            else:
                if addr in written_sectors:
                    raise ValueError("sector already written")
                written_sectors.add(addr)
                _write_sector(cl, fl, ap, addr, length, argument, verify, progress,
                              buf, mass_erased)
        elif op == MASS_ERASE:
            if progress["ram"] or progress["erased"] or addr or length or argument:
                raise ValueError("invalid MASS_ERASE")
            _mass_erase(fl, geometry, progress)
            mass_erased = True
            _ack(cl)
        elif op == RAM:
            end = addr + length
            if argument or not length or end > 0x100000000 or addr < dbgsrv.FLASH_TOP:
                raise ValueError("invalid or protected RAM range")
            if flash_ranges and any(addr < hi and end > lo for lo, hi in flash_ranges):
                raise ValueError("RAM overlaps declared flash")
            base, size, _ = geometry
            if addr < base + size and end > base:
                raise ValueError("RAM overlaps FLM flash")
            if not progress["ram"]:
                progress["ram_halt"] = "vector" if cm.reset_and_halt() else "in_place"
                progress["ram"] = True
                if progress["ram_halt"] != "vector":
                    raise RuntimeError("RAM reset vector catch failed; core halted in place")
            _ack(cl)
            offset = 0
            while offset < length:
                n = min(_CHUNK, length - offset)
                view = memoryview(buf)[:n]
                _recv(cl, view, progress)
                progress["ram_modified"] = True
                dbgsrv._write_mem(ap, addr + offset, view)
                progress["programmed"] += n
                offset += n
                diaglog.drain()
                time.sleep_ms(1)
                _ack(cl)
        else:
            raise ValueError("unknown transaction opcode %d" % op)
