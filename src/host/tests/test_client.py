"""Tests for pod.client - argv construction and subprocess injection."""

import os
import subprocess
import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock

from pod.client import Pod, PodExecError


ADDRESS = "192.168.0.121"
PORT = 8266
CONNECT_TARGET = f"socket://{ADDRESS}:{PORT}"


@pytest.fixture
def pod():
    """Pod instance with default (real) runner - tests must not invoke it."""
    return Pod(address=ADDRESS, repl_port=PORT)


@pytest.fixture
def fake_runner():
    """A mock subprocess.run replacement that returns a configurable result."""
    mock = MagicMock()
    mock.return_value = MagicMock(stdout="ok\n", returncode=0)
    return mock


@pytest.fixture
def pod_fake(fake_runner):
    """Pod instance with injected fake runner.

    caller is pinned rather than left to the real resolve_caller() (which
    depends on the environment running the tests), so any test asserting on
    the caller= the SWD guard sees embedded in a generated exec is
    deterministic.
    """
    p = Pod(address=ADDRESS, repl_port=PORT, runner=fake_runner)
    p.caller = "test-caller"
    return p


def _norm(argv):
    """argv with the ampremote path reduced to its basename.

    _argv resolves the CLI next to sys.executable when one is installed there
    (a venv or uv tool install), so the leading element is layout-dependent.
    These tests cover argument construction, not which copy gets found.
    """
    return [os.path.basename(argv[0])] + list(argv[1:])


class TestArgvConstruction:
    def test_exec_argv(self, pod):
        argv = pod._argv("exec", "print(1)")
        assert _norm(argv) == ["ampremote", "connect", CONNECT_TARGET, "exec", "print(1)"]

    def test_eval_argv(self, pod):
        argv = pod._argv("eval", "1+1")
        assert _norm(argv) == ["ampremote", "connect", CONNECT_TARGET, "eval", "1+1"]

    def test_cp_argv(self, pod):
        # cp goes through fs cp
        argv = pod._argv("fs", "cp", "./main.py", ":main.py")
        assert _norm(argv) == ["ampremote", "connect", CONNECT_TARGET, "fs", "cp", "./main.py", ":main.py"]

    def test_mount_argv(self, pod):
        argv = pod._argv("mount", "/home/user/firmware")
        assert _norm(argv) == ["ampremote", "connect", CONNECT_TARGET, "mount", "/home/user/firmware"]

    def test_repl_argv(self, pod):
        argv = pod._argv("repl")
        assert _norm(argv) == ["ampremote", "connect", CONNECT_TARGET, "repl"]

    def test_connect_target_format(self, pod):
        # Verify the socket:// URI is formed correctly
        argv = pod._argv("exec", "x")
        assert argv[2] == CONNECT_TARGET

    def test_different_port(self):
        p = Pod(address="10.0.0.1", repl_port=9000)
        argv = p._argv("repl")
        assert argv[2] == "socket://10.0.0.1:9000"


class TestExecWithFakeRunner:
    def test_exec_calls_runner(self, pod_fake, fake_runner):
        pod_fake.exec("print('hello')")
        fake_runner.assert_called_once()

    def test_exec_argv_passed_to_runner(self, pod_fake, fake_runner):
        pod_fake.exec("print('hello')")
        call_argv = fake_runner.call_args[0][0]
        assert os.path.basename(call_argv[0]) == "ampremote"
        assert call_argv[3] == "exec"
        assert call_argv[4] == "print('hello')"

    def test_exec_returns_stdout(self, pod_fake, fake_runner):
        fake_runner.return_value.stdout = "hello\n"
        result = pod_fake.exec("print('hello')")
        assert result == "hello\n"

    def test_exec_passes_capture_output(self, pod_fake, fake_runner):
        pod_fake.exec("x")
        kwargs = fake_runner.call_args[1]
        assert kwargs.get("capture_output") is True
        assert kwargs.get("text") is True

    def test_cp_calls_runner(self, pod_fake, fake_runner):
        pod_fake.cp("./main.py", ":main.py")
        fake_runner.assert_called_once()
        call_argv = fake_runner.call_args[0][0]
        assert "fs" in call_argv
        assert "cp" in call_argv

    def test_eval_calls_runner(self, pod_fake, fake_runner):
        fake_runner.return_value.stdout = "2\n"
        result = pod_fake.eval("1+1")
        call_argv = fake_runner.call_args[0][0]
        assert call_argv[3] == "eval"
        assert result == "2\n"


class TestDutOps:
    def test_reset_dut_invokes_reset(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'mode': 'sysreset'}\n", returncode=0)
        result = pod_fake.reset_dut()
        calls = [c.args[0] for c in fake_runner.call_args_list]
        assert any("o.reset" in " ".join(c) for c in calls)
        assert result.get("ok") is True

    def test_dump_stream_cmd(self):
        cmd = Pod._dump_stream_cmd(0x1000, 256, 3334)
        assert "dump_stream" in cmd
        assert "256" in cmd
        assert "port=3334" in cmd
        assert str(0x1000) in cmd

    def test_gdb_serve_cmd(self):
        cmd = Pod._gdb_serve_cmd(3335, True)
        assert "gdb_serve" in cmd
        assert "port=3335" in cmd
        assert "reset_halt=True" in cmd

    def test_gdb_serve_cmd_no_reset_halt(self):
        cmd = Pod._gdb_serve_cmd(3335, False)
        assert "reset_halt=False" in cmd


class TestResolveRegsel:
    def test_names(self):
        from pod.client import _resolve_regsel
        assert _resolve_regsel("pc") == 15
        assert _resolve_regsel("SP") == 13
        assert _resolve_regsel("r0") == 0
        assert _resolve_regsel("xpsr") == 16

    def test_ints_passthrough(self):
        from pod.client import _resolve_regsel
        assert _resolve_regsel(7) == 7
        assert _resolve_regsel("18") == 18  # numeric strings -> int()

    def test_unknown_name_raises(self):
        from pod.client import _resolve_regsel
        with pytest.raises(ValueError):
            _resolve_regsel("banana")

    def test_out_of_range_raises(self):
        from pod.client import _resolve_regsel
        for bad in (19, -1, "99", "0x40"):
            with pytest.raises(ValueError):
                _resolve_regsel(bad)


class TestDutProtectRanges:
    def test_floor_only_when_undeclared(self):
        from pod.registry import dut_protect_ranges, CORTEX_M_SRAM_BASE
        assert dut_protect_ranges({}) == [[0, CORTEX_M_SRAM_BASE]]
        assert dut_protect_ranges(None) == [[0, CORTEX_M_SRAM_BASE]]

    def test_low_flash_subsumed_by_floor(self):
        # nRF52 / RP2350 flash sits below the SRAM base -> not appended
        from pod.registry import dut_protect_ranges, CORTEX_M_SRAM_BASE
        e = {"dut": {"flash_base": 0x10000000, "flash_size": 0x200000}}
        assert dut_protect_ranges(e) == [[0, CORTEX_M_SRAM_BASE]]

    def test_high_flash_appended(self):
        from pod.registry import dut_protect_ranges, CORTEX_M_SRAM_BASE
        e = {"dut": {"flash_base": 0x60000000, "flash_size": 0x100000}}
        assert dut_protect_ranges(e) == [[0, CORTEX_M_SRAM_BASE],
                                         [0x60000000, 0x60100000]]


class TestWriteMemProtect:
    def test_refuses_overlap_before_roundtrip(self, pod_fake, fake_runner):
        result = pod_fake.write_mem(0x1000, b"\xaa\xbb", protect=[[0, 0x20000000]])
        assert result["ok"] is False and "write-protected" in result["err"]
        fake_runner.assert_not_called()

    def test_allows_ram_and_encodes_protect(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'addr': 536870912, 'length': 2}\n", returncode=0)
        pod_fake.write_mem(0x20000000, b"\xaa\xbb", protect=[[0, 0x20000000]])
        code = fake_runner.call_args[0][0][4]
        assert "protect=[[0, 536870912]]" in code

    def test_read_mem_length_out_of_range_raises(self, pod):
        with pytest.raises(ValueError):
            pod.read_mem(0x20000000, 5000)

    def test_write_mem_oversize_raises(self, pod):
        with pytest.raises(ValueError):
            pod.write_mem(0x20000000, b"\x00" * 5000)


class TestDutDebugPeek:
    @staticmethod
    def _code(fake_runner):
        # exec argv is [ampremote, connect, target, exec, <code>]
        return fake_runner.call_args[0][0][4]

    def test_halt_code_and_result(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'halted': True, 'dhcsr': 131072}\n",
            returncode=0)
        result = pod_fake.halt_dut()
        assert "o.halt(caller='test-caller')" in self._code(fake_runner)
        assert result["ok"] is True and result["halted"] is True

    def test_resume_code(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'halted': False}\n", returncode=0)
        result = pod_fake.resume_dut()
        assert "o.resume(caller='test-caller')" in self._code(fake_runner)
        assert result["halted"] is False

    def test_read_reg_by_name_resolves_regsel(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'regsel': 15, 'value': 268439552}\n",
            returncode=0)
        result = pod_fake.read_reg("pc")
        assert "o.read_reg(15, caller='test-caller')" in self._code(fake_runner)
        assert result["value"] == 268439552

    def test_read_reg_by_int(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'regsel': 0, 'value': 1}\n", returncode=0)
        pod_fake.read_reg(0)
        assert "o.read_reg(0, caller='test-caller')" in self._code(fake_runner)

    def test_read_reg_not_halted(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': False, 'err': 'core is running; halt() it first'}\n",
            returncode=0)
        result = pod_fake.read_reg("pc")
        assert result["ok"] is False

    def test_write_reg_masks_and_resolves(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'regsel': 13, 'value': 536887296}\n",
            returncode=0)
        pod_fake.write_reg("sp", 0x20004000)
        code = self._code(fake_runner)
        assert "o.write_reg(13, %d, caller='test-caller')" % 0x20004000 in code

    def test_read_mem_code_and_hex(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'addr': 536870912, 'length': 4, "
                   "'hex': 'deadbeef'}\n", returncode=0)
        result = pod_fake.read_mem(0x20000000, 4)
        assert ("o.read_mem(%d, 4, caller='test-caller')" % 0x20000000
                in self._code(fake_runner))
        assert result["hex"] == "deadbeef"

    def test_write_mem_from_bytes_hexlifies(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'addr': 536870912, 'length': 4}\n",
            returncode=0)
        pod_fake.write_mem(0x20000000, b"\xde\xad\xbe\xef")
        code = self._code(fake_runner)
        assert ("o.write_mem(%d, 'deadbeef', protect=None, caller='test-caller')"
                % 0x20000000 in code)

    def test_write_mem_accepts_hex_string(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'addr': 536870912, 'length': 2}\n",
            returncode=0)
        pod_fake.write_mem(0x20000000, "beef")
        assert ("o.write_mem(%d, 'beef', protect=None, caller='test-caller')"
                % 0x20000000 in self._code(fake_runner))


class TestMcpDutDebugPeek:
    def _fake_pod(self, monkeypatch):
        import pod.mcp_server as m
        monkeypatch.setattr(m, "get_pod", lambda label: {"addr4": "10.0.0.1"})
        calls = {}

        class FakePod:
            def halt_dut(self, keep_attached=False, force=False):
                calls["halt"] = keep_attached
                return {"ok": True, "halted": True, "dhcsr": 0x20000}

            def resume_dut(self):
                calls["resume"] = True
                return {"ok": True, "halted": False}

            def read_reg(self, reg):
                calls["read_reg"] = reg
                return {"ok": True, "regsel": 15, "value": 0x1000}

            def write_reg(self, reg, value):
                calls["write_reg"] = (reg, value)
                return {"ok": True, "regsel": 13, "value": value}

            def read_mem(self, addr, length):
                calls["read_mem"] = (addr, length)
                return {"ok": True, "addr": addr, "length": length, "hex": "00"}

            def write_mem(self, addr, data, protect=None):
                calls["write_mem"] = (addr, data)
                calls["write_mem_protect"] = protect
                return {"ok": True, "addr": addr, "length": 1}

        monkeypatch.setattr(m.Pod, "from_entry",
                            classmethod(lambda cls, e: FakePod()))
        return m, calls

    def test_halt_resume(self, monkeypatch):
        m, calls = self._fake_pod(monkeypatch)
        assert m.handle_dut_halt("x")["halted"] is True
        assert m.handle_dut_resume("x")["halted"] is False
        assert "halt" in calls and calls["resume"]

    def test_read_write_reg(self, monkeypatch):
        m, calls = self._fake_pod(monkeypatch)
        assert m._read_reg("x", "pc")["value"] == 0x1000
        m._write_reg("x", "sp", 0x20004000)
        assert calls["read_reg"] == "pc"
        assert calls["write_reg"] == ("sp", 0x20004000)

    def test_read_write_mem(self, monkeypatch):
        m, calls = self._fake_pod(monkeypatch)
        m._read_mem_inline("x", 0x20000000, 16)
        m._write_mem("x", 0x20000000, "deadbeef")
        assert calls["read_mem"] == (0x20000000, 16)
        assert calls["write_mem"] == (0x20000000, "deadbeef")


