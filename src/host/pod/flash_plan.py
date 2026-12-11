"""Plan sector-safe flash writes without copying image data."""

from bisect import bisect_right

from .elf_loader import validate_nonconflicting


_ADDRESS_END = 1 << 32


def plan_sectors(segments, geometry, flash_ranges=None):
    """Return touched physical sectors and ordered references into segments.

    A piece is (sector offset, segment index, segment offset, length).
    Overlapping pieces must contain identical bytes.
    """
    base = geometry["flash_base"]
    size = geometry["flash_size"]
    page = geometry["page_size"]
    if (not isinstance(base, int) or not isinstance(size, int)
            or not isinstance(page, int) or base < 0 or size <= 0 or page <= 0
            or base + size > _ADDRESS_END):
        raise ValueError("invalid flash geometry")

    runs = geometry.get("sectors")
    if runs is None:
        runs = [(0, page)]
    else:
        runs = list(runs)
    if not runs:
        raise ValueError("empty sector map")
    for i, (offset, sector_size) in enumerate(runs):
        if (not isinstance(offset, int) or not isinstance(sector_size, int)
                or offset < 0 or offset >= size or sector_size <= 0
                or (i == 0 and offset != 0)):
            raise ValueError("invalid sector map")
        end = runs[i + 1][0] if i + 1 < len(runs) else size
        if not isinstance(end, int) or end <= offset or (end - offset) % sector_size:
            raise ValueError("invalid sector run transition or flash size")
    offsets = [run[0] for run in runs]

    ranges = None if flash_ranges is None else list(flash_ranges)
    if ranges is not None:
        for lo, hi in ranges:
            if (not isinstance(lo, int) or not isinstance(hi, int)
                    or lo < 0 or lo >= hi or hi > _ADDRESS_END):
                raise ValueError("invalid declared flash range")

    validate_nonconflicting(segments)

    sectors = {}
    for index, (addr, data, region) in enumerate(segments):
        if region == "ram":
            continue
        if region != "flash":
            raise ValueError("unknown segment region")
        length = len(data)
        if not isinstance(addr, int) or addr < base or addr + length > base + size:
            raise ValueError("flash segment outside algorithm geometry")
        pos = addr
        end = addr + length
        while pos < end:
            run_offset, sector_size = runs[bisect_right(offsets, pos - base) - 1]
            sector_addr = base + run_offset + ((pos - base - run_offset) // sector_size) * sector_size
            sector_end = sector_addr + sector_size
            if ranges is not None and not any(lo <= sector_addr and sector_end <= hi
                                              for lo, hi in ranges):
                raise ValueError("sector outside declared flash ranges")
            piece_end = min(end, sector_end)
            sector = sectors.setdefault(sector_addr, {
                "addr": sector_addr, "size": sector_size, "pieces": [],
            })
            sector["pieces"].append((pos - sector_addr, index, pos - addr, piece_end - pos))
            pos = piece_end

    result = []
    for sector in sorted(sectors.values(), key=lambda item: item["addr"]):
        covered = 0
        for offset, _, _, length in sorted(sector["pieces"]):
            if offset > covered:
                break
            covered = max(covered, offset + length)
        sector["complete"] = covered == sector["size"]
        result.append(sector)
    return result
