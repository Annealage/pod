"""Intel HEX parsing and format detection regressions."""

import pytest

from pod.ihex_loader import is_hex, parse_load_segments


def record(kind, address=0, data=b""):
    payload = bytes([len(data), address >> 8, address & 0xff, kind]) + data
    return b":" + (payload + bytes([-sum(payload) & 0xff])).hex().upper().encode() + b"\n"


def image(tmp_path, *lines, name="image.hex"):
    path = tmp_path / name
    path.write_bytes(b"".join(lines))
    return path


def test_extended_addresses_metadata_and_holes(tmp_path):
    path = image(tmp_path,
                 record(4, data=b"\x08\x00"), record(0, 0x100, b"abc"),
                 record(0, 0x103, b"de"), record(0, 0x110, b"z"),
                 record(3, data=b"\x00\x01\x00\x02"),
                 record(2, data=b"\x10\x00"), record(0, 4, b"ram"),
                 record(5, data=b"\x08\x00\x01\x00"), record(1))
    assert parse_load_segments(path, [(0x08000000, 0x09000000)]) == [
        (0x08000100, b"abcde", "flash"), (0x08000110, b"z", "flash"),
        (0x10004, b"ram", "ram")]


def test_extended_address_switching_and_crlf_lowercase(tmp_path):
    contents = b"".join([record(2, data=b"\x12\x34"), record(0, 1, b"a"),
                         record(4, data=b"\x00\x02"), record(0, 2, b"b"),
                         record(2, data=b"\x00\x01"), record(0, 3, b"c"),
                         record(1)]).lower().replace(b"\n", b"\r\n")
    path = image(tmp_path, contents)
    assert parse_load_segments(path, []) == [(0x12341, b"a", "ram"),
                                             (0x20002, b"b", "ram"),
                                             (0x13, b"c", "ram")]


def test_overlaps_and_coalescing(tmp_path):
    path = image(tmp_path, record(0, 4, b"ef"), record(0, 0, b"abcd"),
                 record(0, 2, b"cde"), record(0, 0, b"abcdef"), record(1))
    assert parse_load_segments(path, [(0, 100)]) == [(0, b"abcdef", "flash")]
    path = image(tmp_path, record(0, 0, b"abc"), record(0, 2, b"Xd"), record(1))
    with pytest.raises(ValueError, match="conflicting"):
        parse_load_segments(path, [(0, 100)])


@pytest.mark.parametrize("contents", [
    b"", b"garbage\n", b":00000001FE\n", b":0100000000\n",
    b":GG000001FF\n", b":00000001FFF\n", record(0, data=b"x"),
    record(0, data=b"x") + record(1) + record(1),
    record(1), record(0, data=b"x") + record(1, address=1),
    record(2, data=b"x") + record(1), record(4, address=1, data=b"xx") + record(1),
    record(3, data=b"xx") + record(1), record(5, address=1, data=b"xxxx") + record(1),
    record(6) + record(1),
])
def test_invalid_images(tmp_path, contents):
    with pytest.raises(ValueError, match="Intel HEX"):
        parse_load_segments(image(tmp_path, contents), [])


def test_address_boundary_and_flash_boundary(tmp_path):
    path = image(tmp_path, record(4, data=b"\xff\xff"),
                 record(0, 0xffff, b"x"), record(1))
    assert parse_load_segments(path, []) == [(0xffffffff, b"x", "ram")]
    path = image(tmp_path, record(0, 0xff, b"xy"), record(1))
    with pytest.raises(ValueError, match="boundary"):
        parse_load_segments(path, [(0x100, 0x200)])


@pytest.mark.parametrize(("prefix", "reset", "base", "last"), [
    (record(2, data=b"\x12\x34"), b"", 0x12340, 0x2233f),
    (record(4, data=b"\xff\xff"), record(4, data=b"\x00\x00"), 0, 0xffffffff),
])
def test_wrapping_records_and_overlaps(tmp_path, prefix, reset, base, last):
    wrapped = record(0, 0xffff, b"abc")
    path = image(tmp_path, prefix, wrapped, reset, record(0, 0, b"bc"), record(1))
    assert parse_load_segments(path, [(0, 0x100000000)]) == [
        (base, b"bc", "flash"), (last, b"a", "flash")]
    path = image(tmp_path, prefix, wrapped, reset, record(0, 0, b"bX"), record(1))
    with pytest.raises(ValueError, match="conflicting"):
        parse_load_segments(path, [(0, 0x100000000)])


@pytest.mark.parametrize(("before", "after"), [
    (record(5, data=b"\x00" * 4), b""),
    (b"", record(5, data=b"\x00" * 4)),
    (b"", record(4, data=b"\x00\x01")),
    (record(3, data=b"\x00" * 4), record(5, data=b"\x00" * 4)),
])
def test_initial_linear_mode_is_inferred_from_whole_file(tmp_path, before, after):
    path = image(tmp_path, before, record(0, 0xffff, b"ab"), after, record(1))
    assert parse_load_segments(path, [(0, 0x20000)]) == [(0xffff, b"ab", "flash")]


@pytest.mark.parametrize("suffix", [
    b"", record(3, data=b"\x00" * 4), record(2, data=b"\x00\x00"),
])
def test_ambiguous_initial_wrap_is_rejected(tmp_path, suffix):
    path = image(tmp_path, record(0, 0xffff, b"ab"), suffix, record(1))
    with pytest.raises(ValueError, match="ambiguous"):
        parse_load_segments(path, [])


def test_detection(tmp_path):
    for extension in ("hex", "HEX", "ihex", "ihx"):
        assert is_hex(image(tmp_path, b"broken", name="bad." + extension))
    assert is_hex(image(tmp_path, record(0, data=b"x"), name="renamed.bin"))
    assert is_hex(image(tmp_path, record(1), name="unnamed"))
    assert not is_hex(image(tmp_path, b":\x00\x01random", name="binary.bin"))
    assert not is_hex(image(tmp_path, b"\x7fELF", name="image.elf"))
    assert not is_hex(tmp_path / "missing.bin")
