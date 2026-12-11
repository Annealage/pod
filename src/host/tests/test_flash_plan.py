"""Sector planning and reconstruction for flash image transactions."""

import pytest

from pod.flash_plan import plan_sectors


def geometry(base=0, size=0x4000, page=0x1000, sectors=None):
    return {"flash_base": base, "flash_size": size, "page_size": page,
            "sectors": sectors}


def reconstruct(plan, segments, memory, base=0):
    reads = []
    erased = []
    for sector in plan:
        start = sector["addr"] - base
        end = start + sector["size"]
        assert 0 <= start < end <= len(memory)
        if sector["complete"]:
            data = bytearray(b'\xff' * sector["size"])
        else:
            reads.append(sector["addr"])
            data = bytearray(memory[start:end])
        for offset, index, source_offset, length in sector["pieces"]:
            data[offset:offset + length] = segments[index][1][source_offset:source_offset + length]
        assert sector["addr"] not in erased
        erased.append(sector["addr"])
        memory[start:end] = b'\xff' * sector["size"]
        memory[start:end] = data
    return reads, erased


def test_arch_mix_shared_sectors_preserve_gaps():
    base = 0x60000000
    # Four load fragments share two physical 4 KiB QSPI sectors.
    segments = [(base + 0x100, b'A' * 0x300, 'flash'),
                (base + 0x800, b'B' * 0x100, 'flash'),
                (base + 0x1100, b'C' * 0x200, 'flash'),
                (base + 0x1800, b'D' * 0x100, 'flash')]
    plan = plan_sectors(segments, geometry(base, 0x800000))
    assert plan == [
        {"addr": base, "size": 0x1000, "pieces": [(0x100, 0, 0, 0x300), (0x800, 1, 0, 0x100)], "complete": False},
        {"addr": base + 0x1000, "size": 0x1000, "pieces": [(0x100, 2, 0, 0x200), (0x800, 3, 0, 0x100)], "complete": False},
    ]
    original = bytearray((i % 251 for i in range(0x2000)))
    memory = original[:]
    reads, erased = reconstruct(plan, segments, memory, base)
    expected = original[:]
    for addr, data, _ in segments:
        expected[addr - base:addr - base + len(data)] = data
    assert reads == erased == [base, base + 0x1000]
    assert memory == expected


def test_identical_overlaps_and_adjacent_pieces_cover_sector():
    segments = [(0, b'abcdefgh', 'flash'), (4, b'efgh', 'flash'),
                (8, b'ijklmnop', 'flash'), (2, b'cd', 'flash'),
                (0x20000000, b'ram', 'ram')]
    plan = plan_sectors(segments, geometry(size=16, page=16))
    assert plan == [{"addr": 0, "size": 16, "pieces": [
        (0, 0, 0, 8), (4, 1, 0, 4), (8, 2, 0, 8), (2, 3, 0, 2)],
        "complete": True}]
    memory = bytearray(b'\xaa' * 16)
    reads, erased = reconstruct(plan, segments, memory)
    assert reads == []
    assert erased == [0]
    assert memory == b'abcdefghijklmnop'


def test_conflicting_overlaps_are_rejected():
    segments = [(0xffc, b'abcdefgh', 'flash'), (0x1000, b'efXh', 'flash')]
    with pytest.raises(ValueError, match='1002'):
        plan_sectors(segments, geometry(size=0x2000))


def test_nonuniform_large_sector_and_crossing_boundaries():
    geom = geometry(base=0x8000000, size=0x40000, page=0x1000,
                    sectors=[(0, 0x4000), (0x10000, 0x10000), (0x20000, 0x20000)])
    base = geom['flash_base']
    segments = [(base + 0xfff0, b'x' * 32, 'flash'),
                (base + 0x20000, b'y' * 0x20000, 'flash')]
    plan = plan_sectors(segments, geom)
    assert plan == [
        {"addr": base + 0xc000, "size": 0x4000, "pieces": [(0x3ff0, 0, 0, 16)], "complete": False},
        {"addr": base + 0x10000, "size": 0x10000, "pieces": [(0, 0, 16, 16)], "complete": False},
        {"addr": base + 0x20000, "size": 0x20000, "pieces": [(0, 1, 0, 0x20000)], "complete": True},
    ]
    memory = bytearray(b'\xaa' * 0x40000)
    reads, erased = reconstruct(plan, segments, memory, base)
    assert reads == [base + 0xc000, base + 0x10000]
    assert erased == [base + 0xc000, base + 0x10000, base + 0x20000]
    assert memory[:0xc000] == b'\xaa' * 0xc000
    assert memory[0xc000:0x10000] == b'\xaa' * 0x3ff0 + b'x' * 16
    assert memory[0x10000:0x20000] == b'x' * 16 + b'\xaa' * (0x10000 - 16)
    assert memory[0x20000:] == b'y' * 0x20000


def test_declared_range_must_contain_entire_touched_sector():
    geom = geometry(size=0x2000)
    segments = [(0x1800, b'x', 'flash')]
    assert plan_sectors(segments, geom, [(0x1000, 0x2000)])[0]['addr'] == 0x1000
    with pytest.raises(ValueError):
        plan_sectors(segments, geom, [(0x1800, 0x2000)])
    with pytest.raises(ValueError):
        plan_sectors(segments, geom, [])
    with pytest.raises(ValueError):
        plan_sectors([(0x1fff, b'xx', 'flash')], geom)


@pytest.mark.parametrize('geom', [
    geometry(size=0), geometry(page=0), geometry(size=0x1800),
    geometry(sectors=[]), geometry(sectors=[(0x1000, 0x1000)]),
    geometry(sectors=[(0, 0)]), geometry(sectors=[(0, 0x1000), (0x1800, 0x800)]),
    geometry(sectors=[(0, 0x1000), (0x1000, 0x1000), (0x1000, 0x1000)]),
    geometry(base=0xfffff000, size=0x2000),
])
def test_invalid_geometry_rejected_even_without_flash_segments(geom):
    with pytest.raises(ValueError):
        plan_sectors([(0, b'ram', 'ram')], geom)


def test_empty_and_unsorted_segments():
    segments = [(0x1001, b'b', 'flash'), (1, b'a', 'flash'), (2, b'', 'flash')]
    plan = plan_sectors(segments, geometry(size=0x2000))
    assert [(s['addr'], s['pieces']) for s in plan] == [
        (0, [(1, 1, 0, 1)]), (0x1000, [(1, 0, 0, 1)])]
