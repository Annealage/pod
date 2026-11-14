"""Host-side unit tests for the on-pod debug event log (annealage_pod.diaglog):
ring wrap, repeat collapsing, and the non-blocking reader drain contract."""

import os
import sys

import pytest

_MPY = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "mpy"))
if _MPY not in sys.path:
    sys.path.insert(0, _MPY)

from annealage_pod import diaglog  # noqa: E402


class FakeReader:
    """Non-blocking socket stand-in: accepts at most `room` bytes per send and
    raises EAGAIN when `room` is 0."""

    def __init__(self, room=1 << 20):
        self.room = room
        self.data = b""
        self.closed = False

    def send(self, b):
        if self.room == 0:
            raise OSError(11, "EAGAIN")
        n = min(self.room, len(b))
        self.data += b[:n]
        return n

    def setblocking(self, flag):
        pass

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _fresh():
    diaglog.clear()
    diaglog._cli = None
    yield
    diaglog.clear()
    diaglog._cli = None


def test_tail_is_chronological_and_numbered():
    for i in range(3):
        diaglog.log("ev", i=i)
    lines = diaglog.tail(10)
    assert [ln.split()[0] for ln in lines] == ["0", "1", "2"]
    assert lines[2].endswith("ev i=2")


def test_ring_overrun_keeps_newest():
    for i in range(diaglog._N + 10):
        diaglog.log("ev", i=i)
    lines = diaglog.tail(diaglog._N + 50)
    assert len(lines) == diaglog._N
    assert lines[-1].endswith("i=%d" % (diaglog._N + 9))


def test_identical_events_collapse_with_count():
    for _ in range(5):
        diaglog.log("swd_err", msg="ack=7")
    diaglog.log("other")
    lines = diaglog.tail(10)
    assert len(lines) == 3
    assert lines[1].endswith("repeat n=4")


def test_attach_replays_backlog_after_header():
    diaglog.log("a")
    diaglog.log("b")
    r = FakeReader()
    diaglog._attach(r)
    out = r.data.decode().splitlines()
    assert out[0].startswith("# annealage-pod-log v1 boot=")
    assert out[1].endswith(" a") and out[2].endswith(" b")


def test_reader_that_falls_behind_gets_dropped_marker_not_stall():
    r = FakeReader(room=0)           # attach with a full socket: nothing sent
    diaglog._attach(r)
    for i in range(diaglog._N + 20):
        diaglog.log("ev", i=i)
    assert r.data == b""             # logging never blocked on the reader
    r.room = 1 << 20
    for _ in range(10):
        diaglog.drain()
    text = r.data.decode()
    assert "# dropped" in text
    assert text.rstrip().endswith("i=%d" % (diaglog._N + 19))


def test_partial_send_resumes_without_loss_or_duplication():
    diaglog.log("a")
    diaglog.log("b")
    r = FakeReader(room=7)
    diaglog._attach(r)
    for _ in range(50):
        diaglog.drain()
    lines = r.data.decode().splitlines()
    assert [ln.split()[-1] for ln in lines[1:]] == ["a", "b"]


def test_send_error_detaches_reader():
    class Dead(FakeReader):
        def send(self, b):
            raise OSError(32, "EPIPE")

    r = Dead()
    diaglog._attach(r)
    diaglog.log("x")
    diaglog.drain()
    assert diaglog._cli is None and r.closed


def test_reader_reset_is_detected_while_idle():
    class Reset(FakeReader):
        def recv(self, n):
            raise OSError(104, "ECONNRESET")

    class Quiet(FakeReader):
        def recv(self, n):
            raise OSError(11, "EAGAIN")

    diaglog._cli = Reset()
    assert diaglog._reader_gone() is True
    diaglog._cli = Quiet()
    assert diaglog._reader_gone() is False


def test_exc_logs_the_raising_call_site():
    def where_it_fails():
        raise ValueError("boom")
    try:
        where_it_fails()
    except ValueError as e:
        diaglog.exc("x_exc", e)
    lines = diaglog.tail(20)
    assert any("x_exc" in ln and "ValueError" in ln for ln in lines)
    assert any(" tb " in ln and "where_it_fails" in ln for ln in lines)
