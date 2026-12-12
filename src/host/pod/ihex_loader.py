"""Intel HEX detection and address-preserving load segment extraction."""

import os
import re


_HEX_EXTENSIONS = {".hex", ".ihex", ".ihx"}
# A record header, rather than a colon alone, distinguishes text from binary.
_RECORD_HEADER = re.compile(rb"^:[0-9a-fA-F]{8}")
_HEX_DIGITS = re.compile(rb"^[0-9a-fA-F]+$")


def is_hex(path: str) -> bool:
    """Recognise named HEX files and files beginning with a record header."""
    if os.path.splitext(os.fsdecode(path))[1].lower() in _HEX_EXTENSIONS:
        return True
    try:
        with open(path, "rb") as source:
            return bool(_RECORD_HEADER.match(source.read(9)))
    except OSError:
        return False


def parse_load_segments(path: str, flash_ranges) -> list:
    """Parse and validate an Intel HEX image without filling address holes.

    Return flash segments by address followed by RAM segments. Records that
    cross a flash boundary are rejected, as for ELF load segments.
    """
    flash_ranges = list(flash_ranges)
    pending = []
    base = 0
    wrap = None
    has_linear = False
    eof = False
    with open(path, "rb") as source:
        for line_number, line in enumerate(source, 1):
            line = line.rstrip(b"\r\n")

            def invalid(reason):
                raise ValueError("Intel HEX line %d: %s" % (line_number, reason))

            if eof:
                invalid("record after EOF")
            if not line.startswith(b":") or not _HEX_DIGITS.fullmatch(line[1:]):
                invalid("invalid record syntax")
            encoded = line[1:]
            if len(encoded) < 10 or len(encoded) % 2:
                invalid("invalid record length")
            record = bytes.fromhex(encoded.decode("ascii"))
            count = record[0]
            if len(record) != count + 5:
                invalid("byte count does not match record length")
            if sum(record) & 0xff:
                invalid("checksum mismatch")
            address = int.from_bytes(record[1:3], "big")
            kind = record[3]
            data = record[4:-1]
            if kind == 0:
                if data:
                    pending.append((base, address, data, wrap, line_number))
            elif kind == 1:
                if count != 0 or address != 0:
                    invalid("invalid EOF record")
                eof = True
            elif kind in (2, 4):
                if count != 2 or address != 0:
                    invalid("invalid extended address record")
                base = int.from_bytes(data, "big") << (4 if kind == 2 else 16)
                wrap = 0x10000 if kind == 2 else 0x100000000
                has_linear |= kind == 4
            elif kind in (3, 5):
                if count != 4 or address != 0:
                    invalid("invalid start address record")
                has_linear |= kind == 5
            else:
                invalid("unsupported record type 0x%02x" % kind)
    if not eof:
        raise ValueError("Intel HEX file is missing an EOF record")
    if not pending:
        raise ValueError("Intel HEX file contains no data")

    records = []
    for base, address, data, wrap, line_number in pending:
        if wrap is None:
            if has_linear:
                wrap = 0x100000000
            elif address + len(data) > 0x10000:
                raise ValueError(
                    "Intel HEX line %d: ambiguous unextended address wrap" % line_number)
            else:
                wrap = 0x10000
        start = base + address
        first = min(len(data), wrap - (address if wrap == 0x10000 else start))
        pieces = [(start, data[:first])]
        if first < len(data):
            pieces.append((base if wrap == 0x10000 else 0, data[first:]))
        for start, chunk in pieces:
            end = start + len(chunk)
            if any(start >= lo and end <= hi for lo, hi in flash_ranges):
                region = "flash"
            elif any(start < hi and end > lo for lo, hi in flash_ranges):
                raise ValueError(
                    "Intel HEX line %d: data record straddles a flash/RAM boundary"
                    % line_number)
            else:
                region = "ram"
            records.append((start, chunk, region, len(records)))

    # Merge sorted records in place-sized chunks, checking every overlap before
    # returning. A bytearray avoids repeated copies for adjacent short records.
    records.sort(key=lambda item: item[0])
    merged = []
    for start, data, region, order in records:
        if merged and start <= merged[-1][0] + len(merged[-1][1]):
            prev_start, prev_data, prev_region, prev_order = merged[-1]
            overlap = min(len(data), prev_start + len(prev_data) - start)
            if overlap and prev_data[start - prev_start:start - prev_start + overlap] != data[:overlap]:
                raise ValueError("Intel HEX contains conflicting data at overlapping address 0x%x" % start)
            if region == prev_region:
                prev_data.extend(data[overlap:])
                merged[-1] = (prev_start, prev_data, region, min(order, prev_order))
                continue
        merged.append((start, bytearray(data), region, order))
    flash = [(start, bytes(data), region) for start, data, region, _ in merged if region == "flash"]
    ram = [(start, bytes(data), region) for start, data, region, _ in sorted(merged, key=lambda item: item[3]) if region == "ram"]
    return flash + ram
