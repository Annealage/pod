"""pod.podlog against an in-process fake log listener (no hardware), and the
log_file / log_tail wiring on Pod.flash_dut / Pod.erase_dut."""

import socket
import sys
import threading
import time

import pytest

from pod.client import Pod
from pod.podlog import DEFAULT_LOG_PORT, PodLogCapture


HEADER = "# annealage-pod-log v1 boot=%s now_ms=1000"


def send(conn, *lines):
    conn.sendall(("\n".join(lines) + "\n").encode())


class FakeLogServer:
    """Accepts connections and runs handlers[i](conn) for the i-th one (the last
    handler serves every later connection)."""

    def __init__(self, *handlers):
        self.handlers = list(handlers)
        self.accepted = 0
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.port = self._sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            handler = self.handlers[min(self.accepted, len(self.handlers) - 1)]
            self.accepted += 1
            threading.Thread(target=self._handle, args=(handler, conn),
                             daemon=True).start()

    @staticmethod
    def _handle(handler, conn):
        try:
            handler(conn)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self._sock.close()


@pytest.fixture
def serve():
    servers = []

    def make(*handlers):
        srv = FakeLogServer(*handlers)
        servers.append(srv)
        return srv

    yield make
    for srv in servers:
        srv.close()


def wait_for(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def capture(srv, tmp_path, **kw):
    kw.setdefault("retry_delay", 0.05)
    kw.setdefault("settle", 0.05)
    return PodLogCapture(("127.0.0.1", srv.port), "lab", directory=tmp_path, **kw)


def hold(seconds=0.5):
    time.sleep(seconds)


class TestCapture:
    def test_backlog_then_live_lines_reach_file_and_tail(self, serve, tmp_path):
        release = threading.Event()

        def handler(conn):
            send(conn, HEADER % "b1", "1 100 flash.start addr=0",
                 "2 110 flash.erase n=4")
            release.wait(3)
            send(conn, "3 120 flash.done ok=1")
            hold()

        srv = serve(handler)
        with capture(srv, tmp_path) as cap:
            assert wait_for(lambda: cap.last_seq == 2)
            assert cap.boot == "b1"
            assert cap.error is None
            release.set()
            assert wait_for(lambda: cap.last_seq == 3)
            assert cap.lines_since(2) == ["3 120 flash.done ok=1"]
            assert cap.tail(2) == ["2 110 flash.erase n=4",
                                   "3 120 flash.done ok=1"]
        assert cap.path.parent == tmp_path
        assert cap.path.name.startswith("lab-") and cap.path.name.endswith(".log")
        assert cap.path.read_text().splitlines() == [
            HEADER % "b1", "1 100 flash.start addr=0",
            "2 110 flash.erase n=4", "3 120 flash.done ok=1"]

    def test_tail_is_bounded(self, serve, tmp_path):
        def handler(conn):
            send(conn, HEADER % "b1", *["%d %d t" % (i, i) for i in range(1, 11)])
            hold()

        with capture(serve(handler), tmp_path, max_lines=4) as cap:
            assert wait_for(lambda: cap.last_seq == 10)
        assert cap.tail(100) == ["7 7 t", "8 8 t", "9 9 t", "10 10 t"]
        assert len(cap.path.read_text().splitlines()) == 11

    def test_on_line_callback_sees_every_line(self, serve, tmp_path):
        seen = []

        def handler(conn):
            send(conn, HEADER % "b1", "1 1 a")
            hold()

        with capture(serve(handler), tmp_path, on_line=seen.append) as cap:
            assert wait_for(lambda: cap.last_seq == 1)
        assert seen == [HEADER % "b1", "1 1 a"]

    def test_busy_is_retried_until_the_slot_frees(self, serve, tmp_path):
        def busy(conn):
            send(conn, "# busy")

        def free(conn):
            send(conn, HEADER % "b1", "1 1 a")
            hold()

        srv = serve(busy, free)
        with capture(srv, tmp_path) as cap:
            assert wait_for(lambda: cap.last_seq == 1)
            assert cap.error is None
        assert srv.accepted >= 2
        assert "# busy" not in cap.path.read_text()

    def test_busy_listener_sets_error_and_never_raises(self, serve, tmp_path):
        def busy(conn):
            send(conn, "# busy")

        with capture(serve(busy), tmp_path) as cap:
            assert wait_for(lambda: cap.error is not None)
            assert "busy" in cap.error
        assert cap.tail() == []

    def test_connect_refused_sets_error_and_never_raises(self, tmp_path):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        with PodLogCapture(("127.0.0.1", port), "lab", directory=tmp_path) as cap:
            assert wait_for(lambda: cap.finished)
            assert cap.error and "cannot connect" in cap.error
        assert cap.tail() == []
        assert cap.boot is None

    def test_failing_endpoint_resolution_sets_error(self, tmp_path):
        def endpoint():
            raise RuntimeError("no route")

        with PodLogCapture(endpoint, "lab", directory=tmp_path) as cap:
            assert wait_for(lambda: cap.finished)
            assert "no route" in cap.error

    def test_unwritable_directory_keeps_the_in_memory_tail(self, serve, tmp_path):
        blocker = tmp_path / "file"
        blocker.write_text("x")

        def handler(conn):
            send(conn, HEADER % "b1", "1 1 a")
            hold()

        with PodLogCapture(("127.0.0.1", serve(handler).port), "lab",
                           directory=blocker / "sub") as cap:
            assert wait_for(lambda: cap.last_seq == 1)
        assert cap.path is None
        assert cap.tail(1) == ["1 1 a"]

    def test_boot_id_change_is_noted_and_sequence_restarts(self, serve, tmp_path):
        def first(conn):
            send(conn, HEADER % "aaa", "1 10 a", "2 20 b")

        def second(conn):
            send(conn, HEADER % "bbb", "1 5 c")
            hold()

        with capture(serve(first, second), tmp_path) as cap:
            assert wait_for(lambda: cap.boot == "bbb" and cap.last_seq == 1)
        assert cap.boots == ["aaa", "bbb"]
        lines = cap.path.read_text().splitlines()
        assert "# host: pod rebooted, boot aaa -> bbb" in lines
        assert lines.index("1 5 c") > lines.index("# host: pod rebooted, boot aaa -> bbb")

    def test_reconnect_to_the_same_boot_does_not_duplicate(self, serve, tmp_path):
        def first(conn):
            send(conn, HEADER % "aaa", "1 10 a", "# dropped 5", "2 20 b")

        def second(conn):
            send(conn, HEADER % "aaa", "# dropped 5", "1 10 a", "2 20 b",
                 "3 30 c")
            hold()

        with capture(serve(first, second), tmp_path) as cap:
            assert wait_for(lambda: cap.last_seq == 3)
        events = [ln for ln in cap.path.read_text().splitlines()
                  if ln[:1].isdigit()]
        assert events == ["1 10 a", "2 20 b", "3 30 c"]
        assert cap.boots == ["aaa"]
        assert cap.dropped == 5

    def test_dropped_markers_are_summed(self, serve, tmp_path):
        def handler(conn):
            send(conn, HEADER % "b1", "# dropped 3", "4 1 a", "# dropped 2",
                 "7 2 b")
            hold()

        with capture(serve(handler), tmp_path) as cap:
            assert wait_for(lambda: cap.last_seq == 7)
        assert cap.dropped == 5

    def test_disconnect_after_header_leaves_what_was_read(self, serve, tmp_path):
        def handler(conn):
            send(conn, HEADER % "b1", "1 1 a")

        with capture(serve(handler), tmp_path, retry_delay=5.0) as cap:
            assert wait_for(lambda: cap.error == "pod log connection closed")
            assert cap.tail(1) == ["1 1 a"]

    def test_wait_idle_returns_once_the_backlog_has_been_read(self, serve, tmp_path):
        def handler(conn):
            send(conn, HEADER % "b1", "1 1 a", "2 2 b")
            hold(1.0)

        with capture(serve(handler), tmp_path) as cap:
            start = time.monotonic()
            cap.wait_idle(idle=0.1, timeout=3.0)
            assert time.monotonic() - start < 0.9
            assert cap.last_seq == 2

    def test_explicit_path_is_used(self, serve, tmp_path):
        out = tmp_path / "out.log"

        def handler(conn):
            send(conn, HEADER % "b1", "1 1 a")
            hold()

        with PodLogCapture(("127.0.0.1", serve(handler).port), "lab",
                           path=out) as cap:
            assert wait_for(lambda: cap.last_seq == 1)
        assert cap.path == out
        assert out.read_text().splitlines() == [HEADER % "b1", "1 1 a"]


class StubCapture:
    """A capture with canned content, injected through Pod.log_capture."""

    def __init__(self, path, lines, error=None):
        self.path = path
        self.lines = lines
        self.error = error
        self.exited = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.exited = True

    def tail(self, n=40):
        return self.lines[-n:]


class TestPodWiring:
    def _flash_pod(self, monkeypatch, tmp_path, flash_result):
        p = Pod(addr4="10.0.0.1")
        monkeypatch.setattr(p, "_guard_live_attach", lambda keep, force=False: None)
        monkeypatch.setattr(p, "ensure_flm_algo", lambda **kw: {
            "flash_base": 0, "flash_size": 0x10000, "page_size": 256,
            "page_buffer": 256, "sectors": [(0, 0x1000)],
            "timeout_prog_ms": None, "timeout_erase_ms": None,
        })
        monkeypatch.setattr(p, "_flash_image",
                            lambda segments, geometry, flash_ranges, port, verify,
                            mass_erase, elf: dict(flash_result))
        image = tmp_path / "fw.bin"
        image.write_bytes(b"\x00" * 16)
        return p, str(image)

    def _inject(self, monkeypatch, p, stub):
        calls = []

        def log_capture(label=None, **kw):
            calls.append(label)
            return stub

        monkeypatch.setattr(p, "log_capture", log_capture)
        return calls

    def test_failed_flash_carries_log_file_and_last_40_lines(self, monkeypatch, tmp_path):
        p, image = self._flash_pod(
            monkeypatch, tmp_path, {"ok": False, "err": "flash sub-chunk failed"})
        lines = ["%d 0 evt" % i for i in range(1, 101)]
        stub = StubCapture(tmp_path / "x.log", lines, error="late error")
        self._inject(monkeypatch, p, stub)
        res = p.flash_dut(image)
        assert res["ok"] is False
        assert res["err"] == "flash sub-chunk failed"
        assert res["log_file"] == str(tmp_path / "x.log")
        assert res["log_tail"] == lines[-40:]
        assert res["log_error"] == "late error"
        assert stub.exited

    def test_successful_flash_carries_only_log_file(self, monkeypatch, tmp_path):
        p, image = self._flash_pod(
            monkeypatch, tmp_path, {"ok": True, "addr": 0, "bytes": 16})
        stub = StubCapture(tmp_path / "x.log", ["1 0 evt"])
        self._inject(monkeypatch, p, stub)
        res = p.flash_dut(image, verify=False)
        assert res["ok"] is True
        assert res["log_file"] == str(tmp_path / "x.log")
        assert "log_tail" not in res and "log_error" not in res

    def test_capture_log_false_skips_the_capture(self, monkeypatch, tmp_path):
        p, image = self._flash_pod(
            monkeypatch, tmp_path, {"ok": False, "err": "boom"})
        calls = self._inject(monkeypatch, p, StubCapture(None, []))
        res = p.flash_dut(image, capture_log=False)
        assert calls == []
        assert not {"log_file", "log_tail"} & set(res)

    def test_capture_without_a_file_adds_no_log_file(self, monkeypatch, tmp_path):
        p, image = self._flash_pod(
            monkeypatch, tmp_path, {"ok": False, "err": "boom"})
        self._inject(monkeypatch, p, StubCapture(None, [], error="cannot connect"))
        res = p.flash_dut(image)
        assert "log_file" not in res
        assert res["log_tail"] == []
        assert res["log_error"] == "cannot connect"

    def test_exception_propagates_and_the_capture_is_closed(self, monkeypatch, tmp_path):
        p, image = self._flash_pod(monkeypatch, tmp_path, {"ok": True})

        def boom(segments, geometry, flash_ranges, port, verify, mass_erase, elf):
            raise ValueError("bad image")

        monkeypatch.setattr(p, "_flash_image", boom)
        stub = StubCapture(tmp_path / "x.log", [])
        self._inject(monkeypatch, p, stub)
        with pytest.raises(ValueError, match="bad image"):
            p.flash_dut(image)
        assert stub.exited

    def test_failed_erase_carries_log_tail(self, monkeypatch, tmp_path):
        p = Pod(addr4="10.0.0.1")
        monkeypatch.setattr(p, "_guard_live_attach", lambda keep, force=False: None)
        monkeypatch.setattr(p, "_erase_all_on_pod",
                            lambda clkdiv: {"ok": False, "err": "erase failed"})
        stub = StubCapture(tmp_path / "e.log", ["1 0 erase.fail"])
        self._inject(monkeypatch, p, stub)
        res = p.erase_dut()
        assert res["err"] == "erase failed"
        assert res["log_file"] == str(tmp_path / "e.log")
        assert res["log_tail"] == ["1 0 erase.fail"]

    def test_successful_erase_carries_only_log_file(self, monkeypatch, tmp_path):
        p = Pod(addr4="10.0.0.1")
        monkeypatch.setattr(p, "_guard_live_attach", lambda keep, force=False: None)
        monkeypatch.setattr(p, "_erase_all_on_pod",
                            lambda clkdiv: {"ok": True, "ms": 5})
        self._inject(monkeypatch, p, StubCapture(tmp_path / "e.log", ["1 0 x"]))
        res = p.erase_dut()
        assert res == {"ok": True, "ms": 5, "log_file": str(tmp_path / "e.log")}

    def test_real_capture_targets_the_advertised_log_port(self, monkeypatch, tmp_path):
        monkeypatch.undo()      # drop the autouse stub: exercise the real method
        p = Pod(addr4="10.0.0.1")
        p._entry = {"log_port": 9999}
        p.log_label = "lab1"
        cap = p.log_capture(directory=tmp_path)
        assert cap._endpoint() == ("10.0.0.1", 9999)
        assert cap.label == "lab1"

    def test_real_capture_defaults_the_log_port(self, monkeypatch, tmp_path):
        monkeypatch.undo()
        p = Pod(addr4="10.0.0.1")
        cap = p.log_capture(label="x", directory=tmp_path)
        assert cap._endpoint() == ("10.0.0.1", DEFAULT_LOG_PORT)


class TestMcpAndCli:
    def _entry_pod(self, monkeypatch, srv):
        """A Pod whose log capture targets the fake server."""
        monkeypatch.undo()

        def log_capture(self, label=None, **kw):
            kw.setdefault("retry_delay", 0.05)
            return PodLogCapture(("127.0.0.1", srv.port),
                                 label=label or "lab", **kw)

        monkeypatch.setattr(Pod, "log_capture", log_capture)

    def test_pod_log_tool_returns_lines_boot_and_dropped(self, serve, monkeypatch, tmp_path):
        import pod.mcp_server as m

        def handler(conn):
            send(conn, HEADER % "b9", "# dropped 2", "3 1 a", "4 2 b")
            hold(1.0)

        self._entry_pod(monkeypatch, serve(handler))
        monkeypatch.setenv("ANNEALAGE_POD_LOG_DIR", str(tmp_path))
        monkeypatch.setattr(m, "get_pod", lambda label: {"addr4": "10.0.0.1"})
        res = m.handle_pod_log("lab", seconds=0.5, max_lines=2)
        assert res["lines"] == ["3 1 a", "4 2 b"]
        assert res["dropped"] == 2
        assert res["boot"] == "b9"
        assert res["error"] is None
        assert res["log_file"].startswith(str(tmp_path))

    def test_pod_log_tool_reports_an_unreachable_listener(self, monkeypatch, tmp_path):
        import pod.mcp_server as m
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        monkeypatch.undo()
        monkeypatch.setenv("ANNEALAGE_POD_LOG_DIR", str(tmp_path))
        monkeypatch.setattr(m, "get_pod", lambda label: {"addr4": "127.0.0.1",
                                                         "log_port": port})
        res = m.handle_pod_log("lab", seconds=2.0)
        assert res["lines"] == [] and res["boot"] is None
        assert "cannot connect" in res["error"]

    def test_cli_log_prints_backlog_and_exits_on_idle(self, serve, monkeypatch, tmp_path, capsys):
        from pod import cli

        def handler(conn):
            send(conn, HEADER % "b1", "1 1 a", "2 2 b")
            hold(3.0)

        self._entry_pod(monkeypatch, serve(handler))
        monkeypatch.setenv("ANNEALAGE_POD_LOG_DIR", str(tmp_path))
        monkeypatch.setattr(cli, "get_pod", lambda label: {"addr4": "10.0.0.1"})
        out = tmp_path / "cap.log"
        monkeypatch.setattr(sys, "argv", ["pod", "log", "lab", "--tail", "2",
                                          "--out", str(out)])
        assert cli.main() == 0
        assert capsys.readouterr().out.splitlines() == ["1 1 a", "2 2 b"]
        assert out.read_text().splitlines() == [HEADER % "b1", "1 1 a", "2 2 b"]

    def test_cli_log_follow_streams_until_seconds_elapse(self, serve, monkeypatch, tmp_path, capsys):
        from pod import cli

        def handler(conn):
            send(conn, HEADER % "b1", "1 1 a")
            hold(1.0)
            send(conn, "2 2 b")
            hold(1.0)

        self._entry_pod(monkeypatch, serve(handler))
        monkeypatch.setenv("ANNEALAGE_POD_LOG_DIR", str(tmp_path))
        monkeypatch.setattr(cli, "get_pod", lambda label: {"addr4": "10.0.0.1"})
        monkeypatch.setattr(sys, "argv", ["pod", "log", "lab", "--follow",
                                          "--seconds", "1.5"])
        assert cli.main() == 0
        assert capsys.readouterr().out.splitlines() == [
            HEADER % "b1", "1 1 a", "2 2 b"]

    def test_cli_log_fails_when_nothing_could_be_read(self, monkeypatch, tmp_path, capsys):
        from pod import cli
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        monkeypatch.undo()
        monkeypatch.setenv("ANNEALAGE_POD_LOG_DIR", str(tmp_path))
        monkeypatch.setattr(cli, "get_pod", lambda label: {"addr4": "127.0.0.1",
                                                           "log_port": port})
        monkeypatch.setattr(sys, "argv", ["pod", "log", "lab"])
        assert cli.main() == 1
        assert "cannot connect" in capsys.readouterr().err

    def test_cli_flash_no_log_flag_reaches_the_backend(self, monkeypatch):
        from pod import cli
        seen = {}

        class Backend:
            def flash_dut(self, image, **kw):
                seen.update(kw)
                return {"ok": True}

        monkeypatch.setattr(cli, "get_pod", lambda label: {"addr4": "10.0.0.1"})
        monkeypatch.setattr(cli, "debug_backend", lambda entry: Backend())
        monkeypatch.setattr(sys, "argv", ["pod", "dut", "flash", "lab", "fw.bin",
                                          "--no-log"])
        assert cli.main() == 0
        assert seen["capture_log"] is False
        monkeypatch.setattr(sys, "argv", ["pod", "dut", "flash", "lab", "fw.bin"])
        assert cli.main() == 0
        assert seen["capture_log"] is True