class TestUsbipAttach:
    def test_attach_flow(self, pod, monkeypatch):
        import pod.usbip as u
        calls = {}
        monkeypatch.setattr(u, "ensure_server", lambda p: calls.setdefault("ensure", True))
        monkeypatch.setattr(u, "list_remote",
                            lambda host: [{"busid": "1-1", "vid": "f055", "pid": "9802"}])
        monkeypatch.setattr(u, "attach",
                            lambda host, busid: calls.setdefault("attach", (host, busid)))
        monkeypatch.setattr(u, "serial_devices", lambda: set())
        monkeypatch.setattr(u, "wait_for_new_tty", lambda before: "/dev/ttyACM1")
        dev = pod.usbip_attach()
        assert dev == {"busid": "1-1", "vid": "f055", "pid": "9802",
                       "tty": "/dev/ttyACM1"}
        assert calls["ensure"] is True
        assert calls["attach"][1] == "1-1"

    def test_attach_no_device_raises(self, pod, monkeypatch):
        import pod.usbip as u
        monkeypatch.setattr(u, "ensure_server", lambda p: None)
        monkeypatch.setattr(u, "list_remote", lambda host: [])
        monkeypatch.setattr(pod, "reprobe_dut", lambda: {"ok": True, "mounted": 0})
        with pytest.raises(RuntimeError):
            pod.usbip_attach()

    def test_attach_reprobes_then_succeeds(self, pod, monkeypatch):
        """An empty first export triggers reprobe_dut, and the retry finds the
        DUT (the mounted-but-unexportable / warm-reset recovery path)."""
        import pod.usbip as u
        calls = {"list": 0, "reprobe": 0}

        def _list(host):
            calls["list"] += 1
            return [] if calls["list"] == 1 else [
                {"busid": "1-1", "vid": "f055", "pid": "9802"}]

        def _reprobe():
            calls["reprobe"] += 1
            return {"ok": True, "mounted": 2}

        monkeypatch.setattr(u, "ensure_server", lambda p: None)
        monkeypatch.setattr(u, "list_remote", _list)
        monkeypatch.setattr(u, "attach", lambda host, busid: None)
        monkeypatch.setattr(u, "serial_devices", lambda: set())
        monkeypatch.setattr(u, "wait_for_new_tty", lambda before: "/dev/ttyACM1")
        monkeypatch.setattr(pod, "reprobe_dut", _reprobe)
        dev = pod.usbip_attach()
        assert dev["busid"] == "1-1" and dev["tty"] == "/dev/ttyACM1"
        assert calls["reprobe"] == 1 and calls["list"] == 2

    def test_reprobe_dut_parses_result(self, pod, monkeypatch):
        monkeypatch.setattr(pod, "exec", lambda code: "{'ok': True, 'mounted': 2}\n")
        assert pod.reprobe_dut() == {"ok": True, "mounted": 2}


class TestNotImplementedStubs:
    # usbip_attach and uart_stream are implemented (see TestUsbipAttach and the
    # UART bridge tests in test_uart.py); telemetry remains a stub pending its phase.
    def test_telemetry_raises(self, pod):
        with pytest.raises(NotImplementedError) as exc_info:
            pod.telemetry()
        assert "Phase 5" in str(exc_info.value)


class TestPeripherals:
    @staticmethod
    def _code(fake_runner):
        # exec argv is [ampremote, connect, target, exec, <code>]
        return fake_runner.call_args[0][0][4]

    def test_i2c_target_code(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'name': 'i2c_target', 'addr': 66, 'bus': 1, "
                   "'scl': 11, 'sda': 10, 'size': 256}\n",
            returncode=0)
        result = pod_fake.i2c_target(addr=0x42, regs=[0xAB, 0xCD])
        code = self._code(fake_runner)
        assert "annealage_pod.peripherals" in code
        assert "p.i2c_target(" in code
        assert "addr=66" in code
        assert "[171, 205]" in code
        assert "scl=11" in code and "sda=10" in code
        assert result["ok"] is True and result["addr"] == 66

    def test_i2c_target_no_regs(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(stdout="{'ok': True}\n", returncode=0)
        pod_fake.i2c_target()
        assert "regs=None" in self._code(fake_runner)

    def test_i2c_target_regs_write(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'regs': [1, 2]}\n", returncode=0)
        result = pod_fake.i2c_target_regs(off=4, write=[1, 2])
        code = self._code(fake_runner)
        assert "i2c_target_regs(" in code
        assert "off=4" in code
        assert "write=[1, 2]" in code
        assert result["regs"] == [1, 2]

    def test_i2c_target_regs_read(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'regs': [171, 205]}\n", returncode=0)
        pod_fake.i2c_target_regs(off=0, length=2)
        code = self._code(fake_runner)
        assert "write=None" in code
        assert "length=2" in code

    def test_gpio_read(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'pin': 5, 'value': 1}\n", returncode=0)
        result = pod_fake.gpio(5)
        code = self._code(fake_runner)
        assert "p.gpio(5" in code
        assert "value=None" in code
        assert result["value"] == 1

    def test_gpio_drive(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'pin': 5, 'value': 0}\n", returncode=0)
        pod_fake.gpio(5, value=0)
        assert "value=0" in self._code(fake_runner)

    def test_adc(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'pin': 26, 'u16': 32768, 'volts': 1.65}\n",
            returncode=0)
        result = pod_fake.adc(26)
        assert "p.adc(26)" in self._code(fake_runner)
        assert result["u16"] == 32768

    def test_peripheral_release(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'released': ['i2c_target']}\n", returncode=0)
        result = pod_fake.peripheral_release("i2c_target")
        code = self._code(fake_runner)
        assert "p.release(" in code and "i2c_target" in code
        assert result["released"] == ["i2c_target"]

    def test_peripheral_list(self, pod_fake, fake_runner):
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'instances': []}\n", returncode=0)
        result = pod_fake.peripheral_list()
        assert "p.instances()" in self._code(fake_runner)
        assert result["instances"] == []


class _FakeSock:
    """Serves a byte buffer via recv() in <= `split`-byte chunks; b'' at EOF."""

    def __init__(self, data, split=3):
        self.data = data
        self.pos = 0
        self.split = split

    def recv(self, n):
        end = min(self.pos + min(n, self.split), len(self.data))
        chunk = self.data[self.pos:end]
        self.pos = end
        return chunk


class TestLogicAnalyser:
    def test_la_stream_cmd_basic(self):
        cmd = Pod._la_stream_cmd(16, 1, 1000000, 8000, None, 3336, 0)
        assert "la_stream" in cmd
        assert "16" in cmd
        assert "width=1" in cmd
        assert "rate=1000000" in cmd
        assert "depth=8000" in cmd
        assert "trigger=None" in cmd
        assert "port=3336" in cmd
        assert "sm_id=0" in cmd

    def test_la_stream_cmd_trigger(self):
        cmd = Pod._la_stream_cmd(16, 8, 2000000, 4000, (16, "rise"), 3336, 0)
        assert "width=8" in cmd
        assert "rate=2000000" in cmd
        assert "trigger=(16, 'rise')" in cmd

    def test_swd_trace_cmd_basic(self):
        cmd = Pod._swd_trace_cmd("sysreset", (14, 15), 12500000, 320000, 1, 3337)
        assert "swd_trace" in cmd
        assert "'sysreset'" in cmd
        assert "pins=(14, 15)" in cmd
        assert "rate=12500000" in cmd
        assert "depth=320000" in cmd
        assert "sm_id=1" in cmd
        assert "port=3337" in cmd

    def test_recv_exact_assembles(self):
        assert Pod._recv_exact(_FakeSock(b"abcdef", split=2), 6) == b"abcdef"

    def test_recv_exact_eof(self):
        with pytest.raises(EOFError):
            Pod._recv_exact(_FakeSock(b"abc", split=2), 6)


class TestExecError:
    def _failing_pod(self, stderr):
        runner = MagicMock(return_value=MagicMock(
            returncode=1, stdout="", stderr=stderr))
        return Pod(address="10.0.0.1", runner=runner)

    def test_raw_repl_classified(self):
        from pod.client import PodExecError
        p = self._failing_pod("ampremote: could not enter raw repl")
        with pytest.raises(PodExecError) as e:
            p.exec("print(1)")
        assert "raw-REPL" in e.value.reason
        assert "raw repl" in e.value.stderr

    def test_syntax_classified(self):
        from pod.client import PodExecError
        p = self._failing_pod("SyntaxError: invalid syntax")
        with pytest.raises(PodExecError) as e:
            p.exec("def")
        assert "syntax" in e.value.reason

    def test_success_returns_stdout(self):
        runner = MagicMock(return_value=MagicMock(returncode=0, stdout="ok\n"))
        p = Pod(address="10.0.0.1", runner=runner)
        assert p.exec("print('ok')") == "ok\n"


class TestAttachedPorts:
    def test_filters_by_pod_address(self, monkeypatch):
        import pod.usbip as u
        monkeypatch.setattr(u, "ports", lambda: [
            {"port": 0, "remote": "192.168.0.146", "busid": "1-1"},
            {"port": 1, "remote": "10.9.9.9", "busid": "1-1"}])
        p = Pod(addr4="192.168.0.146", hostname="annealage-pod.local")
        assert p.attached_ports() == [0]

    def test_detach_all_detaches_matching(self, monkeypatch):
        import pod.usbip as u
        detached = []
        monkeypatch.setattr(u, "ports", lambda: [
            {"port": 0, "remote": "192.168.0.146", "busid": "1-1"}])
        monkeypatch.setattr(u, "detach", lambda port: detached.append(port) or True)
        p = Pod(addr4="192.168.0.146")
        assert p.usbip_detach() == {"detached": [0]}
        assert detached == [0]

    def test_matches_resolver_cached_address(self, monkeypatch):
        """A port attached via the resolver's cached connect address (e.g. the
        mDNS-fallback tier resolved something not among the static handles) is
        still ours - otherwise detach would silently no-op and leave it orphaned."""
        import pod.usbip as u
        monkeypatch.setattr(u, "ports", lambda: [
            {"port": 3, "remote": "fd00:dead:beef::9", "busid": "1-1"}])
        p = Pod(hostname="annealage-pod.local", addr4="192.168.0.146")
        # attach() resolved to a ULA that is not in the static handles
        p._resolver._resolved = "fd00:dead:beef::9"
        assert p.attached_ports() == [3]

    def test_matches_ipv6_by_interface_id_across_prefix_change(self, monkeypatch):
        """#3: the pod is known only by its old ULA, but the DUT is attached over
        a different ULA/global prefix sharing the pod's EUI-64 interface id. The
        exact-string compare misses it; the interface-id match still finds it, so
        detach does not silently no-op and run SWD under a live forward."""
        import pod.usbip as u
        monkeypatch.setattr(u, "ports", lambda: [
            {"port": 2, "remote": "fd99:aaaa:bbbb:0:2ecf:67ff:feb1:8946",
             "busid": "1-1"}])
        p = Pod(addr6=["fd32:7709:b6ad:0:2ecf:67ff:feb1:8946"])
        assert p.attached_ports() == [2]

    def test_matches_link_local_by_interface_id(self, monkeypatch):
        """A link-local attach matches by interface id even when only the ULA is
        a stored handle (both share the pod's EUI-64 id)."""
        import pod.usbip as u
        monkeypatch.setattr(u, "ports", lambda: [
            {"port": 4, "remote": "fe80::2ecf:67ff:feb1:8946", "busid": "1-1"}])
        p = Pod(addr6=["fd32:7709:b6ad:0:2ecf:67ff:feb1:8946"])
        assert p.attached_ports() == [4]

    def test_ignores_ipv6_with_different_interface_id(self, monkeypatch):
        """A different board (different MAC -> different interface id) is not
        matched, so detach never touches another pod's port."""
        import pod.usbip as u
        monkeypatch.setattr(u, "ports", lambda: [
            {"port": 0, "remote": "fd32:7709:b6ad:0:aaaa:bbbb:cccc:dddd",
             "busid": "1-1"}])
        p = Pod(addr6=["fd32:7709:b6ad:0:2ecf:67ff:feb1:8946"])
        assert p.attached_ports() == []

    def test_ipv4_only_pod_keeps_exact_match(self, monkeypatch):
        """A v4-only pod has no interface id, so matching stays exact - an
        unrelated IPv6 attach is never matched by an empty interface-id set."""
        import pod.usbip as u
        monkeypatch.setattr(u, "ports", lambda: [
            {"port": 1, "remote": "fe80::2ecf:67ff:feb1:8946", "busid": "1-1"}])
        p = Pod(addr4="192.168.0.146")
        assert p.attached_ports() == []


class TestMcpPodExec:
    def test_pod_exec_runs_on_pod(self, monkeypatch):
        import pod.mcp_server as m
        monkeypatch.setattr(m, "get_pod",
                            lambda label: {"addr4": "10.0.0.1", "repl_port": 8266})

        class FakePod:
            def exec(self, code):
                return "rp2\n"
        monkeypatch.setattr(m.Pod, "from_entry",
                            classmethod(lambda cls, e: FakePod()))
        assert m.handle_pod_exec("x", "print(1)") == "rp2\n"


class TestDutExecTurnkey:
    """The rebuild path. Each test pins forwarded_tty to None and attached_ports
    to []: dut_exec calls attached_ports() unconditionally before forwarded_tty
    ever sees its result, so pinning forwarded_tty alone still leaves a real
    `sudo usbip port` subprocess call in every test - pinning attached_ports
    too removes it, which is faster and (unlike pinning forwarded_tty alone)
    is not just "the result no longer depends on real host state" but "no real
    subprocess runs at all"."""

    @pytest.fixture(autouse=True)
    def _nothing_attached(self, monkeypatch):
        monkeypatch.setattr("pod.usbip.forwarded_tty", lambda *a, **k: None)
        monkeypatch.setattr(Pod, "attached_ports", lambda self: [])

    def test_flow_runs_mpremote_on_tty(self, monkeypatch):
        import pod.usbip as u
        monkeypatch.setattr('time.sleep', lambda *a: None)
        runner = MagicMock(return_value=MagicMock(returncode=0, stdout="42\n", stderr=""))
        p = Pod(addr4="10.0.0.1", runner=runner)
        monkeypatch.setattr(u, "list_remote",
                            lambda host: [{"busid": "1-1", "vid": "f055", "pid": "9802"}])
        monkeypatch.setattr(p, "usbip_detach", lambda *a, **k: {"detached": []})
        monkeypatch.setattr(p, "usbip_attach",
                            lambda ensure=True: {"busid": "1-1", "tty": "/dev/ttyACM1"})
        res = p.dut_exec("print(6*7)")
        assert res["stdout"] == "42\n" and res["tty"] == "/dev/ttyACM1"
        argv = runner.call_args[0][0]
        assert argv[:5] == ["mpremote", "connect", "/dev/ttyACM1", "resume", "exec"]
        assert argv[5] == "print(6*7)"

    def test_raises_when_no_tty(self, monkeypatch):
        import pod.usbip as u
        monkeypatch.setattr('time.sleep', lambda *a: None)
        p = Pod(addr4="10.0.0.1", runner=MagicMock())
        monkeypatch.setattr(u, "list_remote", lambda host: [{"busid": "1-1"}])
        monkeypatch.setattr(p, "usbip_detach", lambda *a, **k: None)
        monkeypatch.setattr(p, "usbip_attach", lambda ensure=True: {"busid": "1-1", "tty": None})
        with pytest.raises(RuntimeError):
            p.dut_exec("print(1)")


class TestMcpDutExec:
    def test_dut_exec_delegates_to_turnkey(self, monkeypatch):
        import pod.mcp_server as m
        monkeypatch.setattr(m, "get_pod", lambda label: {"addr4": "10.0.0.1"})

        class FakePod:
            def dut_exec(self, code):
                return {"tty": "/dev/ttyACM1", "stdout": "42\n",
                        "returncode": 0, "stderr": ""}
        monkeypatch.setattr(m.Pod, "from_entry",
                            classmethod(lambda cls, e: FakePod()))
        assert m.handle_dut_exec("x", "print(6*7)")["stdout"] == "42\n"


class TestAttachGuard:
    def _pod_and_detached(self, monkeypatch):
        import pod.usbip as u
        detached = []
        monkeypatch.setattr(u, "ports",
                            lambda: [{"port": 0, "remote": "192.168.0.146", "busid": "1-1"}])
        monkeypatch.setattr(u, "detach", lambda port: detached.append(port) or True)
        runner = MagicMock(return_value=MagicMock(returncode=0, stdout="{'ok': True}\n"))
        return Pod(addr4="192.168.0.146", runner=runner), detached

    def test_reset_detaches_live_attach(self, monkeypatch):
        p, detached = self._pod_and_detached(monkeypatch)
        p.reset_dut()
        assert detached == [0]

    def test_keep_attached_skips_detach(self, monkeypatch):
        p, detached = self._pod_and_detached(monkeypatch)
        p.reset_dut(keep_attached=True)
        assert detached == []

    def test_halt_detaches_live_attach(self, monkeypatch):
        p, detached = self._pod_and_detached(monkeypatch)
        p.halt_dut()
        assert detached == [0]

    def test_halt_keep_attached_skips_detach(self, monkeypatch):
        p, detached = self._pod_and_detached(monkeypatch)
        p.halt_dut(keep_attached=True)
        assert detached == []


class TestUsbipConflictGate:
    """Phase 6 anti-bump gate: flash/erase/reset/halt/reprobe refuse a live
    usbip session held by another host unless force=True bumps it."""

    def _pod(self, monkeypatch, held_by_other):
        from pod.client import Pod as _Pod
        evicted = []
        p = Pod(addr4="192.168.0.146",
                runner=MagicMock(return_value=MagicMock(
                    returncode=0, stdout="{'ok': True, 'ms': 1, 'err': None}\n")))
        monkeypatch.setattr(_Pod, "usbip_held_by_other", lambda self: held_by_other)
        monkeypatch.setattr(_Pod, "who",
                            lambda self, resource=None, timeout=3.0:
                                {"usbip": {"caller": "other@host/1"}})
        monkeypatch.setattr(_Pod, "attached_ports", lambda self: [])
        # This class is about the usbip anti-bump gate, not CMSIS algorithm
        # resolution: stand in for an already-installed algorithm so
        # flash_dut/erase_dut do not go looking for a pack.
        monkeypatch.setattr(_Pod, "ensure_flm_algo",
                            lambda self, **kw: {"installed": True,
                                               "page_size": 256,
                                               "page_buffer": 256,
                                               "timeout_prog_ms": None,
                                               "timeout_erase_ms": None})

        def _fake_exec(code, **kw):
            if "holders" in code and "evict" in code:
                evicted.append(code)
                return "ok\n"
            return "{'ok': True, 'ms': 1, 'mounted': 0, 'err': None}\n"
        monkeypatch.setattr(p, "exec", _fake_exec)
        return p, evicted

    # ── not held / unknown: fails open, no refusal, no stole_from ──────────

    def test_not_held_proceeds_and_carries_no_stole_from(self, monkeypatch):
        p, evicted = self._pod(monkeypatch, held_by_other=False)
        result = p.reset_dut()
        assert "stole_from" not in result
        assert evicted == []

    def test_unknown_fails_open(self, monkeypatch):
        # usbip_held_by_other() returns None when the pod cannot say (no
        # control port / unreachable) - must not be read as "held".
        p, evicted = self._pod(monkeypatch, held_by_other=None)
        result = p.reset_dut()
        assert "stole_from" not in result
        assert evicted == []

    # ── held by another: refuses, names the holder ─────────────────────────

    def test_reset_refuses_when_held_by_other(self, monkeypatch):
        from pod.client import PodConflictError
        p, evicted = self._pod(monkeypatch, held_by_other=True)
        with pytest.raises(PodConflictError) as excinfo:
            p.reset_dut()
        assert excinfo.value.resource == "usbip"
        assert excinfo.value.holder == {"caller": "other@host/1"}
        assert "other@host/1" in str(excinfo.value)
        assert evicted == []          # no bump attempted, so no eviction log

    def test_flash_refuses_when_held_by_other(self, monkeypatch, tmp_path):
        from pod.client import PodConflictError
        p, _ = self._pod(monkeypatch, held_by_other=True)
        image = tmp_path / "fw.bin"
        image.write_bytes(b"\x00" * 16)
        with pytest.raises(PodConflictError):
            p.flash_dut(str(image))

    def test_erase_refuses_when_held_by_other(self, monkeypatch):
        from pod.client import PodConflictError
        p, _ = self._pod(monkeypatch, held_by_other=True)
        with pytest.raises(PodConflictError):
            p.erase_dut()

    def test_halt_refuses_when_held_by_other(self, monkeypatch):
        from pod.client import PodConflictError
        p, _ = self._pod(monkeypatch, held_by_other=True)
        with pytest.raises(PodConflictError):
            p.halt_dut()

    def test_reprobe_refuses_when_held_by_other(self, monkeypatch):
        from pod.client import PodConflictError
        p, _ = self._pod(monkeypatch, held_by_other=True)
        with pytest.raises(PodConflictError):
            p.reprobe_dut()

    # ── force=True: bumps, logs the eviction, reports stole_from ───────────

    def test_reset_force_bumps_and_logs_eviction(self, monkeypatch):
        p, evicted = self._pod(monkeypatch, held_by_other=True)
        result = p.reset_dut(force=True)
        assert result["stole_from"] == {"caller": "other@host/1"}
        assert len(evicted) == 1
        assert "usbip" in evicted[0] and "other@host/1" in evicted[0]

    def test_erase_force_bumps_and_reports_stole_from(self, monkeypatch):
        p, evicted = self._pod(monkeypatch, held_by_other=True)
        result = p.erase_dut(force=True)
        assert result["stole_from"] == {"caller": "other@host/1"}
        assert len(evicted) == 1

    def test_reprobe_force_bumps_and_reports_stole_from(self, monkeypatch):
        p, evicted = self._pod(monkeypatch, held_by_other=True)
        result = p.reprobe_dut(force=True)
        assert result["stole_from"] == {"caller": "other@host/1"}
        assert len(evicted) == 1

    def test_flash_mass_erase_does_not_double_gate_or_double_evict(self, monkeypatch, tmp_path):
        # The internal mass_erase erase must not re-run the gate: the outer
        # flash_dut call already decided go/no-go, and a second gate check
        # would either re-refuse a forced bump or log a duplicate eviction.
        p, evicted = self._pod(monkeypatch, held_by_other=True)
        monkeypatch.setattr(p, "_flash_image",
                            lambda *args: {"ok": True, "bytes": 16, "err": None})
        image = tmp_path / "fw.bin"
        image.write_bytes(b"\x00" * 16)
        result = p.flash_dut(str(image), mass_erase=True, force=True, verify=False)
        assert result["ok"] is True
        assert result["stole_from"] == {"caller": "other@host/1"}
        assert len(evicted) == 1      # exactly one eviction log, not two


class TestFlashImage:
    """Exercise the real sector plan against a socket-level flash model."""

    def _run(self, monkeypatch, segments, geometry, ranges=None, *,
             verify=True, mass_erase=False, fail=None, image=None, target=None,
             selections=None, addr=0):
        import socket
        import struct
        import zlib

        p = Pod(addr4="10.0.0.1")
        host, device = socket.socketpair()
        base = geometry["flash_base"]
        original = bytes((i * 17 + 3) & 255 for i in range(geometry["flash_size"]))
        memory = bytearray(original)
        erased = []
        events = []
        ram = {}
        outcome = {"programmed": 0}

        def exact(n):
            data = bytearray()
            while len(data) < n:
                block = device.recv(n - len(data))
                if not block:
                    raise EOFError()
                data.extend(block)
            return bytes(data)

        def server():
            try:
                while True:
                    op, addr, size, arg = struct.unpack("<BIII", exact(13))
                    events.append(op)
                    offset = addr - base
                    if op == 1:
                        device.sendall(b"\0")
                        if fail == "short_read":
                            device.sendall(memory[offset:offset + size // 2])
                            break
                        device.sendall(memory[offset:offset + size] + b"\0")
                    elif op == 2:
                        erased.append((addr, size))
                        memory[offset:offset + size] = b"\xff" * size
                        if (fail == "erase_disconnect" or
                                (fail == "second_sector" and len(erased) == 2)):
                            break
                        device.sendall(b"\0")
                        data = bytearray()
                        while len(data) < size:
                            chunk = exact(min(4096, size - len(data)))
                            data.extend(chunk)
                            if fail == "program" or (fail == "partial_program" and
                                                     len(data) > 4096):
                                device.sendall(b"\1")
                                return
                            outcome["programmed"] += len(chunk)
                            device.sendall(b"\0")
                            if fail in ("staged_disconnect", "both_errors"):
                                exact(min(4096, size - len(data)))
                                return
                        memory[offset:offset + size] = data
                        if fail == "verify":
                            device.sendall(b"\1")
                            break
                        assert zlib.crc32(data) == arg
                        device.sendall(b"\0")
                    elif op == 3:
                        memory[:] = b"\xff" * len(memory)
                        if fail == "mass_disconnect":
                            break
                        device.sendall(b"\0")
                    elif op == 4:
                        device.sendall(b"\0")
                        data = bytearray()
                        while len(data) < size:
                            chunk = exact(min(4096, size - len(data)))
                            if fail == "ram_program" and len(data) >= 4096:
                                device.sendall(b"\1")
                                return
                            data.extend(chunk)
                            outcome["programmed"] += len(chunk)
                            ram[addr] = bytes(data)
                            device.sendall(b"\0")
                        ram[addr] = bytes(data)
                    elif op == 5:
                        device.sendall(b"\0")
                        outcome["ok"] = True
                        return
            except (EOFError, OSError):
                pass
            finally:
                device.close()
                outcome.setdefault("ok", False)

        def execute(_cmd):
            if fail == "old_pod":
                device.close()
                raise AttributeError("module has no attribute 'flash_image_stream'")
            server()
            if fail in ("staged_disconnect", "both_errors", "mass_disconnect"):
                raise RuntimeError("worker connection lost")
            result = {"ok": outcome["ok"],
                      "err": None if outcome["ok"] else "transaction failed",
                      "state": {"halted": True, "swd": "ok"}}
            result["programmed"] = outcome["programmed"]
            if fail == "second_sector":
                result.update(cleanup_error="halt failed",
                              cleanup_errors=["uninit failed", "halt failed"],
                              ram_halt="in_place",
                              state={"halted": None, "swd": "error"})
            return repr(result)

        monkeypatch.setattr(p, "_exec_guarded", execute)
        monkeypatch.setattr(p, "_connect_worker_stream", lambda *args: host)
        if image is None:
            result = p._flash_image(segments, geometry, ranges, 3333, verify,
                                    mass_erase, True)
        else:
            p._elf_flash_ranges = ranges
            monkeypatch.setattr(p, "_guard_live_attach", lambda *a, **kw: None)
            def ensure(**kwargs):
                if selections is not None:
                    selections.append(kwargs)
                return dict(geometry, page_buffer=geometry["page_size"],
                            timeout_prog_ms=None, timeout_erase_ms=None)
            monkeypatch.setattr(p, "ensure_flm_algo", ensure)
            result = p.flash_dut(str(image), target=target, addr=addr, verify=verify,
                                 mass_erase=mass_erase, capture_log=False)
        return result, memory, original, erased, events, ram

    @pytest.mark.parametrize("stage", ["read", "erase", "program", "mass"])
    def test_blackhole_times_out_and_reaps_worker(self, monkeypatch, stage):
        import socket
        import threading
        import pod.client as client

        started = threading.Event()
        stopped = threading.Event()
        class Process:
            returncode = None
            def communicate(self):
                started.set()
                stopped.wait()
                return "", "terminated"
            def poll(self):
                return self.returncode
            def terminate(self):
                self.returncode = -15
                stopped.set()
            def kill(self):
                self.returncode = -9
                stopped.set()

        process = Process()
        class Blackhole:
            def __init__(self):
                self.timeouts = []
                self.reads = 0
                self.closed = False
            def settimeout(self, value):
                self.timeouts.append(value)
            def sendall(self, data):
                pass
            def recv(self, size):
                self.reads += 1
                if stage in ("read", "program") and self.reads == 1:
                    return b"\0"
                raise socket.timeout("blackholed")
            def recv_into(self, view):
                raise socket.timeout("blackholed")
            def close(self):
                self.closed = True

        sock = Blackhole()
        p = Pod(addr4="10.0.0.1")
        monkeypatch.setattr(client._subprocess, "Popen", lambda *a, **kw: process)
        monkeypatch.setattr(client, "_FLASH_WORKER_GRACE_S", 0)
        monkeypatch.setattr(client, "_FLASH_WORKER_STOP_S", 1)
        def connect(*args):
            assert started.wait(1)
            return sock
        monkeypatch.setattr(p, "_connect_worker_stream", connect)
        geometry = {"flash_base": 0, "flash_size": 0x2000,
                    "page_size": 256, "sectors": [(0, 0x1000)],
                    "timeout_erase_ms": 75000, "timeout_prog_ms": 12000}
        payload = b"x" if stage == "read" else b"x" * 0x1000
        result = p._flash_image([(0, payload, "flash")], geometry,
                                None, 3333, True, stage == "mass", False)
        assert not result["ok"] and "blackholed" in result["err"]
        assert result["state"] == {"halted": None, "swd": "unknown"}
        assert result["in_flight"]["operation"] == (
            "mass_erase" if stage == "mass" else "read" if stage == "read" else "write")
        assert sock.closed and stopped.is_set() and process.returncode == -15
        assert "worker_cleanup_error" not in result
        minimum = {"read": 47, "erase": 114, "program": 240, "mass": 189}[stage]
        assert sock.timeouts[-1] > minimum

    @staticmethod
    def _elf(path, segments):
        import struct
        ident = b"\x7fELF\x01\x01\x01" + b"\0" * 9
        header = struct.pack("<16sHHIIIIIHHHHHH", ident, 2, 40, 1, 0,
                             52, 0, 0, 52, 32, len(segments), 0, 0, 0)
        offset = 52 + 32 * len(segments)
        headers = bytearray()
        payload = bytearray()
        for addr, data in segments:
            headers.extend(struct.pack("<IIIIIIII", 1, offset, addr, addr,
                                       len(data), len(data), 1, 1))
            payload.extend(data)
            offset += len(data)
        path.write_bytes(header + headers + payload)
        return path

    @staticmethod
    def _hex_record(kind, address=0, data=b""):
        record = bytes([len(data), address >> 8, address & 255, kind]) + data
        return ":" + (record + bytes([-sum(record) & 255])).hex().upper() + "\n"

    def test_public_sparse_hex_preserves_sector_and_uses_embedded_address(
            self, monkeypatch, tmp_path):
        rec = self._hex_record
        image = tmp_path / "firmware"
        image.write_text(rec(4, data=b"\x00\x01") +
                         rec(0, 0x10, b"abc") + rec(0, 0x13, b"de") +
                         rec(0, 0x40, b"tail") + rec(1))
        geometry = {"flash_base": 0x10000, "flash_size": 0x1000,
                    "page_size": 256, "sectors": [(0, 0x1000)]}
        selections = []
        result, memory, original, erased, _, _ = self._run(
            monkeypatch, [], geometry, [(0x10000, 0x11000)], image=image,
            target="chosen-device", selections=selections, addr=0x123)
        expected = bytearray(original)
        expected[0x10:0x15] = b"abcde"
        expected[0x40:0x44] = b"tail"
        assert memory == expected and erased == [(0x10000, 0x1000)]
        assert selections[0]["device"] == "chosen-device"
        assert selections[0]["addr"] == 0x10000
        assert result["ok"] and result["bytes"] == 9
        assert sum(s["bytes"] for s in result["segments"]) == 9

    def test_hex_segment_address_and_identical_overlap(self, monkeypatch, tmp_path):
        rec = self._hex_record
        image = tmp_path / "firmware.ihx"
        image.write_text(rec(2, data=b"\x10\x00") +
                         rec(0, 0x20, b"abcd") + rec(0, 0x22, b"cd") +
                         rec(1))
        geometry = {"flash_base": 0x10000, "flash_size": 0x1000,
                    "page_size": 256, "sectors": [(0, 0x1000)]}
        result, memory, original, erased, _, _ = self._run(
            monkeypatch, [], geometry, [(0x10000, 0x11000)], image=image)
        expected = bytearray(original)
        expected[0x20:0x24] = b"abcd"
        assert result["ok"] and memory == expected
        assert erased == [(0x10000, 0x1000)]

    def test_hex_segment_wrap_programs_both_addresses(self, monkeypatch, tmp_path):
        rec = self._hex_record
        image = tmp_path / "wrap.hex"
        image.write_text(rec(2, data=b"\x10\x00") +
                         rec(0, 0xffff, b"AB") + rec(1))
        geometry = {"flash_base": 0x10000, "flash_size": 0x10000,
                    "page_size": 256, "sectors": [(0, 0x1000)]}
        result, memory, original, erased, _, _ = self._run(
            monkeypatch, [], geometry, [(0x10000, 0x20000)], image=image)
        expected = bytearray(original)
        expected[0xffff] = ord("A")
        expected[0] = ord("B")
        assert result["ok"] and result["bytes"] == 2
        assert memory == expected
        assert sorted(erased) == [(0x10000, 0x1000), (0x1f000, 0x1000)]

    @pytest.mark.parametrize("mass_erase", [False, True])
    @pytest.mark.parametrize("contents", [
        ":0100000000FE\n:00000001FF\n",  # wrong checksum
        ":not-a-record\n",
        ":0100000000FF\n",  # missing EOF
        ":00000005FB\n:00000001FF\n",  # invalid start linear length
        ":00000006FA\n:00000001FF\n",  # unknown record type
        ":01000004FFFC\n:00000001FF\n",  # invalid extended linear length
        ":020000000102FB\n:0100010003FB\n:00000001FF\n",  # conflict
        ":00000001FF\n:00000001FF\n",
    ])
    def test_bad_hex_rejected_before_any_device_access(
            self, monkeypatch, tmp_path, contents, mass_erase):
        image = tmp_path / "bad.hex"
        image.write_text(contents)
        p = Pod(addr4="10.0.0.1")
        p._elf_flash_ranges = [(0, 0x1000)]
        def forbidden(*args, **kwargs):
            pytest.fail("device operation before HEX validation")
        monkeypatch.setattr(p, "log_capture", forbidden)
        monkeypatch.setattr(p, "_guard_live_attach", forbidden)
        monkeypatch.setattr(p, "ensure_flm_algo", forbidden)
        monkeypatch.setattr(p, "_flash_image", forbidden)
        monkeypatch.setattr(p, "_erase_all_on_pod", forbidden)
        with pytest.raises(ValueError):
            p.flash_dut(str(image), mass_erase=mass_erase)

    def test_hex_requires_declared_flash_ranges_before_access(self, monkeypatch, tmp_path):
        image = tmp_path / "firmware.ihex"
        image.write_text(self._hex_record(0, data=b"data") + self._hex_record(1))
        p = Pod(addr4="10.0.0.1")
        monkeypatch.setattr(p, "log_capture",
                            lambda: pytest.fail("device operation before validation"))
        with pytest.raises(ValueError, match="flash geometry"):
            p.flash_dut(str(image))

    @pytest.mark.parametrize("verify", [True, False])
    def test_old_pod_fails_before_mass_erase(self, monkeypatch, tmp_path, verify):
        image = tmp_path / "fw.bin"
        image.write_bytes(b"payload")
        geometry = {"flash_base": 0, "flash_size": 0x1000, "page_size": 256,
                    "sectors": [(0, 0x1000)]}
        result, memory, original, erased, events, _ = self._run(
            monkeypatch, [], geometry, image=image, verify=verify,
            mass_erase=True, fail="old_pod")
        assert not result["ok"]
        assert "flash_image_stream" in result["worker_err"]
        assert memory == original and not erased and not events

    @pytest.mark.parametrize("verify", [True, False])
    @pytest.mark.parametrize("fail", [None, "verify"])
    def test_public_binary_results_and_target_selection(
            self, monkeypatch, tmp_path, verify, fail):
        if not verify and fail:
            pytest.skip("verification failure requires verification")
        image = tmp_path / "fw.bin"
        image.write_bytes(b"payload")
        geometry = {"flash_base": 0, "flash_size": 0x1000, "page_size": 256,
                    "sectors": [(0, 0x1000)]}
        selections = []
        result, memory, original, erased, _, _ = self._run(
            monkeypatch, [], geometry, image=image, verify=verify, fail=fail,
            target="chosen-device", selections=selections)
        assert selections[0]["device"] == "chosen-device"
        assert memory[:7] == b"payload" and memory[7:] == original[7:]
        assert erased == [(0, 0x1000)]
        assert result["addr"] == 0 and result["bytes"] == 7
        assert result["ok"] is (fail is None)
        if fail:
            assert result["erased"] == [[0, 0x1000]]
            assert result["programmed"] == 0x1000 and result["err"]
        else:
            assert ("verify" in result) is verify

    @pytest.mark.parametrize("fail", [None, "ram_program"])
    def test_public_mixed_elf_and_target_selection(self, monkeypatch, tmp_path, fail):
        flash, ram_data = b"firmware", b"r" * 5000
        image = self._elf(tmp_path / "fw.elf",
                          [(0x100, flash), (0x20000000, ram_data)])
        geometry = {"flash_base": 0, "flash_size": 0x1000, "page_size": 256,
                    "sectors": [(0, 0x1000)]}
        selections = []
        result, memory, original, erased, events, ram = self._run(
            monkeypatch, [], geometry, [(0, 0x1000)], image=image, fail=fail,
            target="chosen-device", selections=selections)
        assert selections[0]["device"] == "chosen-device"
        assert memory[:0x100] == original[:0x100]
        assert memory[0x100:0x108] == flash and memory[0x108:] == original[0x108:]
        assert erased == [(0, 0x1000)] and events.index(2) < events.index(4)
        assert result["ok"] is (fail is None)
        expected_ram = len(ram_data) if fail is None else 4096
        assert ram[0x20000000] == ram_data[:expected_ram]
        assert result["bytes"] == len(flash) + expected_ram
        assert [s["ok"] for s in result["segments"]] == [True, fail is None]
        assert [(s["lma"], s["region"]) for s in result["segments"]] == [
            (0x100, "flash"), (0x20000000, "ram")]

    def test_shared_overlapping_segments_and_ram(self, monkeypatch):
        geometry = {"flash_base": 0, "flash_size": 0x4000, "page_size": 256,
                    "sectors": [(0, 0x1000)]}
        segments = [(20, b"abcdef", "flash"), (23, b"def", "flash"),
                    (0x20000000, b"ram", "ram")]
        result, memory, original, erased, events, ram = self._run(
            monkeypatch, segments, geometry, [(0, 0x4000)])
        expected = bytearray(original)
        expected[20:26] = b"abcdef"
        assert memory == expected
        assert erased == [(0, 0x1000)]
        assert result["ok"] and result["bytes"] == 12
        assert [(s["lma"], s["region"], s["bytes"]) for s in result["segments"]] == [
            (20, "flash", 6), (23, "flash", 3), (0x20000000, "ram", 3)]
        assert ram == {0x20000000: b"ram"} and events[-2:] == [4, 5]

    def test_large_nonuniform_sector_and_mass_erase(self, monkeypatch):
        geometry = {"flash_base": 0, "flash_size": 0x24000, "page_size": 256,
                    "sectors": [(0, 0x4000), (0x4000, 0x20000)]}
        result, memory, original, erased, events, _ = self._run(
            monkeypatch, [(0x10000, b"abc", "flash")], geometry)
        assert result["ok"] and erased == [(0x4000, 0x20000)]
        assert memory[:0x10000] == original[:0x10000]
        assert memory[0x10000:0x10003] == b"abc"
        assert memory[0x10003:] == original[0x10003:]
        result, memory, _, _, events, _ = self._run(
            monkeypatch, [(0x10000, b"abc", "flash")], geometry, mass_erase=True)
        assert result["ok"] and events[0] == 3
        assert memory[:0x10000] == b"\xff" * 0x10000
        assert [0, 0x24000] in result["erased"]

    @pytest.mark.parametrize("fail", ["short_read", "erase_disconnect", "program", "verify"])
    def test_failure_never_reports_success(self, monkeypatch, fail):
        geometry = {"flash_base": 0, "flash_size": 0x1000, "page_size": 256,
                    "sectors": [(0, 0x1000)]}
        result, _, _, erased, _, _ = self._run(
            monkeypatch, [(2, b"data", "flash")], geometry, fail=fail,
            verify=fail != "program")
        assert not result["ok"]
        assert erased == ([] if fail == "short_read" else [(0, 0x1000)])
        assert result.get("erased", []) == ([] if fail == "short_read" else [[0, 0x1000]])

    def test_mass_erase_disconnect_reports_entire_flash(self, monkeypatch):
        geometry = {"flash_base": 0x10000, "flash_size": 0x2000,
                    "page_size": 256, "sectors": [(0, 0x1000)]}
        result, memory, _, _, _, _ = self._run(
            monkeypatch, [(0x10010, b"data", "flash")], geometry,
            mass_erase=True, fail="mass_disconnect")
        assert not result["ok"]
        assert result["erased"] == [[0x10000, 0x12000]]
        assert memory == b"\xff" * 0x2000
        assert result["state"] == {"halted": None, "swd": "unknown"}

    def test_staged_chunk_is_not_reported_as_programmed(self, monkeypatch):
        geometry = {"flash_base": 0, "flash_size": 0x4000,
                    "page_size": 0x2000, "sectors": [(0, 0x4000)]}
        result, _, _, _, _, _ = self._run(
            monkeypatch, [(0, b"x" * 0x4000, "flash")], geometry,
            fail="staged_disconnect")
        assert not result["ok"] and result["bytes"] == 0
        assert result["received"] == 4096
        assert result["segments"][0]["bytes"] == 0
        assert result["segments"][0]["received"] == 4096
        assert result["state"] == {"halted": None, "swd": "unknown"}
        assert result["in_flight"]["operation"] == "write"

    def test_socket_and_worker_errors_are_both_reported(self, monkeypatch):
        geometry = {"flash_base": 0, "flash_size": 0x2000,
                    "page_size": 0x2000, "sectors": [(0, 0x2000)]}
        result, _, _, _, _, _ = self._run(
            monkeypatch, [(0, b"x" * 0x2000, "flash")], geometry,
            fail="both_errors")
        assert not result["ok"]
        assert result["err"] and result["err"] != "worker connection lost"
        assert result["worker_err"] == "worker connection lost"

    def test_completed_segment_survives_later_failure(self, monkeypatch):
        geometry = {"flash_base": 0, "flash_size": 0x2000,
                    "page_size": 256, "sectors": [(0, 0x1000)]}
        result, _, _, _, _, _ = self._run(
            monkeypatch, [(4, b"first", "flash"), (0x1004, b"second", "flash")],
            geometry, fail="second_sector")
        assert not result["ok"]
        assert [s["ok"] for s in result["segments"]] == [True, False]
        assert result["cleanup_error"] == "halt failed"
        assert result["cleanup_errors"] == ["uninit failed", "halt failed"]
        assert result["ram_halt"] == "in_place"
        assert result["state"]["halted"] is None
        assert result["pod_err"] == "transaction failed"

    def test_verify_failure_reports_programmed_source_bytes(self, monkeypatch):
        geometry = {"flash_base": 0, "flash_size": 0x2000,
                    "page_size": 256, "sectors": [(0, 0x1000)]}
        result, _, _, _, _, _ = self._run(
            monkeypatch, [(0x100, b"payload", "flash")], geometry, fail="verify")
        assert not result["ok"] and result["bytes"] == 7
        assert result["programmed"] == 0x1000
        assert result["segments"][0]["bytes"] == 7
        assert not result["segments"][0]["ok"]

    def test_partial_program_maps_physical_prefix_to_source(self, monkeypatch):
        geometry = {"flash_base": 0, "flash_size": 0x2000,
                    "page_size": 256, "sectors": [(0, 0x2000)]}
        segments = [(0x800, b"x" * 0x1000, "flash"),
                    (0x1800, b"tail", "flash")]
        result, _, _, _, _, _ = self._run(
            monkeypatch, segments, geometry, fail="partial_program")
        assert not result["ok"] and result["programmed"] == 0x1000
        assert result["bytes"] == 0x800
        assert [s["bytes"] for s in result["segments"]] == [0x800, 0]
        assert not any(s["ok"] for s in result["segments"])

    @pytest.mark.parametrize("capacity", [None, 128])
    def test_missing_or_small_buffer_fails_before_transaction(
            self, monkeypatch, tmp_path, capacity):
        image = tmp_path / "image.bin"
        image.write_bytes(b"data")
        p = Pod(addr4="10.0.0.1")
        monkeypatch.setattr(p, "_guard_live_attach", lambda *a, **kw: None)
        calls = []
        def ensure(**kwargs):
            calls.append(kwargs)
            return {"page_size": 256, "page_buffer": capacity,
                    "timeout_prog_ms": None, "timeout_erase_ms": None}
        monkeypatch.setattr(p, "ensure_flm_algo", ensure)
        monkeypatch.setattr(p, "_flash_image",
                            lambda *a: pytest.fail("transaction must not start"))
        with pytest.raises(ValueError, match="page_buffer.*page_size"):
            p.flash_dut(str(image), mass_erase=True, capture_log=False)
        assert len(calls) == (2 if capacity is None else 1)
        if capacity is None:
            assert calls[1]["force"] is True

    def test_old_algorithm_is_reinstalled_with_page_buffer(self, monkeypatch, tmp_path):
        image = tmp_path / "image.bin"
        image.write_bytes(b"data")
        p = Pod(addr4="10.0.0.1")
        monkeypatch.setattr(p, "_guard_live_attach", lambda *a, **kw: None)
        calls = []
        def ensure(**kwargs):
            calls.append(kwargs)
            if kwargs.get("force"):
                return {"page_size": 256, "page_buffer": 256,
                        "timeout_prog_ms": None, "timeout_erase_ms": None}
            return {"page_size": 256}
        monkeypatch.setattr(p, "ensure_flm_algo", ensure)
        monkeypatch.setattr(p, "_flash_image",
                            lambda *a: {"ok": True, "bytes": 4, "err": None})
        assert p.flash_dut(str(image), capture_log=False)["ok"]
        assert len(calls) == 2 and calls[1]["force"] is True

    @pytest.mark.parametrize("address", [0x100, 0x20000000])
    def test_conflicting_elf_rejected_before_any_device_access(
            self, monkeypatch, tmp_path, address):
        import struct

        ident = b"\x7fELF\x01\x01\x01" + b"\0" * 9
        header = struct.pack("<16sHHIIIIIHHHHHH", ident, 2, 40, 1, 0,
                             52, 0, 0, 52, 32, 2, 0, 0, 0)
        ph1 = struct.pack("<IIIIIIII", 1, 116, address, address, 4, 4, 1, 1)
        ph2 = struct.pack("<IIIIIIII", 1, 120, address + 2, address + 2,
                          4, 4, 1, 1)
        image = tmp_path / "conflicting.elf"
        image.write_bytes(header + ph1 + ph2 + b"abcdWXYZ")
        p = Pod(addr4="10.0.0.1")
        p._elf_flash_ranges = [(0, 0x1000)]
        def forbidden(*args, **kwargs):
            pytest.fail("device operation before ELF validation")
        monkeypatch.setattr(p, "_guard_live_attach", forbidden)
        monkeypatch.setattr(p, "ensure_flm_algo", forbidden)
        monkeypatch.setattr(p, "_flash_image", forbidden)
        monkeypatch.setattr(p, "_erase_all_on_pod", forbidden)
        with pytest.raises(ValueError):
            p.flash_dut(str(image), mass_erase=True, capture_log=False)


class TestRecoverDutRepl:
    """recover_dut_repl drives the DUT tty (Ctrl-C then Ctrl-B) via a ReplSession;
    patch the session with a recording fake so the sequence + detection are tested
    without real hardware."""

    def _install_fake(self, monkeypatch, text, *, open_raises=None):
        events = []

        class FakeSession:
            def __init__(self, target, **kw):
                events.append(("init", target, kw.get("reconnect")))

            def open(self):
                if open_raises is not None:
                    raise open_raises
                return self

            def tell(self):
                return 0

            def interrupt(self):
                events.append(("interrupt",))

            def send(self, data, newline=True):
                events.append(("send", data, newline))
                return len(data)

            def read_since(self, cursor):
                return {"text": text, "cursor": len(text), "dropped": 0}

            def close(self):
                events.append(("close",))
                return {"ok": True}

        import pod.session
        monkeypatch.setattr(pod.session, "ReplSession", FakeSession)
        return events

    def test_sends_ctrlc_then_ctrlb_and_detects_prompt(self, monkeypatch):
        events = self._install_fake(monkeypatch, "\r\nMicroPython v1.29\r\n>>> ")
        p = Pod(address=ADDRESS, repl_port=PORT)
        res = p.recover_dut_repl("/dev/ttyACM9", settle=0, read_wait=0)
        assert res["ok"] is True
        assert res["recovered"] is True
        assert res["prompt_seen"] is True
        # Ctrl-C (interrupt), a CR to probe whether the friendly REPL answers,
        # then Ctrl-B (0x02) to leave raw mode, then a CR to draw a fresh prompt.
        # The probe has to precede the Ctrl-B: Ctrl-B answers with the friendly
        # banner from either mode, so only the probe distinguishes them.
        ops = [e for e in events if e[0] in ("interrupt", "send")]
        assert ops[0] == ("interrupt",)
        assert ops[1] == ("send", b"\r", False)
        assert ops[2] == ("send", b"\x02", False)
        assert ops[3] == ("send", b"\r", False)
        assert ("close",) in events            # tty released (DTR restored to opener)
        # Opened non-reconnecting on the given device.
        assert events[0] == ("init", "/dev/ttyACM9", False)

    def test_reports_raw_banner_without_prompt_as_not_recovered(self, monkeypatch):
        self._install_fake(monkeypatch, "raw REPL; CTRL-B to exit\r\n")
        p = Pod(address=ADDRESS, repl_port=PORT)
        res = p.recover_dut_repl("/dev/ttyACM9", settle=0, read_wait=0)
        assert res["was_raw"] is True
        assert res["recovered"] is False       # no friendly '>>>' came back

    def test_busy_or_absent_tty_returns_error(self, monkeypatch):
        self._install_fake(monkeypatch, "", open_raises=OSError("device busy"))
        p = Pod(address=ADDRESS, repl_port=PORT)
        res = p.recover_dut_repl("/dev/ttyACM9")
        assert res["ok"] is False
        assert "could not open" in res["err"]




def _loopback_resolver():
    """A resolver that points every transport at 127.0.0.1."""
    return SimpleNamespace(
        endpoint=lambda port: ("127.0.0.1", port),
        ampremote_target=lambda port: "socket://127.0.0.1:%d" % port)


class TestStreamRegion:
    """_stream_region runs the pod's receiver command in a worker and streams
    the payload to the listener it opens. The pod closes that socket with a
    reset when its command fails part way, so a send error is the symptom and
    the pod's own result is the explanation."""

    OK = "{'ok': True, 'programmed': 3}\n"
    FAILED = "{'ok': False, 'err': 'FLMError(verify)', 'programmed': 4096}\n"

    @staticmethod
    def _listener(reset):
        """A listener that accepts one connection and closes it, with an RST
        when `reset`. Returns (server socket, port, event set once closed)."""
        import socket
        import struct
        import threading

        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        closed = threading.Event()

        def _serve():
            conn, _ = srv.accept()
            if reset:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                struct.pack("ii", 1, 0))
            else:
                # Take the whole gated payload (4 blocks), then send the
                # pod's status byte.
                want = 4 * 65536
                while want > 0:
                    chunk = conn.recv(min(want, 65536))
                    if not chunk:
                        break
                    want -= len(chunk)
                conn.sendall(b"\x00")
            conn.close()
            closed.set()

        threading.Thread(target=_serve, daemon=True).start()
        return srv, srv.getsockname()[1], closed

    @staticmethod
    def _payload(gate):
        """A file-like payload whose first read waits for `gate`, so the send
        starts only once the listener has closed the connection."""
        class _Gated:
            blocks = 4

            def read(self, n):
                gate.wait(5)
                if not self.blocks:
                    return b""
                self.blocks -= 1
                return b"\x00" * 65536
        return _Gated()

    def _pod(self, port, closed, stdout="", returncode=0, stderr=""):
        """A pod whose exec ends (with the given outcome) once the listener has
        closed the connection."""
        def runner(argv, **kw):
            closed.wait(5)
            return SimpleNamespace(returncode=returncode, stdout=stdout,
                                   stderr=stderr)

        p = Pod(address="127.0.0.1", repl_port=PORT, runner=runner)
        p._resolver = _loopback_resolver()
        return p

    def _stream(self, p, port, closed):
        return p._stream_region("CMD", self._payload(closed), 0, port)

    def test_a_reset_mid_send_returns_the_pods_failure_with_the_send_error(self):
        srv, port, closed = self._listener(reset=True)
        try:
            r = self._stream(self._pod(port, closed, self.FAILED), port, closed)
        finally:
            srv.close()
        assert r["ok"] is False
        assert r["err"] == "FLMError(verify)"
        assert "send_error" in r

    @pytest.mark.parametrize("stdout", [
        "",                              # the pod printed nothing
        "Traceback (most recent call last):\n  boom\n",   # no result dict
        "{'ok': True, 'programmed': 3}\n",   # success cannot follow a reset
    ])
    def test_a_reset_the_pod_does_not_explain_is_raised(self, stdout):
        srv, port, closed = self._listener(reset=True)
        try:
            with pytest.raises(ConnectionError):
                self._stream(self._pod(port, closed, stdout), port, closed)
        finally:
            srv.close()

    def test_the_pods_own_exception_wins_over_the_reset(self):
        srv, port, closed = self._listener(reset=True)
        try:
            p = self._pod(port, closed, returncode=1,
                          stderr="Traceback (most recent call last):\nValueError: x")
            with pytest.raises(PodExecError):
                self._stream(p, port, closed)
        finally:
            srv.close()

    def test_a_clean_stream_returns_the_pods_result(self):
        import threading
        srv, port, closed = self._listener(reset=False)
        sending = threading.Event()
        sending.set()
        try:
            r = self._stream(self._pod(port, closed, self.OK), port, sending)
        finally:
            srv.close()
        assert r == {"ok": True, "programmed": 3}

    def test_a_send_side_failure_still_waits_for_the_pod_command(self):
        # The pod command holds the pod's single REPL slot until it ends, so
        # the caller must not return (and start its next call) before then.
        import threading
        srv, port, closed = self._listener(reset=False)
        finished = threading.Event()

        def runner(argv, **kw):
            closed.wait(5)
            threading.Event().wait(0.1)
            finished.set()
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        p = Pod(address="127.0.0.1", repl_port=PORT, runner=runner)
        p._resolver = _loopback_resolver()

        class _Unreadable:
            def read(self, n):
                raise OSError(110, "read timed out")

        try:
            with pytest.raises(OSError):
                p._stream_region("CMD", _Unreadable(), 0, port)
        finally:
            srv.close()
        assert finished.is_set()


class TestStreamConnectWindow:
    """The pod's receiver command can sit out the sticky SWD window before its
    listener exists, so the connect poll outlasts the plain connect budget while
    the command is still running."""

    @staticmethod
    def _unbound_port():
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def _pod(self, port, release, runner_result):
        """A pod with nothing listening. The exec waits for `release`; sleep
        advances a fake clock and releases the exec once it passes 12 s."""
        import threading
        now = [0.0]
        gate = threading.Event()

        def runner(argv, **kw):
            gate.wait(5)
            return runner_result

        def sleep(seconds):
            now[0] += seconds
            if now[0] >= release:
                gate.set()

        p = Pod(address="127.0.0.1", repl_port=PORT, runner=runner,
                clock=lambda: now[0], sleep=sleep)
        p._resolver = _loopback_resolver()
        return p, now

    def test_polling_continues_past_the_plain_connect_budget(self):
        from pod.target import STREAM_CONNECT_S
        port = self._unbound_port()
        p, now = self._pod(port, 12.0, SimpleNamespace(
            returncode=0, stdout="{'ok': True}\n", stderr=""))
        with pytest.raises(RuntimeError, match="could not connect to pod stream"):
            p._stream_region("CMD", b"x", 1, port)
        assert now[0] > STREAM_CONNECT_S

    def test_a_pod_command_that_failed_is_named_in_the_error(self):
        port = self._unbound_port()
        p, _ = self._pod(port, 0.0, SimpleNamespace(
            returncode=1, stdout="",
            stderr="Traceback (most recent call last):\nValueError: no algo"))
        with pytest.raises(RuntimeError) as err:
            p._stream_region("CMD", b"x", 1, port)
        assert "ValueError: no algo" in str(err.value)

    def test_read_dut_uses_the_same_window(self, tmp_path):
        from pod.target import STREAM_CONNECT_S
        port = self._unbound_port()
        p, now = self._pod(port, 12.0, SimpleNamespace(
            returncode=0, stdout="{'ok': True}\n", stderr=""))
        with pytest.raises(RuntimeError, match="could not connect to pod dump"):
            p.read_dut(0x1000, 16, str(tmp_path / "out.bin"), port=port)
        assert now[0] > STREAM_CONNECT_S




class TestAmpremoteResolution:
    """pod.client must shell out to the ampremote that ships with its own
    interpreter, so the subprocess transport and pod.session's in-process
    mpremote import are the same distribution. Resolving through PATH instead
    can silently put the two on different code, which is the split this
    resolution exists to prevent.
    """

    @pytest.fixture(autouse=True)
    def _clear_cache(self):
        from pod import client
        saved = client._AMPREMOTE_EXE
        client._AMPREMOTE_EXE = None
        yield
        client._AMPREMOTE_EXE = saved

    def test_prefers_the_cli_beside_sys_executable(self, monkeypatch, tmp_path):
        from pod import client
        exe = tmp_path / "ampremote"
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
        monkeypatch.setattr(client.sys, "executable", str(tmp_path / "python3"))
        assert client._ampremote_exe() == str(exe)

    def test_falls_back_to_path_when_absent(self, monkeypatch, tmp_path):
        from pod import client
        monkeypatch.setattr(client.sys, "executable", str(tmp_path / "python3"))
        assert client._ampremote_exe() == "ampremote"

    def test_non_executable_neighbour_is_not_used(self, monkeypatch, tmp_path):
        # A same-named file without the exec bit must not be selected.
        from pod import client
        (tmp_path / "ampremote").write_text("not executable")
        monkeypatch.setattr(client.sys, "executable", str(tmp_path / "python3"))
        assert client._ampremote_exe() == "ampremote"

    def test_result_is_cached(self, monkeypatch, tmp_path):
        from pod import client
        monkeypatch.setattr(client.sys, "executable", str(tmp_path / "python3"))
        first = client._ampremote_exe()
        exe = tmp_path / "ampremote"          # appears after the first call
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
        assert client._ampremote_exe() == first

    def test_argv_uses_the_resolved_cli(self, monkeypatch, tmp_path):
        from pod import client
        exe = tmp_path / "ampremote"
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)
        monkeypatch.setattr(client.sys, "executable", str(tmp_path / "python3"))
        client._AMPREMOTE_EXE = None
        p = Pod(addr4="10.0.0.1")
        assert p._argv("exec", "x")[0] == str(exe)
class TestFlmAlgoInstall:
    """Shipping a CMSIS algorithm to the pod.

    The image goes over the REPL in base64 chunks (a vendor algorithm is tens
    of KB and must not become one huge source literal on the pod), then the
    metadata installs it. These cover the chunking, the transfer check, and the
    caching that stops a mass-erase-then-flash re-shipping the image.
    """

    def _algo(self, size=32):
        return {
            "name": "TESTDEV",
            "instructions": bytes(range(256)) * (size // 256 + 1),
            "load_address": 0x20000000,
            "page_size": 0x1000,
            "flash_base": 0x0,
            "flash_size": 0x100000,
            "sectors": [(0x0, 0x1000)],
        }

    def _pod(self, monkeypatch, staged_reply=None):
        p = Pod(addr4="10.0.0.1")
        sent = []

        def _fake_exec(code):
            sent.append(code)
            if "stage_flm_blob" in code:
                return "%d\n" % (staged_reply if staged_reply is not None
                                 else _fake_exec.staged)
            return "{'installed': True, 'name': 'TESTDEV', 'blob_bytes': 1}\n"

        _fake_exec.staged = 0
        monkeypatch.setattr(p, "exec", _fake_exec)
        return p, sent, _fake_exec

    def test_image_is_staged_in_chunks_then_installed(self, monkeypatch):
        algo = self._algo(size=20000)
        p, sent, fx = self._pod(monkeypatch)
        fx.staged = len(algo["instructions"])

        info = p.install_flm_algo(algo)

        stages = [c for c in sent if "stage_flm_blob" in c]
        # one reset call with no argument, then one per base64 chunk
        assert stages[0].endswith("stage_flm_blob())")
        expected_chunks = -(-len(_b64_of(algo)) // Pod._FLM_B64_CHUNK)
        assert len(stages) == 1 + expected_chunks
        assert info["installed"] is True

    def test_metadata_is_installed_without_the_image(self, monkeypatch):
        algo = self._algo()
        p, sent, fx = self._pod(monkeypatch)
        fx.staged = len(algo["instructions"])

        p.install_flm_algo(algo)

        install = [c for c in sent if "set_flm_algo" in c]
        assert len(install) == 1
        # The image never appears in the install call; it was staged already.
        assert "instructions" not in install[0]
        assert "'page_size': 4096" in install[0]
        assert "'sectors': [(0, 4096)]" in install[0]

    def test_short_transfer_is_refused(self, monkeypatch):
        algo = self._algo()
        p, sent, fx = self._pod(monkeypatch, staged_reply=3)
        with pytest.raises(RuntimeError, match="transfer incomplete"):
            p.install_flm_algo(algo)

    def test_ensure_uses_the_pod_when_it_already_has_one(self, monkeypatch):
        p = Pod(addr4="10.0.0.1")
        monkeypatch.setattr(
            p, "exec",
            lambda code: "{'installed': True, 'name': 'ALREADY'}\n")
        monkeypatch.setattr(p, "resolve_flm_algo",
                            lambda **k: pytest.fail("should not resolve a pack"))
        assert p.ensure_flm_algo()["name"] == "ALREADY"

    def test_ensure_is_free_after_the_first_install(self, monkeypatch):
        p = Pod(addr4="10.0.0.1")
        calls = []
        monkeypatch.setattr(p, "exec", lambda code: calls.append(code) or
                            "{'installed': False}\n")
        monkeypatch.setattr(p, "resolve_flm_algo", lambda **k: self._algo())
        monkeypatch.setattr(p, "install_flm_algo",
                            lambda algo: {"installed": True, "name": "X"})

        p.ensure_flm_algo()
        before = len(calls)
        p.ensure_flm_algo()
        p.ensure_flm_algo()
        assert len(calls) == before, "cached install still talked to the pod"

    def test_ensure_re_resolves_when_a_named_device_disagrees_with_the_cache(
            self, monkeypatch):
        # Gap 7's own failure mode surviving inside the fix meant to close it:
        # a device= that disagrees with what is cached/installed must not be
        # silently ignored (naming a device is a request for that one, not a
        # hint the caller thinks force= might be needed) - otherwise a fresh
        # `pod dut flash --target X` process can flash a real DUT
        # with the wrong part's algorithm with no error.
        p = Pod(addr4="10.0.0.1")
        p._flm_installed = {"installed": True, "name": "nRF52840_xxAA"}
        monkeypatch.setattr(
            p, "exec", lambda code: pytest.fail("should not ask the pod - "
                                                "the client's own cache disagreed"))
        resolved = {}
        monkeypatch.setattr(
            p, "resolve_flm_algo",
            lambda **k: resolved.update(k) or {"name": k.get("device")})
        monkeypatch.setattr(p, "install_flm_algo",
                            lambda algo: {"installed": True, **algo})

        result = p.ensure_flm_algo(device="STM32F407VG")

        assert resolved.get("device") == "STM32F407VG"
        assert result["name"] == "STM32F407VG"

    def test_ensure_reuses_the_cache_when_the_named_device_matches(
            self, monkeypatch):
        p = Pod(addr4="10.0.0.1")
        p._flm_installed = {"installed": True, "name": "nRF52840_xxAA"}
        monkeypatch.setattr(
            p, "resolve_flm_algo",
            lambda **k: pytest.fail("should have reused the matching cache"))

        result = p.ensure_flm_algo(device="nRF52840_xxAA")

        assert result == {"installed": True, "name": "nRF52840_xxAA"}

    def _declared_pod(self, monkeypatch, pod_reports):
        from pod import cmsis_pack
        p = Pod.from_entry({"addr4": "10.0.0.1", "dut": {
            "target_family": "MIMXRT1052xxxxB",
            "flash_algorithm": "MIMXRT105x_QuadSPI_4KB_SEC"}})
        monkeypatch.setattr(p, "exec", lambda code: repr(pod_reports) + "\n")
        resolved = {}
        monkeypatch.setattr(
            cmsis_pack, "algo_for_device",
            lambda device, **k: resolved.update(device=device, **k) or
            {"name": device, "algorithm": k.get("algorithm"),
             "flash_base": 0x60000000, "flash_size": 0x800000})
        monkeypatch.setattr(p, "install_flm_algo",
                            lambda algo: {"installed": True, **algo})
        return p, resolved

    def test_ensure_replaces_a_pod_algorithm_other_than_the_declared_one(
            self, monkeypatch):
        # The pod holds the pack default (HyperFlash) from an earlier session;
        # running it against the board's QSPI part would fail or corrupt it.
        p, resolved = self._declared_pod(monkeypatch, {
            "installed": True, "name": "MIMXRT1052xxxxB",
            "algorithm": "MIMXRT105x_HYPER_256KB_SEC"})

        result = p.ensure_flm_algo()

        assert resolved["algorithm"] == "MIMXRT105x_QuadSPI_4KB_SEC"
        assert result["algorithm"] == "MIMXRT105x_QuadSPI_4KB_SEC"

    def test_ensure_keeps_a_pod_algorithm_matching_the_declared_one(
            self, monkeypatch):
        installed = {"installed": True, "name": "MIMXRT1052xxxxB",
                     "algorithm": "mimxrt105x_quadspi_4kb_sec"}
        p, resolved = self._declared_pod(monkeypatch, installed)

        assert p.ensure_flm_algo() == installed
        assert not resolved

    def test_declared_algorithm_does_not_follow_another_named_device(
            self, monkeypatch):
        p, resolved = self._declared_pod(monkeypatch, {"installed": False})

        p.ensure_flm_algo(device="nRF52840_xxAA")

        assert resolved["device"] == "nRF52840_xxAA"
        assert resolved["algorithm"] is None

    def test_ensure_always_resolves_fresh_when_an_explicit_pack_is_named(
            self, monkeypatch):
        # An explicit pack has no comparable field in the installed summary
        # to check for a match, so naming one always resolves fresh rather
        # than risk silently reusing an unrelated cached algorithm.
        p = Pod(addr4="10.0.0.1")
        p._flm_installed = {"installed": True, "name": "nRF52840_xxAA"}
        resolved = {}
        monkeypatch.setattr(
            p, "resolve_flm_algo",
            lambda **k: resolved.update(k) or {"name": "from-pack"})
        monkeypatch.setattr(p, "install_flm_algo",
                            lambda algo: {"installed": True, **algo})

        result = p.ensure_flm_algo(pack="/path/to/x.pack")

        assert resolved.get("pack") == "/path/to/x.pack"
        assert result["name"] == "from-pack"

    def test_resolve_needs_a_declared_device(self, monkeypatch):
        p = Pod(addr4="10.0.0.1")
        with pytest.raises(ValueError, match="no CMSIS device name"):
            p.resolve_flm_algo()

    def test_resolve_uses_the_registry_target_family(self, monkeypatch):
        from pod import cmsis_pack
        p = Pod.from_entry({"address": "10.0.0.1",
                            "dut": {"target_family": "nRF52840_xxAA"}})
        seen = {}
        monkeypatch.setattr(cmsis_pack, "algo_for_device",
                            lambda device, **kw: seen.update(
                                device=device, **kw) or {"name": device})
        p.resolve_flm_algo(addr=0x1000)
        assert seen["device"] == "nRF52840_xxAA"
        assert seen["addr"] == 0x1000
        assert seen["allow_download"] is False

    def test_resolve_clamps_flash_geometry_to_the_registry_when_declared(
            self, monkeypatch):
        # Gap 4 of cmsis-flash-completion.md: the registry describes the actual
        # part on the bench, the pack's own geometry only lays out the
        # algorithm - a pack that over-declares its size must not let
        # erase_all's sector sweep run past the end of real flash.
        from pod import cmsis_pack
        p = Pod.from_entry({"address": "10.0.0.1",
                            "dut": {"target_family": "nRF52840_xxAA",
                                    "flash_base": "0x0", "flash_size": "0x100000"}})
        monkeypatch.setattr(
            cmsis_pack, "algo_for_device",
            lambda device, **kw: {"name": device, "flash_base": 0x0,
                                  "flash_size": 0x200000})

        algo = p.resolve_flm_algo()

        assert algo["flash_base"] == 0x0
        assert algo["flash_size"] == 0x100000     # the registry's 1 MB, not the pack's 2 MB

    def test_resolve_leaves_pack_geometry_alone_without_a_registry_range(
            self, monkeypatch):
        from pod import cmsis_pack
        p = Pod.from_entry({"address": "10.0.0.1",
                            "dut": {"target_family": "nRF52840_xxAA"}})
        monkeypatch.setattr(
            cmsis_pack, "algo_for_device",
            lambda device, **kw: {"name": device, "flash_base": 0x0,
                                  "flash_size": 0x200000})

        algo = p.resolve_flm_algo()

        assert algo["flash_size"] == 0x200000

    def test_resolve_leaves_a_different_base_algorithm_untouched(
            self, monkeypatch):
        # A sub-region algorithm at a different base than the registry's main
        # flash (UICR, OTP, a second bank picked via addr=) describes memory
        # the registry's single declared range has no opinion on. Clamping it
        # anyway (as the first version of this fix did) rewrote a 4 KB UICR
        # algorithm to claim 1 MB of main flash on the real nRF52840 pack,
        # and would index its own sector map against the wrong origin on any
        # part where the map is non-uniform.
        from pod import cmsis_pack
        p = Pod.from_entry({"address": "10.0.0.1",
                            "dut": {"target_family": "nRF52840_xxAA",
                                    "flash_base": "0x0", "flash_size": "0x100000"}})
        monkeypatch.setattr(
            cmsis_pack, "algo_for_device",
            lambda device, **kw: {"name": device, "flash_base": 0x10001000,
                                  "flash_size": 0x1000,
                                  "sectors": [(0, 0x1000)]})

        algo = p.resolve_flm_algo(addr=0x10001000)

        assert algo["flash_base"] == 0x10001000
        assert algo["flash_size"] == 0x1000


def _b64_of(algo):
    import base64
    return base64.b64encode(algo["instructions"]).decode("ascii")


# ── a link this host already holds is reused, not rebuilt ──────────────────


class TestForwardedLinkIsReused:
    """The pod's usbip server allows one import per busid, so rebuilding a link
    this host already holds is both refused and pointless. Both the attach and
    the exec path have to notice."""

    def _pod(self, runner=None):
        return Pod(address=ADDRESS, repl_port=PORT, runner=runner)

    def test_usbip_attach_returns_the_held_attachment(self, monkeypatch):
        p = self._pod()
        monkeypatch.setattr(p, "attached_ports", lambda: [0])
        monkeypatch.setattr("pod.usbip.forwarded_tty", lambda *a, **k: "/dev/ttyACM6")
        monkeypatch.setattr("pod.usbip.ports",
                            lambda **k: [{"port": 0, "remote": "x",
                                          "busid": "1-1"}])
        monkeypatch.setattr("pod.usbip.ensure_server",
                            lambda *a, **k: pytest.fail("touched the pod REPL"))
        monkeypatch.setattr("pod.usbip.attach",
                            lambda *a, **k: pytest.fail("re-imported"))

        dev = p.usbip_attach()

        assert dev["already_attached"] is True
        assert dev["tty"] == "/dev/ttyACM6"
        assert dev["busid"] == "1-1"
        assert dev["port"] == 0

    def test_dut_exec_uses_the_held_tty_without_rebuilding(self, monkeypatch):
        runs = []

        def runner(argv, **kw):
            runs.append(argv)
            return SimpleNamespace(returncode=0, stdout="54\n", stderr="")

        p = self._pod(runner)
        # Unmocked, this calls attached_ports() -> usbip.ports() -> a real
        # `sudo usbip port` subprocess. That alone was a pre-existing flake:
        # time.sleep is patched process-wide below (pod.client.time IS the
        # shared time module, not a copy), so CPython's own subprocess.Popen
        # timeout-poll loop (Lib/subprocess.py's _wait, exponential-backoff
        # time.sleep calls while reaping the child) got swept into `slept`
        # whenever the real subprocess took a few OS-scheduler ticks longer to
        # reap under load on a shared machine - intermittent, and nothing to
        # do with the code under test. forwarded_tty is already faked to
        # ignore its argument, so the value here is arbitrary.
        monkeypatch.setattr(p, "attached_ports", lambda: [0])
        monkeypatch.setattr("pod.usbip.forwarded_tty", lambda *a, **k: "/dev/ttyACM6")
        slept = []
        monkeypatch.setattr("pod.client.time.sleep", lambda s: slept.append(s))
        monkeypatch.setattr(p, "usbip_detach",
                            lambda *a, **k: pytest.fail("detached a live link"))
        monkeypatch.setattr(p, "usbip_attach",
                            lambda *a, **k: pytest.fail("re-attached"))

        res = p.dut_exec("print(6*9)")

        assert res["reattached"] is False
        assert res["tty"] == "/dev/ttyACM6"
        assert slept == []                      # none of the settle delays run
        assert runs[0][:3] == ["mpremote", "connect", "/dev/ttyACM6"]

    def test_dut_exec_rebuilds_when_nothing_is_attached(self, monkeypatch):
        def runner(argv, **kw):
            return SimpleNamespace(returncode=0, stdout="ok\n", stderr="")

        p = self._pod(runner)
        # Same gap as the sibling test above: unmocked, this calls a real
        # `sudo usbip port` subprocess for a result forwarded_tty ignores
        # anyway (it is faked to always report nothing attached).
        monkeypatch.setattr(p, "attached_ports", lambda: [])
        monkeypatch.setattr("pod.usbip.forwarded_tty", lambda *a, **k: None)
        monkeypatch.setattr("pod.usbip.list_remote", lambda *a, **k: [{"busid": "1-1"}])
        monkeypatch.setattr("pod.client.time.sleep", lambda s: None)
        monkeypatch.setattr(p, "usbip_detach", lambda *a, **k: {"detached": []})
        monkeypatch.setattr(p, "usbip_attach",
                            lambda *a, **k: {"tty": "/dev/ttyACM9"})

        res = p.dut_exec("print(1)")

        assert res["reattached"] is True
        assert res["tty"] == "/dev/ttyACM9"


# ── a forwarded tty is scoped to the pod that forwarded it ─────────────────


class TestForwardedTtyIsPodScoped:
    """Every forwarded device looks alike from a device node, so an unscoped
    lookup would hand one pod's caller another pod's DUT. The vhci status table
    maps a port to the local bus address the tty's own sysfs path spells, which
    is the link between them."""

    STATUS = (
        "hub port sta spd dev      sockfd local_busid\n"
        "hs  0000 006 002 00010001 000003 5-1\n"
        "hs  0001 006 002 00010002 000004 5-2\n"
        "hs  0002 004 000 00000000 000000 0-0\n"
    )

    def test_parses_only_ports_in_use(self):
        from pod import usbip
        assert usbip.parse_vhci_status(self.STATUS) == {0: "5-1", 1: "5-2"}

    def test_empty_and_garbage_are_tolerated(self):
        from pod import usbip
        assert usbip.parse_vhci_status("") == {}
        assert usbip.parse_vhci_status("header only\n") == {}
        assert usbip.parse_vhci_status("hub port\nnot a row\n") == {}

    def test_no_ports_means_no_tty(self):
        from pod import usbip
        assert usbip.forwarded_tty([], _status={0: "5-1"}) is None
        assert usbip.forwarded_tty(None, _status={0: "5-1"}) is None

    def test_a_port_this_pod_does_not_hold_is_not_matched(self):
        from pod import usbip
        # port 7 is not in the status table at all
        assert usbip.forwarded_tty([7], _status={0: "5-1"}) is None


class TestUsbipAttachShape:
    def test_already_attached_carries_the_same_keys_as_a_fresh_attach(self, monkeypatch):
        p = Pod(address=ADDRESS, repl_port=PORT)
        monkeypatch.setattr(p, "attached_ports", lambda: [0])
        monkeypatch.setattr("pod.usbip.forwarded_tty", lambda *a, **k: "/dev/ttyACM6")
        monkeypatch.setattr("pod.usbip.ports",
                            lambda **k: [{"port": 0, "remote": "x", "busid": "1-1"}])
        monkeypatch.setattr("pod.usbip.list_remote",
                            lambda *a, **k: [{"busid": "1-1", "vid": "f055",
                                              "pid": "9802"}])
        dev = p.usbip_attach()
        # the CLI prints dev['vid']/dev['pid'] outside its try block, so a missing
        # key here is an unhandled traceback rather than a message
        for key in ("busid", "vid", "pid", "tty"):
            assert key in dev, key
        assert dev["already_attached"] is True

    def test_ids_are_read_locally_without_touching_the_pod(self, monkeypatch):
        """The ids come from the tty's own sysfs node. Querying the pod for them
        would put a round trip on the one route whose purpose is to touch it."""
        p = Pod(address=ADDRESS, repl_port=PORT)
        monkeypatch.setattr(p, "attached_ports", lambda: [0])
        monkeypatch.setattr("pod.usbip.forwarded_tty", lambda *a, **k: "/dev/ttyACM6")
        monkeypatch.setattr("pod.usbip.ports", lambda **k: [])
        monkeypatch.setattr("pod.usbip.tty_usb_ids", lambda tty: ("f055", "9802"))
        monkeypatch.setattr("pod.usbip.list_remote",
                            lambda *a, **k: pytest.fail("queried the pod"))
        dev = p.usbip_attach()
        assert (dev["vid"], dev["pid"]) == ("f055", "9802")

    def test_ids_absent_rather_than_fatal_when_sysfs_says_nothing(self, monkeypatch):
        p = Pod(address=ADDRESS, repl_port=PORT)
        monkeypatch.setattr(p, "attached_ports", lambda: [0])
        monkeypatch.setattr("pod.usbip.forwarded_tty", lambda *a, **k: "/dev/ttyACM6")
        monkeypatch.setattr("pod.usbip.ports", lambda **k: [])
        monkeypatch.setattr("pod.usbip.tty_usb_ids", lambda tty: (None, None))
        dev = p.usbip_attach()
        assert dev["vid"] is None and dev["tty"] == "/dev/ttyACM6"


class TestStaleForwardedTtyIsRebuilt:
    """A device node surviving a DUT re-enumeration is the stale-export case; the
    reuse fast path must not turn that into a reported DUT error."""

    def test_a_reused_tty_that_fails_is_rebuilt_once(self, monkeypatch):
        calls = []

        def runner(argv, **kw):
            calls.append(argv[2])
            if argv[2] == "/dev/stale":
                # what a vanished device looks like, not a DUT-side error
                return SimpleNamespace(returncode=1, stdout="",
                                       stderr="failed to access /dev/stale")
            return SimpleNamespace(returncode=0, stdout="ok\n", stderr="")

        p = Pod(address=ADDRESS, repl_port=PORT, runner=runner)
        monkeypatch.setattr("pod.client.time.sleep", lambda s: None)
        monkeypatch.setattr(p, "attached_ports", lambda: [0])
        monkeypatch.setattr("pod.usbip.forwarded_tty", lambda *a, **k: "/dev/stale")
        monkeypatch.setattr(p, "_rebuild_dut_link", lambda: "/dev/fresh")

        res = p.dut_exec("print(1)")

        assert "/dev/stale" in calls and "/dev/fresh" in calls
        assert res["tty"] == "/dev/fresh"
        assert res["reattached"] is True
        assert res["returncode"] == 0

    def test_a_dut_side_exception_does_not_rebuild_or_rerun(self, monkeypatch):
        """A traceback is a working link running failing code. Rebuilding on it
        would tear the link down and execute the caller's code a second time."""
        calls = []

        def runner(argv, **kw):
            calls.append(argv[2])
            return SimpleNamespace(
                returncode=1, stdout="",
                stderr="Traceback (most recent call last):\n  ZeroDivisionError")

        p = Pod(address=ADDRESS, repl_port=PORT, runner=runner)
        monkeypatch.setattr("pod.client.time.sleep", lambda s: None)
        monkeypatch.setattr(p, "attached_ports", lambda: [0])
        monkeypatch.setattr("pod.usbip.forwarded_tty", lambda *a, **k: "/dev/ttyACM6")
        monkeypatch.setattr(p, "_rebuild_dut_link",
                            lambda: pytest.fail("rebuilt on a DUT-side error"))

        res = p.dut_exec("1/0")

        assert calls == ["/dev/ttyACM6"]        # ran exactly once
        assert res["returncode"] == 1
        assert "ZeroDivisionError" in res["stderr"]



# ── a busy pod is not a broken pod ─────────────────────────────────────────


class TestBusyIsNotAFault:
    """The documented response to an unreachable pod is reset and power-cycle.
    Against a pod that is merely in use, that destroys another agent's session,
    so contention has to be classified apart from a transport fault."""

    def test_the_pods_own_busy_line_is_recognised(self):
        from pod.client import _classify_exec_failure as c
        reason = c("annealage-pod: BUSY - REPL in use by another client", "")
        assert "busy" in reason.lower()

    def test_both_swd_busy_messages_are_recognised(self):
        from pod.client import _classify_exec_failure as c
        live = "Exception: annealage-pod: SWD BUSY - held by agent-a 2s ago"
        sticky = ("Exception: annealage-pod: SWD BUSY - used by agent-a 3s ago, "
                  "lease released; retry after the sticky window (5s)")
        for line in (live, sticky):
            assert c(line, "") == "pod SWD busy (held by another caller)"

    def test_a_dropped_connection_reads_as_contention_not_a_fault(self):
        """The pod closes the socket on a second REPL client, which is what an
        agent actually sees when it collides."""
        from pod.client import _classify_exec_failure as c
        reason = c("read failed: [Errno 104] Connection reset by peer", "")
        assert "already in use" in reason
        assert "raw-REPL entry" not in reason

    def test_genuine_transport_faults_are_still_transport_faults(self):
        from pod.client import _classify_exec_failure as c
        assert c("could not enter raw repl", "") == \
            "raw-REPL entry / connection failed"
        assert c("operation timed out", "") == "timeout reaching the pod"
        assert c("Traceback ... ZeroDivisionError", "") == "exception on the pod"

    def test_the_busy_message_warns_against_resetting(self):
        from pod.client import PodExecError
        exc = PodExecError("exec", 1, "",
                           "annealage-pod: BUSY - REPL in use by another client",
                           caller="agent-b:corona@carbon")
        assert exc.busy is True
        text = str(exc)
        assert "do not reset" in text.lower()
        assert "agent-b:corona@carbon" in text

    def test_a_real_fault_carries_no_such_hint(self):
        from pod.client import PodExecError
        exc = PodExecError("exec", 1, "", "could not enter raw repl")
        assert exc.busy is False
        assert "do not reset" not in str(exc).lower()


class TestCallerIdentity:
    """A label, not a credential: nothing checks it and it grants nothing. Its
    only job is to let a refusal name a party."""

    def test_pod_caller_env_wins(self, monkeypatch):
        from pod.client import resolve_caller
        monkeypatch.setenv("POD_CALLER", "agent-a:corona@carbon")
        monkeypatch.delenv("CLAUDE_NET_AGENT", raising=False)
        assert resolve_caller() == "agent-a:corona@carbon"

    def test_the_agent_name_wins_over_the_env(self, monkeypatch):
        from pod.client import resolve_caller
        monkeypatch.setenv("CLAUDE_NET_AGENT", "usbhost:corona@carbon")
        monkeypatch.setenv("POD_CALLER", "ignored")
        assert resolve_caller() == "usbhost:corona@carbon"

    def test_falls_back_to_user_host_pid(self, monkeypatch):
        from pod.client import resolve_caller
        monkeypatch.delenv("CLAUDE_NET_AGENT", raising=False)
        monkeypatch.delenv("POD_CALLER", raising=False)
        name = resolve_caller()
        assert "@" in name and "/" in name

    def test_blank_env_does_not_win(self, monkeypatch):
        from pod.client import resolve_caller
        monkeypatch.setenv("POD_CALLER", "   ")
        monkeypatch.delenv("CLAUDE_NET_AGENT", raising=False)
        assert resolve_caller().strip() != ""
        assert resolve_caller() != "   "

    def test_a_client_carries_one(self):
        p = Pod(address=ADDRESS, repl_port=PORT)
        assert p.caller and isinstance(p.caller, str)


class TestExecWaitsOutStickyWindow:
    """The pod refuses a guarded op for a few seconds after another caller used
    the session. Guarded commands wait that out; arbitrary code never does,
    because retrying would re-run any side effect that came before the refusal.
    """

    STICKY = ("Exception: annealage-pod: SWD BUSY - used by a 1s ago, "
              "lease released; retry in 4s")
    HELD = "Exception: annealage-pod: SWD BUSY - held by a 2s ago"

    def _pod(self, outputs):
        """A pod whose runner replays `outputs` ((returncode, stderr) pairs,
        the last one repeating) against a fake clock that only sleep advances."""
        calls = []
        now = [0.0]

        def runner(argv, **kw):
            calls.append(argv)
            rc, err = outputs[min(len(calls), len(outputs)) - 1]
            return SimpleNamespace(returncode=rc, stdout="out", stderr=err)

        def sleep(seconds):
            now[0] += seconds

        pod = Pod(address=ADDRESS, repl_port=PORT, runner=runner,
                  clock=lambda: now[0], sleep=sleep)
        return pod, calls, now

    def test_a_guarded_op_waits_out_the_sticky_refusal(self):
        p, calls, _ = self._pod([(1, self.STICKY), (0, "")])
        assert p.resume_dut() == {"raw": "out"}
        assert len(calls) == 2

    def test_a_held_lease_is_reported_at_once(self):
        p, calls, _ = self._pod([(1, self.HELD), (0, "")])
        with pytest.raises(PodExecError):
            p.resume_dut()
        assert len(calls) == 1

    def test_a_window_that_never_ends_gives_up_after_the_sticky_budget(self):
        from pod.client import SWD_STICKY_RETRY_S
        p, calls, now = self._pod([(1, self.STICKY)])
        with pytest.raises(PodExecError) as err:
            p.resume_dut()
        assert err.value.busy
        assert SWD_STICKY_RETRY_S <= now[0] < SWD_STICKY_RETRY_S + 2

    def test_arbitrary_code_is_never_retried(self):
        p, calls, _ = self._pod([(1, self.STICKY), (0, "")])
        with pytest.raises(PodExecError):
            p.exec("x = 1; import annealage_pod.debug.ops as o; o.halt(caller='c')")
        assert len(calls) == 1


class TestResetDut:
    """reset_dut builds the pod's ops.reset command from its arguments."""

    @pytest.fixture
    def pod(self, pod_fake, fake_runner, monkeypatch):
        monkeypatch.setattr(pod_fake, "_gate_usbip", lambda force: None)
        monkeypatch.setattr(pod_fake, "attached_ports", lambda: [])
        fake_runner.return_value = MagicMock(
            stdout="{'ok': True, 'mode': 'x'}\n", returncode=0, stderr="")
        return pod_fake

    @staticmethod
    def _code(fake_runner):
        return fake_runner.call_args[0][0][-1]

    def test_the_default_reset_carries_no_hold_ms(self, pod, fake_runner):
        # A pod running firmware from before hold_ms existed rejects the
        # keyword, so it is only sent when the caller asked for it.
        pod.reset_dut("sysreset")
        assert "hold_ms" not in self._code(fake_runner)

    def test_an_nrst_hold_reaches_the_pod(self, pod, fake_runner):
        pod.reset_dut("nrst", hold_ms=200)
        code = self._code(fake_runner)
        assert "o.reset('nrst'" in code
        assert "hold_ms=200" in code

    def test_an_nrst_reset_without_hold_uses_the_pods_default(self, pod, fake_runner):
        pod.reset_dut("nrst")
        assert "hold_ms" not in self._code(fake_runner)

    @pytest.mark.parametrize("mode, hold_ms", [
        ("sysreset", 100),     # only nrst holds a line
        ("halt", 100),
        ("nrst", 0),
        ("nrst", -5),
        ("nrst", 5001),
        ("nrst", True),
        ("nrst", 1.5),
    ])
    def test_a_hold_ms_that_cannot_take_effect_is_refused_before_the_pod(
            self, pod, fake_runner, mode, hold_ms):
        with pytest.raises(ValueError, match="hold_ms"):
            pod.reset_dut(mode, hold_ms=hold_ms)
        fake_runner.assert_not_called()


@pytest.mark.parametrize("field", ["conn", "connection"])
def test_entry_direct_usb_uses_tty_without_pod(field, monkeypatch, tmp_path):
    monkeypatch.setenv("ANNEALAGE_POD_LOCK_DIR", str(tmp_path))
    tty = "/dev/serial/by-id/direct"
    runner = MagicMock(return_value=SimpleNamespace(returncode=0, stdout="ok", stderr=""))
    pod = Pod.from_entry({"addr4": "10.0.0.1",
                          "dut": {"usb": {field: "agent-direct", "tty": tty}}},
                         runner=runner)
    monkeypatch.setattr(pod, "attached_ports", lambda: pytest.fail("USB/IP queried"))
    monkeypatch.setattr(pod, "usbip_attach", lambda **kw: pytest.fail("USB/IP attached"))
    assert pod.dut_tty() == tty
    assert pod.dut_exec("print(1)")["tty"] == tty
    assert runner.call_args.args[0] == ["mpremote", "connect", tty, "resume", "exec", "print(1)"]


@pytest.mark.parametrize("method", ["dut_tty", "dut_exec"])
def test_entry_direct_usb_missing_tty_refuses_before_pod(method, monkeypatch):
    from pod.routes import RouteError
    pod = Pod.from_entry({"addr4": "10.0.0.1",
                          "dut": {"usb": {"connection": "agent-direct"}}})
    monkeypatch.setattr(pod, "attached_ports", lambda: pytest.fail("USB/IP queried"))
    with pytest.raises(RouteError, match="tty"):
        getattr(pod, method)(*(["x"] if method == "dut_exec" else []))


def test_host_session_holds_tty_lock_until_close(monkeypatch, tmp_path):
    from pod.client import PodConflictError
    monkeypatch.setenv("ANNEALAGE_POD_LOCK_DIR", str(tmp_path))
    pod = Pod.detached()
    session = MagicMock()
    monkeypatch.setattr(pod, "_open_session", lambda *a, **kw: session)
    monkeypatch.setattr(pod, "_dut_exec_on", lambda *a, **kw: {
        "returncode": 0, "stdout": "", "stderr": "", "transport_error": False})
    opened = pod.open_session(device="/dev/serial/by-id/direct")
    with pytest.raises(PodConflictError):
        pod.direct_exec("/dev/serial/by-id/direct", "x")
    opened.close()
    assert pod.direct_exec("/dev/serial/by-id/direct", "x")["returncode"] == 0


def test_entry_top_level_direct_route_overrides_forwarded_usb(monkeypatch, tmp_path):
    monkeypatch.setenv("ANNEALAGE_POD_LOCK_DIR", str(tmp_path))
    tty = "/dev/serial/by-id/override"
    runner = MagicMock(return_value=SimpleNamespace(returncode=0, stdout="", stderr=""))
    pod = Pod.from_entry({"addr4": "10.0.0.1",
                          "usb": {"via": "agent-direct", "tty": tty},
                          "dut": {"usb": {"conn": "pod-host", "tty": "/dev/wrong"}}},
                         runner=runner)
    monkeypatch.setattr(pod, "attached_ports", lambda: pytest.fail("USB/IP queried"))
    assert pod.dut_tty() == tty
    assert pod.dut_exec("x")["tty"] == tty


def test_stopped_session_releases_tty_for_another_client(monkeypatch, tmp_path):
    import threading
    from pod.client import PodConflictError
    from pod.session import ReplSession

    monkeypatch.setenv("ANNEALAGE_POD_LOCK_DIR", str(tmp_path))
    drop = threading.Event()

    class Serial:
        def read(self, size):
            assert drop.wait(2)
            raise OSError("disconnected")

    transport = SimpleNamespace(serial=Serial(), close=lambda: None)
    monkeypatch.setattr(ReplSession, "_make_transport", lambda self: transport)
    tty = "/dev/serial/by-id/direct"
    first = Pod.detached()
    second = Pod.detached()
    monkeypatch.setattr(second, "_dut_exec_on", lambda *a, **kw: {
        "returncode": 0, "stdout": "", "stderr": "", "transport_error": False})
    session = first.open_session(device=tty, reconnect=False)
    try:
        with pytest.raises(PodConflictError):
            second.direct_exec(tty, "x")
        drop.set()
        session._thread.join(timeout=2)
        assert not session.running
        assert second.direct_exec(tty, "x")["returncode"] == 0
    finally:
        drop.set()
        session.close()
