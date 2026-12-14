"""Pod control client built on ampremote.

One Pod instance per pod. All transport goes through ampremote using the
socket://HOST:PORT connect form; no soft reset is performed by default.

The subprocess runner is injected (default subprocess.run) so tests can
pass a fake without invoking the real ampremote.

Stubbed methods raise NotImplementedError with the phase they're pending:
  usbip_attach          - pending Phase 4 (DUT USB host + USB/IP)
  telemetry             - pending Phase 5 (INA228; custom carrier hardware)
"""

import ast
import base64 as _b64
import getpass
import ipaddress
import os
import socket
import struct
import sys
import threading
import time
import subprocess as _subprocess
from typing import Callable, List, Optional

from pod import uart as _uart
from pod import podlog as _podlog
from pod.backend import DebugBackend, check_hold_ms, check_write_protect
from pod.routes import dut_direct_tty, is_local_bench
from pod.target import STREAM_CONNECT_S, TargetResolver, connect_stream


# Default SWD clock divisor the host asks the pod to run at. Mirrors the pod's
# own default (annealage_pod.debug.swd_pio.DEFAULT_CLKDIV) so a host command that
# does not override clkdiv lands on the same spec-compliant clock the pod would
# pick on its own; the two live in separate codebases (host Python vs on-pod
# MicroPython) and cannot share the literal, so both name a documented constant.
# clkdiv=16 keeps the nRF52840 SWDCLK inside its 8 MHz maximum (see swd_pio.py).
DEFAULT_SWD_CLKDIV = 16


def _iid6(addr):
    """The 64-bit EUI-64 interface identifier (low 64 bits) of an IPv6 address,
    or None if `addr` is not an IPv6 literal.

    The pod's IPv6 addresses are SLAAC/EUI-64 derived, so its ULA, any global,
    and its link-local all share one interface id built from the CYW43 MAC. That
    id is stable across a ULA-prefix change or a newly-advertised global prefix,
    and is unique per NIC (a MAC cannot collide), so it identifies the pod's
    interface regardless of which prefix a vhci port happened to attach over.
    Strips a %zone and surrounding brackets first.
    """
    a = (addr or "").split("%")[0].strip().rstrip(".")
    if a.startswith("[") and a.endswith("]"):
        a = a[1:-1]
    try:
        ip = ipaddress.ip_address(a)
    except ValueError:
        return None
    if ip.version != 6:
        return None
    return int(ip) & 0xFFFFFFFFFFFFFFFF


_AMPREMOTE_EXE = None


def _ampremote_exe() -> str:
    """Path to the ampremote CLI belonging to this interpreter.

    pod.client shells out to the ampremote CLI while pod.session imports
    mpremote in-process. Those must be the same distribution: ampremote ships
    both, so a single install satisfies both, but only if the subprocess
    resolves to the install this interpreter came from. A bare name would go
    through PATH instead and can pick up an unrelated copy, which silently
    puts the two transports on different code. Looking next to sys.executable
    makes them agree by construction in a venv, a uv tool install or a system
    install; the bare name remains as a fallback for layouts that put the
    script elsewhere.
    """
    global _AMPREMOTE_EXE
    if _AMPREMOTE_EXE is None:
        candidate = os.path.join(os.path.dirname(sys.executable), "ampremote")
        _AMPREMOTE_EXE = (candidate if os.access(candidate, os.X_OK)
                          else "ampremote")
    return _AMPREMOTE_EXE


def _last_dict(stdout: str) -> dict:
    """Parse the last printed dict literal from on-pod stdout."""
    for line in reversed((stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return ast.literal_eval(line)
            except (ValueError, SyntaxError):
                pass
    return {"raw": stdout}


def _last_int(stdout: str, default: int = 0) -> int:
    """Parse the last printed integer from on-pod stdout."""
    for line in reversed((stdout or "").strip().splitlines()):
        line = line.strip()
        try:
            return int(line)
        except ValueError:
            pass
    return default


# What the pod says when its single REPL slot is already taken, and what the
# host sees when the pod drops the connection for the same reason. Checked
# before the transport signatures, because a busy pod IS a refused connection
# and would otherwise be labelled a fault: the documented response to a broken
# pod is reset and power-cycle, which is exactly the wrong move against a pod
# that is merely in use, and destroys another agent's session.
BUSY_MARKERS = ("busy - repl in use", "repl in use by another client",
                "annealage-pod: busy")
REFUSED_MARKERS = ("connection reset by peer", "connection refused")

# ops.SwdBusy (the phase-7 re-entrancy guard) raises this on the pod when a
# guarded op is refused; it surfaces here as a plain traceback line in the
# exec's own output, not a closed connection, so it needs its own marker
# rather than falling into the generic "exception on the pod" bucket.
SWD_BUSY_MARKERS = ("annealage-pod: swd busy",)

# How long exec(retry_sticky=True) waits out the pod's sticky SWD window
# (another caller used the session moments ago) before reporting it busy.
SWD_STICKY_RETRY_S = 8.0

# How long a data-socket connect polls for a listener whose pod command is a
# guarded op: that command may itself wait out the sticky window first.
_GUARDED_CONNECT_S = SWD_STICKY_RETRY_S + STREAM_CONNECT_S
_FLASH_WORKER_GRACE_S = 5.0
_FLASH_WORKER_STOP_S = 2.0


def _classify_exec_failure(stderr, stdout):
    """Best-effort label for why a pod exec failed, from ampremote output.

    Distinguishes a pod whose REPL is held by someone else, or whose shared
    SWD session is held by someone else, from a pod that cannot be reached at
    all. Those need opposite responses, and only one of them is a fault.
    """
    blob = ((stderr or "") + "\n" + (stdout or "")).lower()
    if any(s in blob for s in SWD_BUSY_MARKERS):
        return "pod SWD busy (held by another caller)"
    if any(s in blob for s in BUSY_MARKERS):
        return "pod REPL busy (held by another client)"
    if any(s in blob for s in REFUSED_MARKERS):
        # The pod closes the connection on a second REPL client, so this is
        # most often contention rather than a dead pod. Hedged deliberately:
        # the host cannot tell this apart from a genuine network drop.
        return "pod closed the connection (usually its REPL is already in use)"
    if "timed out" in blob or "timeout" in blob:
        return "timeout reaching the pod"
    if any(s in blob for s in ("could not enter raw repl", "failed to access",
                               "no device", "could not connect",
                               "no serial device")):
        return "raw-REPL entry / connection failed"
    if "syntaxerror" in blob:
        return "syntax error in the submitted code"
    if "traceback" in blob or "error:" in blob:
        return "exception on the pod"
    return "exec error"


def resolve_caller():
    """A name for whoever is driving this client, for refusals to quote.

    A label, not a credential: nothing checks it and it grants nothing. Its only
    job is to let a collision say who the other party is instead of presenting as
    a broken pod. Resolution order, first hit wins: the claude-net agent name
    (agents already carry session:user@host), the POD_CALLER environment
    variable, then user@host/pid.
    """
    for var in ("CLAUDE_NET_AGENT", "POD_CALLER"):
        value = os.environ.get(var)
        if value and value.strip():
            return value.strip()
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - no passwd entry in some containers
        user = os.environ.get("USER") or "unknown"
    return "%s@%s/%d" % (user, socket.gethostname().split(".")[0], os.getpid())


# Core register selector names -> regsel, mirroring swd_dap.CortexM numbering
# (and the host gdbserver REG_MAP). Accepted by read_reg/write_reg in place of
# the bare integer so an agent can say "pc" instead of 15.
_REG_NAMES = {
    "r0": 0, "r1": 1, "r2": 2, "r3": 3, "r4": 4, "r5": 5, "r6": 6, "r7": 7,
    "r8": 8, "r9": 9, "r10": 10, "r11": 11, "r12": 12,
    "sp": 13, "lr": 14, "pc": 15, "xpsr": 16, "msp": 17, "psp": 18,
}


def _resolve_regsel(reg) -> int:
    """Resolve a register name or number to a regsel int (0..18).

    Accepts an int, a name (pc/sp/lr/r0..), or a numeric string (the CLI passes
    its positional arg as a string, so "15"/"0x0f" must work too). Raises
    ValueError for an unknown name or an out-of-range number, so a bad regsel
    fails locally instead of after a pod round-trip.
    """
    hi = max(_REG_NAMES.values())
    if isinstance(reg, str):
        key = reg.strip().lower()
        if key in _REG_NAMES:
            return _REG_NAMES[key]
        try:
            regsel = int(key, 0)
        except ValueError:
            raise ValueError(
                "unknown register %r (use 0..%d or %s)"
                % (reg, hi, "/".join(_REG_NAMES)))
    else:
        regsel = int(reg)
    if not 0 <= regsel <= hi:
        raise ValueError("regsel %d out of range 0..%d" % (regsel, hi))
    return regsel


class PodExecError(RuntimeError):
    """A pod exec failed. Carries the classified reason plus the ampremote
    stdout/stderr, so callers see WHY (raw-REPL entry vs device exception vs
    timeout) rather than a bare non-zero exit."""

    def __init__(self, verb, returncode, stdout, stderr, caller=None):
        self.returncode = returncode
        self.stdout = (stdout or "").strip()
        self.stderr = (stderr or "").strip()
        self.reason = _classify_exec_failure(self.stderr, self.stdout)
        self.caller = caller
        self.busy = self.reason.startswith("pod REPL busy") or \
            self.reason.startswith("pod SWD busy") or \
            self.reason.startswith("pod closed the connection")
        detail = self.stderr or self.stdout
        last = detail.splitlines()[-1] if detail else ""
        hint = ""
        if self.busy:
            # Say what to do instead, because the reflex for an unreachable pod
            # is a reset, and that would take another agent's session with it.
            hint = (" - this is contention, not a fault: wait and retry, or "
                    "check who holds it. Do NOT reset or power-cycle the pod")
            if caller:
                hint += " (this client is %s)" % caller
        super().__init__(
            "pod %s failed: %s (exit %s)%s%s"
            % (verb, self.reason, returncode,
               (": " + last) if last else "", hint))


class LocalBenchError(RuntimeError):
    """A pod operation was asked of a bench that has no pod."""


class PodConflictError(RuntimeError):
    """A displacing operation was refused because another caller holds the
    resource it would tear down. Raised host-side, before any pod round trip
    that would do the damage - distinct from PodExecError.busy, which is a
    REPL contention error surfaced only after the pod has already refused a
    connection. Carries the pod's holder record for `resource` so a caller
    can decide whether to ask before retrying with force=True."""

    def __init__(self, resource, holder, caller=None):
        self.resource = resource
        self.holder = holder or {}
        self.caller = caller
        who = self.holder.get("caller") or "another caller"
        super().__init__(
            "refused: %s is held by %s - this would displace a live session; "
            "pass force=True to bump it (this client is %s)"
            % (resource, who, caller or "unknown"))


class Pod(DebugBackend):
    """Control client for a single Annealage Pod over ampremote socket transport.

    Also the pod debug backend: the on-pod SWD stack behind the ``dut_*`` ops.
    """

    backend_name = "pod"

    def __init__(
        self,
        address: Optional[str] = None,
        repl_port: int = 8266,
        runner: Optional[Callable] = None,
        *,
        hostname: Optional[str] = None,
        addr6=None,
        addr4: Optional[str] = None,
        fingerprint: Optional[str] = None,
        resolver: Optional[TargetResolver] = None,
        clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], None]] = None,
    ):
        """Create a Pod client.

        The connect target is chosen by a TargetResolver from the pod's stable
        handles (mDNS hostname + IPv6) and DHCP IPv4, verifying identity before
        trusting an address that drifts (see pod.target). Every transport - the
        ampremote socket REPL and the raw flash/read/LA/gdb sockets - shares the
        one resolution.

        Args:
            address: a single literal/hostname (back-compat). Classified into
                the right handle when no explicit handle is given; a bare IPv4
                stays network-free (the resolver trusts the lone address).
            repl_port: TCP port of the ampremote socket REPL.
            runner: Callable with the same signature as subprocess.run.
                    Defaults to subprocess.run. Inject a fake for testing.
            hostname/addr6/addr4/fingerprint: the registry handles.
            resolver: inject a pre-built TargetResolver (tests / reuse).
            clock/sleep: monotonic-seconds and sleep callables used to pace the
                sticky-window retry and the data-socket connect poll. Inject
                fakes for testing.
        """
        self.repl_port = repl_port
        self._runner = runner if runner is not None else _subprocess.run
        # Looked up at call time, so a patched time.sleep still applies.
        self._now = clock if clock is not None else (lambda: time.monotonic())
        self._pause = sleep if sleep is not None else (lambda s: time.sleep(s))
        # A label for whoever is driving this client, resolved once. It grants
        # nothing and nothing checks it; its job is to let a refusal name a
        # party instead of reading as a broken pod.
        self.caller = resolve_caller()
        self._seed_address = address
        if resolver is not None:
            self._resolver = resolver
        else:
            if address is not None and not (hostname or addr6 or addr4):
                try:
                    if ipaddress.ip_address(address).version == 6:
                        addr6 = [address]
                    else:
                        addr4 = address
                except ValueError:
                    hostname = address
            self._resolver = TargetResolver(
                hostname=hostname, addr6=addr6, addr4=addr4,
                fingerprint=fingerprint, repl_port=repl_port)

    @classmethod
    def from_entry(cls, entry: dict, runner: Optional[Callable] = None) -> "Pod":
        """Build a Pod from a registry entry, wiring the full handle set.

        Also captures DUT flash geometry (flash_base + flash_size from the
        declared dut block) so the ELF flash path can derive flash_ranges
        without hardcoding target addresses, the declared target_family,
        which is the CMSIS device name the generic FLM path resolves a pack
        with, and the declared flash_algorithm, which picks one of that
        device's algorithms when the board's flash is not the pack default.

        Raises LocalBenchError for an entry with no pod handles.
        """
        if is_local_bench(entry):
            raise LocalBenchError(
                "this entry is a local bench with no pod; the operation needs a pod")
        pod = cls(
            address=entry.get("address"),
            repl_port=entry.get("repl_port", 8266),
            runner=runner,
            hostname=entry.get("hostname"),
            addr6=entry.get("addr6"),
            addr4=entry.get("addr4"),
            fingerprint=entry.get("fingerprint"),
        )
        dut = entry.get("dut") or {}
        flash_base = dut.get("flash_base")
        flash_size = dut.get("flash_size")
        if flash_base is not None and flash_size is not None:
            # Accept int or hex/dec string (mirrors cli.py's int(addr, 0)).
            fb = int(flash_base, 0) if isinstance(flash_base, str) else int(flash_base)
            fs = int(flash_size, 0) if isinstance(flash_size, str) else int(flash_size)
            pod._elf_flash_ranges = [(fb, fb + fs)]
        else:
            pod._elf_flash_ranges = None
        pod._cmsis_device = dut.get("target_family")
        pod._flash_algorithm = dut.get("flash_algorithm")
        # The registry keeps whatever mDNS advertised. control_port is absent on
        # a pod whose firmware predates the holder listener, and that absence is
        # what tells the gate it has no record to consult.
        pod._entry = entry
        return pod

    @classmethod
    def detached(cls) -> "Pod":
        """A Pod with no pod behind it, for operations on a host serial device."""
        return cls(address=None)

    def direct_exec(self, tty: str, code: str) -> dict:
        """Run MicroPython on a DUT whose serial device is on this host.

        Same result shape as dut_exec. No link is built, so there is nothing to
        reattach and no settle delay.
        """
        from pod import locks
        with locks.hold("tty-" + tty, self.caller):
            res = self._dut_exec_on(tty, code, settle=False)
        res.pop("transport_error", None)
        return dict(res, tty=tty, reattached=False)

    @property
    def resolver(self) -> TargetResolver:
        return self._resolver

    @property
    def address(self):
        """The resolved connect host if known, else a best-effort handle (no walk)."""
        cached = self._resolver.cached
        if cached is not None:
            return cached
        return (self._seed_address or self._resolver.addr4
                or (self._resolver.addr6[0] if self._resolver.addr6 else None)
                or self._resolver.hostname)

    # ── argv construction (pure, testable) ───────────────────────────────

    def repl_holder(self, timeout: float = 3.0) -> Optional[str]:
        """The pod's own account of who holds its REPL, or None.

        The pod refuses a second REPL client with a one-line BUSY notice naming
        the holder, but the transport reports only the closed socket, so that
        line never reaches the caller. This opens a bare connection to read it.

        Only call this once a failure has already been classified as contention.
        If the slot happens to be free the pod will attach this connection
        instead of refusing it, and although it is closed immediately, that is a
        moment of holding a slot that belongs to someone else.
        """
        import socket as _socket
        host, _port = self._resolver.endpoint(self.repl_port)
        try:
            infos = _socket.getaddrinfo(host, self.repl_port, 0,
                                        _socket.SOCK_STREAM)
        except Exception:  # noqa: BLE001 - unresolvable is simply "unknown"
            return None
        for family, socktype, proto, _c, sockaddr in infos:
            sock = None
            try:
                sock = _socket.socket(family, socktype, proto)
                sock.settimeout(timeout)
                sock.connect(sockaddr)
                data = sock.recv(400).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 - try the next address
                continue
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
            line = (data or "").strip().splitlines()
            if line and "BUSY" in line[0]:
                return line[0]
        return None

    # ── who holds what (the pod's control listener, not its REPL) ─────────

    def who(self, resource=None, timeout: float = 3.0) -> dict:
        """The pod's holder record, or {} when it cannot be reached.

        Asks the control listener, NOT the REPL: the REPL is the contended thing,
        so a caller that cannot get in is exactly the one that needs the answer.
        Returns None when the answer could not be obtained, and {} only when
        the pod genuinely reports nobody holding anything. A gate deciding
        whether to displace someone must not read "I could not find out" as
        "the bench is free", so the two are different values rather than
        different shades of empty.
        """
        import json as _json
        import socket as _socket
        port = self._control_port()
        if port is None:
            return None
        host, _p = self._resolver.endpoint(port)
        req = ("who %s" % resource if resource else "who") + "\n"
        try:
            infos = _socket.getaddrinfo(host, port, 0, _socket.SOCK_STREAM)
        except Exception:  # noqa: BLE001
            return None
        for family, socktype, proto, _c, sockaddr in infos:
            sock = None
            try:
                sock = _socket.socket(family, socktype, proto)
                sock.settimeout(timeout)
                sock.connect(sockaddr)
                sock.send(req.encode())
                data = b""
                while b"\n" not in data:
                    chunk = sock.recv(1024)
                    if not chunk:
                        break
                    data += chunk
                body = _json.loads(data.decode().strip())
            except Exception:  # noqa: BLE001 - try the next address
                continue
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
            if body.get("ok"):
                return body.get("holders") or {}
        return None

    def who_available(self) -> bool:
        """Whether this pod advertises a control listener at all.

        False means the pod's firmware predates it, so the gate has no holder
        record to consult and says so instead of assuming the bench is free.
        """
        return self._control_port() is not None

    def _control_port(self):
        entry = getattr(self, "_entry", None) or {}
        return entry.get("control_port")

    # ── the pod's debug log (its own listener, not the REPL) ──────────────

    # Set by callers that know the registry label, so capture files are named
    # after it; otherwise the pod's hostname or address is used.
    log_label: Optional[str] = None

    # Lines of the pod's log attached to a failed flash/erase result.
    _LOG_TAIL_ON_FAILURE = 40

    def _log_port(self) -> int:
        entry = getattr(self, "_entry", None) or {}
        return entry.get("log_port") or _podlog.DEFAULT_LOG_PORT

    def log_capture(self, label: Optional[str] = None, **kwargs):
        """A PodLogCapture on this pod's log listener (not started).

        The pod is resolved on the capture's reader thread, so a pod without a
        listener, or unreachable, shows up as capture.error rather than as a
        delay or an exception here.
        """
        port = self._log_port()
        name = (label or self.log_label or self._resolver.hostname
                or self._seed_address or "pod")
        return _podlog.PodLogCapture(
            lambda: self._resolver.endpoint(port), label=name, **kwargs)

    def _with_log(self, capture_log: bool, op: Callable[[], dict]) -> dict:
        """Run op() while capturing the pod's debug log to a file.

        The result gains `log_file`; a failed result (ok false) also gains
        `log_tail`, the last lines the pod logged, and `log_error` when the
        capture itself could not reach the log listener. The capture never
        affects op: it tolerates every connect failure.
        """
        if not capture_log:
            return op()
        with self.log_capture() as cap:
            result = op()
        extra = {}
        if cap.path is not None:
            extra["log_file"] = str(cap.path)
        if not result.get("ok"):
            extra["log_tail"] = cap.tail(self._LOG_TAIL_ON_FAILURE)
            if cap.error:
                extra["log_error"] = cap.error
        return dict(result, **extra)

    def usbip_held_by_other(self):
        """Whether the pod's DUT export is imported by someone that is not us.

        The pod's usbip server knows a busid is imported but not which host did
        it, so this pairs that with our own vhci table: imported, and no port of
        ours attached to this pod, means another host holds it. Returns None when
        the pod cannot say, which is not the same as False.
        """
        holders = self.who()
        if holders is None:
            return None                      # could not find out
        if "usbip" not in holders:
            return False                     # the pod says nobody imported it
        return not self.attached_ports()

    def _argv(self, verb: str, *args: str) -> List[str]:
        """Build the ampremote argv list for a given verb and arguments.

        Returns a list starting with [<ampremote>, 'connect',
        'socket://HOST:PORT', verb, *args] where HOST is the resolved connect
        target (IPv6 literals bracketed). No subprocess is invoked.
        """
        connect_target = self._resolver.ampremote_target(self.repl_port)
        return [_ampremote_exe(), "connect", connect_target, verb] + list(args)

    # ── live commands ────────────────────────────────────────────────────

    def exec(self, code: str, *, retry_sticky: bool = False) -> str:
        """Execute a MicroPython code string on the pod and return stdout.

        Runs the ampremote exec verb. Raises PodExecError (classified reason +
        ampremote stderr) on non-zero exit, instead of a bare CalledProcessError,
        so the failure mode is legible.

        retry_sticky waits out the pod's sticky SWD window: the pod refuses a
        guarded op for a few seconds after another caller used the session, and
        the refusal says its lease is already released. The whole code string is
        re-run on each retry, so only a command that is refused before it does
        anything (see _exec_guarded) may set it.
        """
        argv = self._argv("exec", code)
        deadline = self._now() + SWD_STICKY_RETRY_S
        while True:
            result = self._runner(argv, capture_output=True, text=True)
            if not getattr(result, "returncode", 0):
                return result.stdout
            blob = ((result.stdout or "") + (getattr(result, "stderr", "") or "")).lower()
            # Only the sticky window (lease already released) is waited out;
            # a lease still held by another caller is reported at once.
            if (not retry_sticky
                    or not any(s in blob for s in SWD_BUSY_MARKERS)
                    or "lease released" not in blob
                    or self._now() >= deadline):
                raise PodExecError("exec", result.returncode, result.stdout,
                                   getattr(result, "stderr", ""),
                                   caller=self.caller)
            self._pause(1.0)

    def _exec_guarded(self, code: str) -> str:
        """exec() for a command built by one of the guarded-op builders.

        Those commands carry caller=, so the pod's SWD guard decides on them
        before any side effect, and a sticky-window refusal is safe to retry.
        """
        return self.exec(code, retry_sticky=True)

    def eval(self, expr: str) -> str:
        """Evaluate a MicroPython expression on the pod and return the result string."""
        argv = self._argv("eval", expr)
        result = self._runner(argv, capture_output=True, text=True, check=True)
        return result.stdout

    def cp(self, src: str, dst: str) -> None:
        """Copy a file to or from the pod.

        Use ':path' prefix for pod-side paths, per ampremote convention.
        """
        argv = self._argv("fs", "cp", src, dst)
        self._runner(argv, check=True)

    def mount(self, directory: str) -> None:
        """Mount a local host directory on the pod over ampremote.

        Runs ampremote in the foreground; blocks until the user disconnects.
        """
        argv = self._argv("mount", directory)
        self._runner(argv)

    def repl(self) -> None:
        """Attach an interactive REPL to the pod. Blocks until disconnected."""
        argv = self._argv("repl")
        self._runner(argv)

    # ── DUT flash / reset / read (on-pod debug stack, workstream D) ───────

    @staticmethod
    def _write_mem_stream_cmd(addr: int, total: int, port: int,
                              protect, caller=None) -> str:
        """Build the on-pod write_mem_stream invocation (pure, for testability)."""
        prot_arg = ("None" if not protect
                    else repr([[int(lo), int(hi)] for lo, hi in protect]))
        return (
            "import annealage_pod.debug.ops as o;"
            "print(o.write_mem_stream(%d, %d, port=%d, protect=%s, caller=%r))"
            % (addr, total, port, prot_arg, caller)
        )

    @staticmethod
    def _erase_all_cmd(clkdiv: int = DEFAULT_SWD_CLKDIV, caller=None) -> str:
        """Build the on-pod erase_all invocation (pure, for testability)."""
        return (
            "import annealage_pod.debug.ops as o;"
            "print(o.erase_all(clkdiv=%d, caller=%r))"
            % (clkdiv, caller)
        )

    def _connect_worker_stream(self, port: int, worker, result: dict,
                               what: str, join_on_failure: bool = True):
        """Connect to the data socket that `worker` (a thread running a
        guarded pod command) is bringing up on `port`.

        The command can sit out the pod's sticky SWD window before its
        listener exists, so polling runs while the worker is alive, for up to
        the sticky window plus the usual connect budget. Raises RuntimeError,
        carrying the worker's own failure when it has one, if no connection
        was made. Transaction callers may defer the join for bounded cleanup.
        """
        sock = connect_stream(
            lambda: self._resolver.endpoint(port), alive=worker.is_alive,
            budget=_GUARDED_CONNECT_S, clock=self._now, sleep=self._pause)
        if sock is None:
            if join_on_failure:
                worker.join()
            exc = result.get("exc")
            detail = getattr(exc, "stderr", "") or ""
            raise RuntimeError(
                "could not connect to pod %s port %d: %r\n%s"
                % (what, port, exc, detail))
        return sock

    def _stream_region(self, cmd: str, payload, size: int, port: int) -> dict:
        """Start the on-pod streaming receiver, then stream payload over TCP.

        cmd is executed on the pod (starts a TCP listener on port). payload is
        either an open binary file object or a bytes-like object. size is the
        total byte count the pod expects. Returns the on-pod result dict.

        The pod closes the socket when the flash fails part way, and its exec
        result holds the reason. A connection error on send therefore stops the
        send and, when the pod reported a failure (an explicit ok: False), that
        result is returned with the send error added as send_error. Any other
        pod output cannot explain the reset, so the send error is raised.
        """
        result: dict = {}

        def _run():
            try:
                result["out"] = self._exec_guarded(cmd)
            except Exception as exc:  # noqa: BLE001 - surfaced to caller
                result["exc"] = exc

        worker = threading.Thread(target=_run)
        worker.start()
        sock = self._connect_worker_stream(port, worker, result, "stream")
        # Connect used a short timeout; the transfer itself is paced by the pod
        # (it erases the whole region before reading the socket, ~85 ms/page, so
        # the initial quiet can be tens of seconds for a large image). Block for
        # the data phase rather than timing out mid-erase.
        sock.settimeout(None)
        send_err = None
        try:
            if hasattr(payload, "read"):
                # file-like object
                while True:
                    block = payload.read(65536)
                    if not block:
                        break
                    sock.sendall(block)
            else:
                # bytes / bytearray
                mv = memoryview(payload)
                offset = 0
                while offset < len(mv):
                    sock.sendall(mv[offset:offset + 65536])
                    offset += 65536
            try:
                sock.recv(1)   # status byte from the pod
            except OSError:
                pass
        except ConnectionError as exc:
            send_err = exc
        finally:
            sock.close()
            # The worker holds the pod's single REPL slot until its command
            # ends, so no exit path may leave it running.
            worker.join()
        if "exc" in result:
            raise result["exc"]
        pod_result = _last_dict(result.get("out", ""))
        if send_err is None:
            return pod_result
        if pod_result.get("ok") is False:
            return dict(pod_result, send_error=repr(send_err))
        raise send_err

    # ── CMSIS flash algorithm ─────────────────────────────────────────────
    # The pod carries no flash algorithms. One is extracted here from the
    # target's CMSIS Device Family Pack and installed over the REPL, in base64
    # chunks so a large vendor algorithm is never one huge source literal on
    # the pod. It stays installed for the pod's VM lifetime.

    _FLM_B64_CHUNK = 6144

    @staticmethod
    def _stage_flm_cmd(b64: Optional[str] = None) -> str:
        """Build the on-pod stage_flm_blob invocation (pure, for testability)."""
        return (
            "import annealage_pod.debug.ops as o;"
            "print(o.stage_flm_blob(%s))" % ("" if b64 is None else repr(b64))
        )

    @staticmethod
    def _set_flm_algo_cmd(meta: dict) -> str:
        """Build the on-pod set_flm_algo invocation from metadata (no image).

        The image is not in meta: it was staged in chunks beforehand, and
        set_flm_algo takes the staged bytes when "instructions" is absent.
        """
        return (
            "import annealage_pod.debug.ops as o;"
            "print(o.set_flm_algo(%r))" % (meta,)
        )

    def install_flm_algo(self, algo: dict) -> dict:
        """Install a CMSIS flash algorithm on the pod.

        Stages the algorithm image in base64 chunks, checks the pod received
        every byte, then installs it with the rest of the algo dict. Returns
        the pod's summary {installed, name, blob_bytes, ...}.

        Raises:
            RuntimeError: if the staged byte count does not match what was sent.
        """
        image = algo["instructions"]
        b64 = _b64.b64encode(image).decode("ascii")

        self.exec(self._stage_flm_cmd())          # start a fresh image
        staged = 0
        for i in range(0, len(b64), self._FLM_B64_CHUNK):
            out = self.exec(self._stage_flm_cmd(b64[i:i + self._FLM_B64_CHUNK]))
            staged = _last_int(out, staged)
        if staged != len(image):
            raise RuntimeError(
                "pod staged %d of %d algorithm bytes; transfer incomplete"
                % (staged, len(image)))

        meta = {k: v for k, v in algo.items() if k != "instructions"}
        info = _last_dict(self.exec(self._set_flm_algo_cmd(meta)))
        self._flm_installed = info if info.get("installed") else None
        return info

    def flm_algo_info(self) -> dict:
        """What algorithm the pod currently has installed, if any."""
        return _last_dict(self.exec(
            "import annealage_pod.debug.ops as o;print(o.flm_algo_info())"))

    def resolve_flm_algo(self, device: Optional[str] = None, addr=None,
                         pack=None, allow_download: bool = False,
                         algorithm: Optional[str] = None, **kwargs) -> dict:
        """Build the algo dict for this DUT from its CMSIS pack.

        device defaults to the registry dut block's declared target_family,
        which is the CMSIS device name (e.g. "nRF52840_xxAA"). algorithm names
        one of the device's algorithms (its .FLM stem) and defaults to the dut
        block's declared flash_algorithm, which only applies while resolving
        the declared device; otherwise addr picks the algorithm covering that
        flash address when a device has several. Downloading a pack is opt-in;
        see pod.cmsis_pack.

        The registry's declared flash geometry (dut.flash_base/flash_size), when
        present, overrides the pack's declared *size* for the algorithm that
        covers that same base: it describes the actual part on the bench,
        while the pack's geometry only lays out the algorithm and supplies the
        sector map. This is what keeps erase_all's sector sweep (used when an
        algorithm has no EraseChip) from erasing past the end of real flash on
        a part whose pack over-declares its size. It never touches flash_base
        itself or the sector map: a sub-region algorithm at a different base
        (UICR, OTP, a second bank picked via addr=) describes memory the
        registry's single declared range has no opinion on, and rebasing it
        would index its own sector map against the wrong origin.
        """
        from pod import cmsis_pack

        if algorithm is None:
            algorithm = self._declared_algorithm(device, pack)
        device = device or getattr(self, "_cmsis_device", None)
        if not device:
            raise ValueError(
                "no CMSIS device name: declare the DUT's target_family in the "
                "registry (pod dut identify --dut-family <name>) or pass device=")
        algo = cmsis_pack.algo_for_device(
            device, addr=addr, pack=pack, allow_download=allow_download,
            algorithm=algorithm, **kwargs)
        flash_ranges = getattr(self, "_elf_flash_ranges", None)
        if flash_ranges:
            fb, fb_end = flash_ranges[0]
            if algo["flash_base"] == fb:
                algo["flash_size"] = fb_end - fb
        return algo

    def _declared_algorithm(self, device, pack):
        """The dut block's flash_algorithm, when resolving the declared device.

        A caller naming another device or an explicit pack is asking for
        something the declaration does not describe, so it does not apply.
        """
        if pack is not None:
            return None
        declared = getattr(self, "_cmsis_device", None)
        if device is not None and device != declared:
            return None
        return getattr(self, "_flash_algorithm", None)

    def ensure_flm_algo(self, addr=None, force: bool = False, **kwargs) -> dict:
        """Make sure the pod has a CMSIS flash algorithm installed.

        Free once this client has installed one, so a mass-erase followed by
        several flashes does not re-ship the image or even re-query the pod.
        With no device/pack named, falls back to asking the pod (a pod may
        already carry one from an earlier session) before resolving a pack.

        Naming a device or pack is a request for that one, not a hint the
        caller thinks force= might be needed: if it disagrees with what this
        client has cached, that is a cache miss, resolved and installed fresh
        without consulting the pod first (a real, hit-on-real-hardware
        footgun this closes: a caller naming a different device for a fresh
        flash_dut would otherwise get the previous device's algorithm run
        against the new target with no error). An explicit pack has no
        comparable field in the installed summary to check, so naming one
        always resolves fresh. A wanted algorithm (named, or the dut block's
        flash_algorithm) must match the installed one's name too, whether it
        is cached here or reported by the pod, so a pod holding the pack's
        default algorithm is not used for a board declared with another.
        force=True reinstalls unconditionally: use it to select a different
        flash region on the *same* device (e.g. a different addr), which a
        device-name comparison cannot detect.
        """
        device = kwargs.get("device")
        pack = kwargs.get("pack")
        algorithm = kwargs.get("algorithm") or \
            self._declared_algorithm(device, pack)
        named = device is not None or pack is not None

        def _matches(info):
            if pack is not None:
                return False
            if device is not None and info.get("name") != device:
                return False
            if algorithm is not None and \
                    (info.get("algorithm") or "").lower() != algorithm.lower():
                return False
            return True

        installed = getattr(self, "_flm_installed", None)
        if installed and not force and _matches(installed):
            return installed
        if not force and not named:
            info = self.flm_algo_info()
            if info.get("installed") and _matches(info):
                self._flm_installed = info
                return info
        info = self.install_flm_algo(self.resolve_flm_algo(addr=addr, **kwargs))
        self._flm_installed = info
        return info

    def _erase_all_on_pod(self, clkdiv: int = DEFAULT_SWD_CLKDIV) -> dict:
        """Run ops.erase_all() on the pod. No usbip guard - the caller's job,
        so an erase nested inside flash_dut's mass_erase does not re-gate and
        re-log an eviction that the enclosing call already settled."""
        self.ensure_flm_algo()
        out = self._exec_guarded(
            self._erase_all_cmd(clkdiv=clkdiv, caller=self.caller))
        return _last_dict(out)

    def erase_dut(self, clkdiv: int = DEFAULT_SWD_CLKDIV,
                  keep_attached: bool = False, force: bool = False,
                  capture_log: bool = True) -> dict:
        """Erase the entire DUT flash via the on-pod debug stack.

        Runs ops.erase_all() on the pod over the REPL, using the target's
        CMSIS-pack algorithm (resolved and installed first if the pod has
        none; see ensure_flm_algo). Returns the on-pod result dict
        {ok, ms, err[, stole_from]}.

        erase_all() halts the core to run, the same DUT-freeze reset and flash
        already guard against, so it goes through the same _guard_live_attach:
        detaches a live USB/IP session first (keep_attached=True overrides),
        and refuses when another host holds it unless force=True bumps it.

        While it runs the pod's debug log is captured to a file (capture_log,
        default on). The result carries log_file; a failed result also carries
        log_tail, the last lines the pod logged. capture_log=False skips this.
        """
        def run():
            stolen = self._guard_live_attach(keep_attached, force=force)
            result = self._erase_all_on_pod(clkdiv)
            if stolen:
                result["stole_from"] = stolen
            return result
        return self._with_log(capture_log, run)

    def flash_crc(self, addr: int, length: int, clkdiv: int = DEFAULT_SWD_CLKDIV) -> dict:
        """CRC32 of a DUT flash region, read back over SWD (the pod-side
        ops.flash_crc). Returns {ok, crc, addr, length, err}."""
        out = self._exec_guarded(
            "import annealage_pod.debug.ops as o; "
            "print(o.flash_crc(%d, %d, clkdiv=%d, caller=%r))"
            % (addr, length, clkdiv, self.caller)
        )
        return _last_dict(out)

    def flash_dut(self, image: str, target: Optional[str] = None,
                  addr: int = 0, verify: bool = True, port: int = 3333,
                  keep_attached: bool = False,
                  mass_erase: bool = False,
                  force: bool = False, capture_log: bool = True) -> dict:
        """Flash a firmware image to the DUT, streamed into pod RAM (no pod FS).

        Intel HEX, ELF and flat binary images are programmed in one guarded
        transaction using the installed algorithm's physical sector geometry.
        Untouched bytes in each affected sector are preserved unless mass_erase
        is explicitly requested. Verification covers each reconstructed sector.
        RAM segments are written after flash and the target resumes without
        resetting them. Returns source-byte counts and addressed segment results.
        Addressed images require declared DUT flash ranges; addr applies only
        to flat binaries.

        target names the CMSIS device to resolve the algorithm for (e.g.
        "nRF52840_xxAA"), overriding the registry's declared target_family for
        this flash; a device with several algorithms may need this to pick a
        different one than addr alone would. Naming a different device than
        whatever is cached/installed resolves and installs fresh
        (ensure_flm_algo treats the mismatch as a cache miss); naming the same
        one reuses the cache as usual.

        Detaches a live USB/IP session first (re-enumerating the DUT mid-forward
        wedges the pod); pass keep_attached=True to override. Refuses when
        another host holds that attachment, naming it, unless force=True bumps
        it; a forced bump adds stole_from to the result.

        While it runs the pod's debug log is captured to a file (capture_log,
        default on). The result carries log_file; a failed result also carries
        log_tail, the last lines the pod logged. capture_log=False skips this.
        """
        from pod.elf_loader import is_elf, parse_load_segments as parse_elf
        from pod.ihex_loader import is_hex, parse_load_segments as parse_hex

        elf = is_elf(image)
        hex_image = not elf and is_hex(image)
        addressed = elf or hex_image
        flash_ranges = getattr(self, "_elf_flash_ranges", None)
        if addressed:
            if flash_ranges is None:
                raise ValueError(
                    "DUT flash geometry (flash_base + flash_size) must be "
                    "declared in the registry dut block to flash an %s image"
                    % ("ELF" if elf else "Intel HEX"))
            segments = (parse_elf if elf else parse_hex)(image, flash_ranges)
            if not segments:
                raise ValueError("ELF has no PT_LOAD segments with data to program"
                                 if elf else
                                 "Intel HEX has no segments with data to program")
            algo_addr = flash_ranges[0][0]
        else:
            with open(image, "rb") as f:
                segments = [(addr, f.read(), "flash")]
            algo_addr = addr
        return self._with_log(capture_log, lambda: self._flash_dut_run(
            segments, flash_ranges, algo_addr, addressed, target, verify, port,
            keep_attached, mass_erase, force))

    def _flash_dut_run(self, segments, flash_ranges, algo_addr, addressed,
                       target, verify, port, keep_attached, mass_erase,
                       force) -> dict:
        stolen = self._guard_live_attach(keep_attached, force=force)
        geometry = self.ensure_flm_algo(addr=algo_addr, device=target)
        if (geometry.get("page_buffer") is None or
                "timeout_prog_ms" not in geometry or "timeout_erase_ms" not in geometry):
            geometry = self.ensure_flm_algo(addr=algo_addr, device=target,
                                            force=True)
        if (geometry.get("page_buffer") is None or
                geometry["page_buffer"] < geometry["page_size"]):
            raise ValueError(
                "installed flash algorithm page_buffer must be at least page_size")
        if "timeout_prog_ms" not in geometry or "timeout_erase_ms" not in geometry:
            raise ValueError("installed flash algorithm timeout metadata is missing")
        result = self._flash_image(segments, geometry, flash_ranges, port,
                                   verify, mass_erase, addressed)

        if stolen:
            result = dict(result, stole_from=stolen)
        return result

    def _flash_image(self, segments, geometry, flash_ranges, port, verify,
                     mass_erase, elf):
        """Run one sector-preserving image transaction, keeping the DUT halted."""
        import zlib
        from pod.flash_plan import plan_sectors

        sectors = plan_sectors(segments, geometry, flash_ranges)
        counts = [0] * len(segments)
        completed = [0] * len(segments)
        received = [0] * len(segments)
        attempted = []
        issued = []
        worker_result = {}
        process_lock = threading.Lock()
        process = [None]
        cancel = threading.Event()
        cleanup_error = None
        erase_s = (geometry.get("timeout_erase_ms") or 8000) / 1000
        program_s = max(geometry.get("timeout_prog_ms") or 8000, 1000) / 1000
        page_size = geometry["page_size"]
        runs = geometry.get("sectors") or [(0, page_size)]
        sector_count = sum(
            ((runs[i + 1][0] if i + 1 < len(runs) else geometry["flash_size"]) -
             start) // size for i, (start, size) in enumerate(runs))
        cmd = ("import annealage_pod.debug.ops as o;"
               "print(o.flash_image_stream(port=%d, verify=%s, flash_ranges=%r, caller=%r))"
               % (port, bool(verify), flash_ranges, self.caller))

        def run():
            try:
                if self._runner is not _subprocess.run or "_exec_guarded" in self.__dict__:
                    worker_result["out"] = self._exec_guarded(cmd)
                    return
                argv = self._argv("exec", cmd)
                deadline = time.monotonic() + SWD_STICKY_RETRY_S
                while True:
                    with process_lock:
                        if cancel.is_set():
                            return
                        proc = _subprocess.Popen(argv, stdout=_subprocess.PIPE,
                                                 stderr=_subprocess.PIPE, text=True)
                        process[0] = proc
                    stdout, stderr = proc.communicate()
                    with process_lock:
                        process[0] = None
                    if not proc.returncode:
                        worker_result["out"] = stdout
                        return
                    blob = ((stdout or "") + (stderr or "")).lower()
                    if (cancel.is_set() or
                            not any(s in blob for s in SWD_BUSY_MARKERS) or
                            "lease released" not in blob or time.monotonic() >= deadline):
                        raise PodExecError("exec", proc.returncode, stdout,
                                           stderr, caller=self.caller)
                    if cancel.wait(1.0):
                        return
            except Exception as exc:
                worker_result["exc"] = exc

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        sock = None
        error = None
        mass_attempted = False
        in_flight = None
        try:
            sock = self._connect_worker_stream(port, worker, worker_result,
                                               "flash image", False)
            deadline = None

            def phase(seconds):
                nonlocal deadline
                deadline = time.monotonic() + seconds

            def set_remaining():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("flash transaction phase timed out")
                sock.settimeout(remaining)

            def header(op, addr=0, length=0, argument=0):
                set_remaining()
                sock.sendall(struct.pack("<BIII", op, addr, length, argument))

            def ack(phase_name):
                set_remaining()
                status = sock.recv(1)
                if not status:
                    raise EOFError("missing %s status" % phase_name)
                if status != b"\x00":
                    raise RuntimeError("%s failed (status %s)" %
                                       (phase_name, status.hex()))

            if mass_erase:
                mass_attempted = True
                attempted.append([geometry["flash_base"],
                                  geometry["flash_base"] + geometry["flash_size"]])
                in_flight = {"operation": "mass_erase", "state": "unknown"}
                phase(40 + sector_count * erase_s)
                header(3)
                ack("mass erase")
                in_flight = None
            for sector in sectors:
                start, size = sector["addr"], sector["size"]
                if sector["complete"]:
                    data = bytearray(size)
                else:
                    in_flight = {"operation": "read", "addr": start,
                                 "length": size, "state": "unknown"}
                    phase(40 + 2 * ((size + 1023) // 1024))
                    header(1, start, size)
                    ack("sector read")
                    data = bytearray(size)
                    view = memoryview(data)
                    offset = 0
                    while offset < size:
                        set_remaining()
                        n = sock.recv_into(view[offset:offset + min(4096, size - offset)])
                        if not n:
                            raise EOFError("short sector read (%d/%d bytes)" % (offset, size))
                        offset += n
                    ack("sector read completion")
                    in_flight = None
                for offset, index, source_offset, length in sector["pieces"]:
                    data[offset:offset + length] = memoryview(segments[index][1])[
                        source_offset:source_offset + length]
                attempted.append([start, start + size])
                issued.append(("flash", sector))
                in_flight = {"operation": "write", "addr": start,
                             "length": size, "state": "unknown"}
                phase(40 + erase_s)
                header(2, start, size, zlib.crc32(data) & 0xffffffff)
                ack("sector erase")
                view = memoryview(data)
                for offset in range(0, size, 4096):
                    phase(40 + ((4096 + page_size - 2) // page_size + 1) * program_s)
                    set_remaining()
                    sock.sendall(view[offset:offset + 4096])
                    ack("sector program")
                    end = min(offset + 4096, size)
                    for piece_offset, index, _, length in sector["pieces"]:
                        received[index] += max(
                            0, min(end, piece_offset + length) -
                            max(offset, piece_offset))
                phase(40 + 2 * ((size + 1023) // 1024))
                ack("sector verification" if verify else "sector completion")
                for _, index, _, length in sector["pieces"]:
                    counts[index] += length
                    completed[index] += length
                in_flight = None
            for index, (addr, data, region) in enumerate(segments):
                if region != "ram":
                    continue
                issued.append(("ram", index))
                in_flight = {"operation": "ram", "addr": addr,
                             "length": len(data), "state": "unknown"}
                phase(40)
                header(4, addr, len(data))
                ack("RAM setup")
                view = memoryview(data)
                for offset in range(0, len(data), 4096):
                    phase(40)
                    set_remaining()
                    sock.sendall(view[offset:offset + 4096])
                    ack("RAM write")
                    counts[index] += min(4096, len(data) - offset)
                    received[index] += min(4096, len(data) - offset)
                    completed[index] += min(4096, len(data) - offset)
                in_flight = None
            in_flight = {"operation": "finish", "state": "unknown"}
            phase(40)
            header(5)
            ack("transaction finish")
            in_flight = None
        except (OSError, EOFError, RuntimeError) as exc:
            error = str(exc)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError as exc:
                    cleanup_error = "closing flash socket: %s" % exc
            worker.join(_FLASH_WORKER_GRACE_S)
            if worker.is_alive():
                cancel.set()
                with process_lock:
                    proc = process[0]
                    try:
                        if proc is not None and proc.poll() is None:
                            proc.terminate()
                    except OSError as exc:
                        cleanup_error = ((cleanup_error + "; ") if cleanup_error else "") + \
                            "terminating flash worker: %s" % exc
                worker.join(_FLASH_WORKER_STOP_S)
                if worker.is_alive() and proc is not None:
                    try:
                        with process_lock:
                            if proc.poll() is None:
                                proc.kill()
                    except OSError as exc:
                        cleanup_error = ((cleanup_error + "; ") if cleanup_error else "") + \
                            "killing flash worker: %s" % exc
                    worker.join(_FLASH_WORKER_STOP_S)
                if worker.is_alive():
                    cleanup_error = ((cleanup_error + "; ") if cleanup_error else "") + \
                        "flash worker did not stop after cancellation"

        pod_result = _last_dict(worker_result.get("out", ""))
        if worker_result.get("exc") is not None:
            error = error or str(worker_result["exc"])
        worker_error = worker_result.get("exc")
        if not pod_result.get("ok"):
            error = error or pod_result.get("err") or "missing pod transaction result"
        if "programmed" in pod_result:
            # The pod counter covers physical prefixes, including preserved
            # bytes and RAM. Map those prefixes back to source fragments.
            remaining = pod_result["programmed"]
            mapped = [0] * len(segments)
            for region, item in issued:
                if region == "flash":
                    length = min(remaining, item["size"])
                    for offset, index, _, piece_length in item["pieces"]:
                        mapped[index] += max(0, min(length - offset, piece_length))
                else:
                    length = min(remaining, len(segments[item][1]))
                    mapped[item] += length
                remaining -= length
            counts = [max(known, reported) for known, reported in zip(counts, mapped)]
        ok = error is None
        result = {"ok": ok, "bytes": sum(counts), "err": error}
        result["received"] = sum(received)
        if cleanup_error:
            result["worker_cleanup_error"] = cleanup_error
        if elf:
            result["segments"] = [
                {"lma": lma, "region": region, "addr": lma,
                 "bytes": counts[index], "received": received[index],
                 "ok": completed[index] == len(data)}
                for index, (lma, data, region) in enumerate(segments)]
        else:
            result["addr"] = segments[0][0]
            if ok and verify:
                result["verify"] = {"ok": True,
                                    "crc": zlib.crc32(segments[0][1]) & 0xffffffff}
        for lo, hi in pod_result.get("erased", []):
            if not any(start <= lo and hi <= end for start, end in attempted):
                attempted.append([lo, hi])
        if attempted:
            # Includes the in-flight command even if its header was lost.
            result["erased"] = attempted
        if "erased" in pod_result:
            result["confirmed_erased"] = pod_result["erased"]
        if "programmed" in pod_result:
            result["programmed"] = pod_result["programmed"]
        if "received" in pod_result:
            result["pod_received"] = pod_result["received"]
        if mass_attempted:
            result["mass_erase_attempted"] = True
        for field in ("cleanup_error", "cleanup_errors", "ram_halt", "state"):
            if field in pod_result:
                result[field] = pod_result[field]
        if not ok:
            if in_flight is not None and "programmed" not in pod_result:
                result["in_flight"] = in_flight
            result["state"] = pod_result.get("state") or {
                "halted": None, "swd": "unknown"}
            if worker_error is not None:
                result["worker_err"] = str(worker_error)
            if pod_result.get("err") and pod_result["err"] != error:
                result["pod_err"] = pod_result["err"]
        return result

    def _gate_usbip(self, force: bool) -> Optional[dict]:
        """Refuse a displacing SWD op when another host holds the USB/IP import.

        Raises PodConflictError naming the holder unless force=True. A pod that
        cannot say who holds it (predates the control port, or is otherwise
        unreachable) fails open, matching behaviour from before this gate
        existed - the gate adds a precaution on top of the pre-existing detach,
        not a new requirement for using the pod.

        force does not add a pod-side eviction capability: the pod's usbip
        server already enforces single-import on its own (see
        conflict-legibility.md "Current state, verified"), so a genuinely live
        cross-host import that this host cannot reach still refuses there
        regardless of this check. force's effect is local: it skips this
        host's own pre-emptive refusal and logs the bump on the pod for
        whoever is watching its console, so operators who know better are not
        blocked by a check that is advisory rather than authoritative.

        Returns the pod's holder record for "usbip" when force actually
        bypassed a real conflict, so the caller can report stole_from; None
        when nobody else holds it, or the pod could not say.
        """
        if not self.usbip_held_by_other():
            return None
        info = (self.who() or {}).get("usbip") or {}
        if not force:
            raise PodConflictError("usbip", info, caller=self.caller)
        victim = info.get("caller") or "unknown"
        try:
            self.exec("import annealage_pod.holders as h; "
                      "h.evict(%r, %r, %r)" % ("usbip", self.caller, victim))
        except Exception:  # noqa: BLE001 - best-effort audit log, never fatal
            pass
        return info

    def _guard_live_attach(self, keep_attached: bool, force: bool = False):
        """Before an SWD op, refuse or detach a live usbip session to this pod.

        Resetting/reflashing/erasing the DUT while it is attached over USB/IP
        wedges the forwarder (it submits to the vanished endpoint and starves
        Wi-Fi), so by default detach first; keep_attached=True overrides (you
        accept the risk on your own attachment). First checks whether another
        host holds it (see _gate_usbip) and refuses naming them rather than
        silently tearing their session down; force=True bumps it. Returns the
        pod's holder record if a forced bump displaced someone, else None.
        """
        stolen = self._gate_usbip(force)
        ports = self.attached_ports()
        if ports and not keep_attached:
            print("pod: detaching live USB/IP attach (ports %s) before the SWD "
                  "op - a DUT reset/flash while attached can wedge the "
                  "forwarder. Pass keep_attached=True to override."
                  % ports, file=sys.stderr)
            self.usbip_detach()
        return stolen

    def reset_dut(self, mode: str = "sysreset", keep_attached: bool = False,
                  force: bool = False, hold_ms: int | None = None) -> dict:
        """Reset the DUT: 'sysreset'/'halt' over the on-pod debug probe, or
        'nrst' over the dedicated reset wire.

        mode: 'sysreset' (reset and run) or 'halt' (reset and halt), both over
        SWD; or 'nrst' to pulse the dedicated DUT reset wire
        (pod GP13, see hardware-setup.md section 5g). A 'halt' result carries
        "halt", how the core stopped: "vector" (at the first instruction),
        "nrst_race" (caught just after an nRST reset) or "in_place" (the part
        ignored the reset catch, so the core is halted wherever it had got to
        and is not at the start of the boot). 'nrst' needs that one wire
        but no carrier hardware, and is the path of last resort because it does
        not need a working SWD session. Its result carries "level", the reset
        line after release: 0 means the line did not come back up, so the DUT
        has no reset pull-up or is holding its own reset, and "pins", the input
        level (0/1) of the nRST, SWDIO and SWCLK pins after the pulse. hold_ms
        sets how long nRST is held low (default 50); it applies to 'nrst' only
        and must be an integer 1..MAX_HOLD_MS, else ValueError. Power-cycle
        reset ('power') does need carrier hardware and is not available here.

        Detaches a live USB/IP session first (resetting the DUT mid-forward
        wedges the pod); pass keep_attached=True to override. Refuses when
        another host holds that attachment, naming it, unless force=True bumps
        it; a forced bump adds stole_from to the result.
        """
        hold_ms = check_hold_ms(mode, hold_ms)
        stolen = self._guard_live_attach(keep_attached, force=force)
        args = "%r, caller=%r" % (mode, self.caller)
        if hold_ms is not None:
            args += ", hold_ms=%d" % hold_ms
        out = self._exec_guarded(
            "import annealage_pod.debug.ops as o; print(o.reset(%s))" % args)
        result = _last_dict(out)
        if stolen:
            result["stole_from"] = stolen
        return result

    def recover_dut_repl(self, device: str, *, settle: float = 0.4,
                         read_wait: float = 0.6) -> dict:
        """Un-stick a forwarded MicroPython DUT REPL over its CDC tty.

        Build-agnostic (drives the tty; no SWD, no symbols, no firmware
        assumptions): sends Ctrl-C to break any running program, then Ctrl-B to
        leave a stuck raw REPL for the friendly one - a failed mpremote raw-entry
        (its "raw REPL" banner gets gated when DTR is low) can latch the DUT in
        raw mode, where CR-terminated lines never execute and nothing echoes, so
        it looks dead. Then it nudges a fresh prompt and reports whether the
        friendly '>>>' came back. Holding the tty open keeps DTR asserted so the
        recovery output is not itself gated.

        device: the DUT CDC tty from dut_link(action="up") (e.g. '/dev/ttyACM0').
        Returns {ok, device, recovered, prompt_seen, was_raw, output}; on a busy
        or absent tty returns {ok: False, err}. If it does not recover, escalate:
        reset_dut (SWD reset -> fresh FRIENDLY REPL), then a power-cycle for a
        truly wedged DUT.
        """
        from pod import locks
        with locks.hold("tty-" + device, self.caller):
            return self._recover_dut_repl_on(device, settle=settle, read_wait=read_wait)

    def _recover_dut_repl_on(self, device, *, settle, read_wait):
        from pod import session as _session
        try:
            sess = _session.ReplSession(
                device, reconnect=False, read_timeout=0.2).open()
        except Exception as exc:  # noqa: BLE001 - busy / absent tty
            return {"ok": False, "device": device,
                    "err": "could not open DUT tty %s: %r" % (device, exc)}
        try:
            cursor = sess.tell()
            sess.interrupt()                    # Ctrl-C: break a running program
            time.sleep(settle)
            # Probe before the Ctrl-B: a CR draws '>>>' from the friendly REPL,
            # while a raw REPL neither echoes nor executes CR-terminated lines.
            # The probe is what tells the two apart, because Ctrl-B answers with
            # the friendly banner either way and so cannot discriminate.
            probe_cursor = sess.tell()
            sess.send(b"\r", newline=False)
            time.sleep(read_wait)
            probe = sess.read_since(probe_cursor).get("text", "")
            probe_silent = ">>>" not in probe
            sess.send(b"\x02", newline=False)    # Ctrl-B: raw REPL -> friendly
            time.sleep(settle)
            sess.send(b"\r", newline=False)      # nudge a fresh prompt
            time.sleep(read_wait)
            text = sess.read_since(cursor).get("text", "")
        finally:
            sess.close()
        prompt = ">>>" in text
        # Two independent signs of raw mode: the DUT printed the raw-REPL banner
        # (direct evidence), or the probe drew nothing and the Ctrl-B then
        # produced a prompt (the transition observed). Requiring the transition
        # alone would misreport a DUT that answers neither as latched when it is
        # simply unresponsive, which sends the caller down the wrong branch of
        # the troubleshooting tree.
        was_raw = "raw REPL" in text or (probe_silent and prompt)
        return {"ok": True, "device": device, "recovered": prompt,
                "prompt_seen": prompt, "was_raw": was_raw,
                "output": text}

    def _rebuild_dut_link(self) -> Optional[str]:
        """Tear the host attachment down and build a fresh one; return its tty.

        Ensures the pod USB host + usbip server if the pod exports nothing, then
        detaches and re-attaches so the tty is known to be live. The re-attach is
        host-side only (no physical re-enumeration), so it does not trip the
        forwarder wedge. This is also the recovery for a stale export: the DUT
        re-enumerated while the vhci port stayed attached, leaving a device node
        that no longer answers.
        """
        from pod import usbip as _u
        try:
            exported = _u.list_remote(self._usbip_host())
        except Exception:  # noqa: BLE001 - server not up yet
            exported = []
        if not exported:
            _u.ensure_server(self)
        self.usbip_detach()                       # clear any stale attachment
        # The pod's usbip server is single-import; give it a moment to release
        # the prior attachment (on TCP teardown) before the new OP_IMPORT, else
        # it answers "Request Failed".
        time.sleep(1.5)
        return self.usbip_attach(ensure=False).get("tty")

    # Stderr signatures that mean mpremote could not TALK to the device, as
    # opposed to the device running the code and raising. Only the former says
    # the tty is stale and worth rebuilding the link for.
    _TRANSPORT_ERRORS = ("could not enter raw repl", "failed to access",
                         "no such file or directory", "could not open port",
                         "device reports readiness", "permission denied")

    @classmethod
    def _is_transport_error(cls, stderr: str) -> bool:
        """True when stderr says the link failed rather than the DUT's code did.

        A DUT-side exception comes back as a traceback, which is a successful
        conversation with a working device, so it must never be mistaken for a
        dead tty: acting on that would re-run the caller's code.
        """
        low = (stderr or "").lower()
        if "traceback" in low:
            return False
        return any(sig in low for sig in cls._TRANSPORT_ERRORS)

    def _dut_exec_on(self, tty: str, code: str, settle: bool) -> dict:
        """Run `code` over mpremote on `tty`.

        Returns {returncode, stdout, stderr, transport_error}, the last saying
        whether the failure was in reaching the device rather than in the code.

        settle=True waits before the first attempt, which a freshly-enumerated CDC
        tty needs before it answers the raw-REPL handshake; a tty already up does
        not. Either way the transient "could not enter raw repl" that occurs when
        mpremote races the cdc_acm bind is retried.
        """
        last = None
        for attempt in range(3):
            if settle or attempt:
                time.sleep(1.0)
            try:
                out = self._runner(
                    ["mpremote", "connect", tty, "resume", "exec", code],
                    capture_output=True, text=True, timeout=20)
            except _subprocess.TimeoutExpired:
                last = {"returncode": 1, "stdout": "",
                        "stderr": "mpremote timed out talking to %s" % tty,
                        "transport_error": True}
                continue
            rc = getattr(out, "returncode", 0)
            stderr = getattr(out, "stderr", "") or ""
            last = {"returncode": rc, "stdout": getattr(out, "stdout", ""),
                    "stderr": stderr,
                    "transport_error": rc != 0 and self._is_transport_error(stderr)}
            # Retry only the raw-REPL race; anything else is the device's answer.
            if rc == 0 or "raw repl" not in stderr.lower():
                return last
        return last

    def dut_tty(self, ensure: bool = True) -> str:
        """The DUT's CDC tty, bringing the USB/IP link up if it is not already.

        The single place that answers "where is the DUT", so the CLI and the MCP
        handler cannot drift into two behaviours or two error messages. Raises
        RuntimeError when the link comes up but no tty appears, which is a real
        state (the export exists, the CDC interface has not enumerated) and not
        something a caller can act on by retrying immediately.
        """
        tty = dut_direct_tty(getattr(self, "_entry", {}))
        if tty:
            return tty
        from pod import usbip as _u
        tty = _u.forwarded_tty(self.attached_ports())
        if tty:
            return tty
        dev = self.usbip_attach(ensure=ensure)
        tty = dev.get("tty")
        if not tty:
            raise RuntimeError(
                "the pod's DUT attached (busid %s) but no CDC tty appeared; "
                "check `usbip port` and dmesg, then pass the device explicitly"
                % dev.get("busid"))
        return tty

    def dut_exec(self, code: str) -> dict:
        """Run MicroPython on the DUT (turnkey) and return its stdout.

        Runs `mpremote connect <tty> resume exec <code>` on the DUT's own CDC
        REPL. Returns {tty, returncode, stdout, stderr, reattached}. Distinct
        from exec(), which runs on the POD.

        An attachment THIS pod already holds is used as-is, found by matching
        its vhci port against the pod's own; otherwise a fresh one is built,
        which is the only route that pays the settle delays and so the difference
        between a roughly one-second call and a ten-second one.

        A reused attachment that turns out not to answer is rebuilt once and
        retried, since a device node surviving a DUT re-enumeration is exactly
        the stale-export case rebuilding recovers. A DUT-side exception is not
        that: it is a working link running failing code, so it is returned as-is.
        """
        tty = dut_direct_tty(getattr(self, "_entry", {}))
        if tty:
            return self.direct_exec(tty, code)
        from pod import usbip as _u
        tty = _u.forwarded_tty(self.attached_ports())
        reused = tty is not None
        reattached = tty is None
        if tty is None:
            tty = self._rebuild_dut_link()
        if not tty:
            raise RuntimeError("DUT attached but no CDC tty appeared")

        res = self._dut_exec_on(tty, code, settle=reattached)
        if res.get("transport_error") and reused:
            # The reused node could not be reached, which is the stale-export
            # case: rebuild and try once. Gated on the transport flag rather than
            # on returncode, because a DUT-side exception is a working link
            # running failing code and re-running it would repeat its effects.
            fresh = self._rebuild_dut_link()
            if fresh:
                tty, reattached = fresh, True
                res = self._dut_exec_on(tty, code, settle=True)
        res.pop("transport_error", None)
        return dict(res, tty=tty, reattached=reattached)

    def pinmap(self) -> dict:
        """Report the pod's own DUT-facing GPIO assignments (SWD/nRST/I2C-target).

        The pod side of the interconnect; pair with the registry dut.wiring for
        the DUT-side pins.
        """
        out = self.exec(
            "import annealage_pod._rp2_pinmap as p; print(p.pinmap())")
        return _last_dict(out)

    def discover_dut(self) -> dict:
        """Read the connected DUT's generic ADIv5/Cortex-M identity over SWD.

        Returns the on-pod ops.discover() dict: architecturally-generic IDs
        (dpidr, ap_idr, cpuid, rom_base) the host decodes/compares - no
        family-specific reads, no core halt. {"ok": False, "err": ...} if SWD
        does not connect (DUT unpowered / not wired).
        """
        out = self._exec_guarded(
            "import annealage_pod.debug.ops as o; print(o.discover(caller=%r))"
            % (self.caller,))
        return _last_dict(out)

    # ── DUT register / memory peek-poke over SWD (on-pod debug stack) ──────
    # Single-shot SWD debug-interface ops, distinct from the gdb session and
    # from the USB/IP forward. Registers need the core halted (halt_dut /
    # reset_dut mode='halt'); memory is a live MEM-AP access.

    def halt_dut(self, keep_attached: bool = False, force: bool = False) -> dict:
        """Halt the DUT core over SWD and hold it (no auto-resume).

        Required before read_reg/write_reg. Freezes the target, including its
        USB - any active USB/IP forward stalls. Detaches a live USB/IP session
        first (a frozen DUT mid-forward wedges the pod, same as reset/flash);
        keep_attached=True overrides. Shares _guard_live_attach with the other
        SWD ops, so it also refuses when another host holds that attachment
        unless force=True bumps it. Returns {ok, halted, dhcsr[, stole_from]}.
        """
        stolen = self._guard_live_attach(keep_attached, force=force)
        result = _last_dict(self._exec_guarded(
            "import annealage_pod.debug.ops as o; print(o.halt(caller=%r))"
            % (self.caller,)))
        if stolen:
            result["stole_from"] = stolen
        return result

    def resume_dut(self) -> dict:
        """Resume the DUT core over SWD after halt_dut / reset_dut mode='halt'."""
        return _last_dict(self._exec_guarded(
            "import annealage_pod.debug.ops as o; print(o.resume(caller=%r))"
            % (self.caller,)))

    def read_reg(self, reg) -> dict:
        """Read one DUT core register over SWD (core must be halted first).

        reg is a regsel int 0..18 or a name (r0..r12, sp, lr, pc, xpsr, msp,
        psp). Returns {ok, regsel, value} or {ok: False, err} if the core is
        running. Registers are read via the debug DCRSR/DCRDR, which require a
        halted core.
        """
        regsel = _resolve_regsel(reg)
        return _last_dict(self._exec_guarded(
            "import annealage_pod.debug.ops as o; print(o.read_reg(%d, caller=%r))"
            % (regsel, self.caller)))

    def write_reg(self, reg, value: int) -> dict:
        """Write one DUT core register over SWD (core must be halted first)."""
        regsel = _resolve_regsel(reg)
        return _last_dict(self._exec_guarded(
            "import annealage_pod.debug.ops as o; "
            "print(o.write_reg(%d, %d, caller=%r))"
            % (regsel, value & 0xFFFFFFFF, self.caller)))

    # MEM-AP single-transfer cap (mirrors dbgsrv.MAX_DATA); larger reads/writes
    # belong on the streaming read_dut/flash_dut paths.
    _MAX_MEM = 4096

    def read_mem(self, addr: int, length: int) -> dict:
        """Read DUT memory over SWD, returned inline as hex (<= 4096 bytes).

        A live MEM-AP read - works whether the core runs or is halted (halt_dut
        first for a coherent snapshot). For bulk dumps to a file use read_dut.
        Returns {ok, addr, length, hex}. Raises ValueError for an out-of-range
        length (fails locally instead of after a pod round-trip).
        """
        if not 0 <= length <= self._MAX_MEM:
            raise ValueError("length %d out of range 0..%d (use read_dut for bulk)"
                             % (length, self._MAX_MEM))
        return _last_dict(self._exec_guarded(
            "import annealage_pod.debug.ops as o; "
            "print(o.read_mem(%d, %d, caller=%r))"
            % (addr, length, self.caller)))

    def write_mem(self, addr: int, data, protect=None) -> dict:
        """Write DUT memory over SWD (RAM/peripherals only, <= 4096 bytes).

        data is bytes or a hex string. `protect` is a list of [lo, hi)
        write-protected address ranges (the declared DUT flash geometry + the
        Cortex-M code-region floor, via registry.dut_protect_ranges); a write
        landing in one is refused here before the round-trip and re-checked
        on-pod as a backstop. Without `protect`, the on-pod side still applies
        the code-region backstop (addr < 0x20000000). A live MEM-AP write.
        Returns {ok, addr, length}.
        """
        import binascii as _b
        data_hex = data if isinstance(data, str) else _b.hexlify(bytes(data)).decode()
        nbytes = len(data_hex) // 2
        if nbytes > self._MAX_MEM:
            raise ValueError("data %d bytes exceeds %d" % (nbytes, self._MAX_MEM))
        refused = check_write_protect(addr, nbytes, protect)
        if refused:
            return refused
        prot_arg = ("None" if not protect
                    else repr([[int(lo), int(hi)] for lo, hi in protect]))
        return _last_dict(self._exec_guarded(
            "import annealage_pod.debug.ops as o;"
            " print(o.write_mem(%d, %r, protect=%s, caller=%r))"
            % (addr, data_hex, prot_arg, self.caller)))

    @staticmethod
    def _dump_stream_cmd(addr: int, length: int, port: int, caller=None) -> str:
        """Build the on-pod dump_stream invocation (pure, for testability)."""
        return (
            "import annealage_pod.debug.ops as o;"
            "print(o.dump_stream(%d, %d, port=%d, caller=%r))"
            % (addr, length, port, caller)
        )

    def read_dut(self, addr: int, length: int, out_path: str,
                 port: int = 3334) -> str:
        """Explicitly read `length` bytes of DUT memory from `addr` to a host file.

        Streamed straight from pod RAM over TCP into the host file, no pod
        filesystem (the reverse of flash_dut). This is the only path that
        returns target contents, and only when called; flashing never reads the
        DUT back to the host.
        """
        result: dict = {}

        def _run():
            try:
                result["out"] = self._exec_guarded(
                    self._dump_stream_cmd(addr, length, port, caller=self.caller))
            except Exception as exc:  # noqa: BLE001 - surfaced to caller
                result["exc"] = exc

        worker = threading.Thread(target=_run)
        worker.start()
        sock = self._connect_worker_stream(port, worker, result, "dump")
        sock.settimeout(None)   # transfer paced by the pod, do not time out
        got = 0
        try:
            with open(out_path, "wb") as f:
                while got < length:
                    block = sock.recv(min(65536, length - got))
                    if not block:
                        break
                    f.write(block)
                    got += len(block)
        finally:
            sock.close()
        worker.join()
        if "exc" in result:
            raise result["exc"]
        return out_path

    # ── DUT GDB endpoint (on-pod debug stack, workstream D3) ──────────────

    @staticmethod
    def _gdb_serve_cmd(port: int, reset_halt: bool, caller=None) -> str:
        """Build the on-pod gdb_serve invocation (pure, for testability)."""
        return (
            "import annealage_pod.debug.ops as o;"
            "print(o.gdb_serve(port=%d, reset_halt=%s, caller=%r))"
            % (port, bool(reset_halt), caller)
        )

    def gdb_endpoint(self, listen_port: int = 0, gdb_port: int = 3335,
                     reset_halt: bool = True,
                     resume_window_ms: int = 200,
                     on_listen: Optional[Callable] = None) -> tuple:
        """Start the on-pod GDB binary server and a local RSP translator.

        A worker thread runs the on-pod gdb_serve over the REPL; the main
        thread builds a GdbServer that poll-connects to the pod debug socket
        (port gdb_port), binds a local gdb-facing RSP listener, and serves one
        gdb session. on_listen, if given, is called with (host, port) once the
        listener is bound. Returns ('127.0.0.1', actual_listen_port) after gdb
        detaches; the worker is then joined.

        Mirrors flash_dut: the blocking on-pod server runs in a worker while
        the host serves over a direct TCP socket.
        """
        from pod.gdbserver import GdbServer

        result: dict = {}

        def _run():
            try:
                result["out"] = self._exec_guarded(
                    self._gdb_serve_cmd(gdb_port, reset_halt, caller=self.caller))
            except Exception as exc:  # noqa: BLE001 - surfaced to caller
                result["exc"] = exc

        worker = threading.Thread(target=_run)
        worker.start()
        try:
            server = GdbServer(
                resolver=self._resolver,
                pod_port=gdb_port,
                listen_port=listen_port,
                resume_window_ms=resume_window_ms,
                connect_timeout=_GUARDED_CONNECT_S,
                alive=worker.is_alive,
            )
            bound = server.serve_forever(on_listen=on_listen)
        finally:
            worker.join()
        if "exc" in result:
            raise result["exc"]
        return bound

    # ── persistent streaming REPL session (ampremote transport) ───────────

    def open_session(self, log_path=None, device=None, on_output=None,
                     buffer_bytes=None, *, mount=None, pre_exec=None,
                     pre_cp=None, soft_reset=False, unsafe_links=False,
                     reconnect=True):
        """Open a session, holding the host tty lock until it is closed."""
        from pod import locks
        lock = locks.hold("tty-" + device, self.caller) if device else None
        if lock:
            lock.__enter__()
        lock_guard = threading.Lock()

        def release_lock():
            nonlocal lock
            with lock_guard:
                if lock:
                    held, lock = lock, None
                    held.__exit__(None, None, None)

        try:
            sess = self._open_session(
                log_path, device, on_output, buffer_bytes, mount=mount,
                pre_exec=pre_exec, pre_cp=pre_cp, soft_reset=soft_reset,
                unsafe_links=unsafe_links, reconnect=reconnect,
                on_stopped=release_lock if lock else None)
        except BaseException:
            release_lock()
            raise
        if lock:
            close = sess.close
            def close_locked():
                try:
                    return close()
                finally:
                    release_lock()
            sess.close = close_locked
        return sess

    def _open_session(self, log_path=None, device=None, on_output=None,
                      buffer_bytes=None, *, mount=None, pre_exec=None,
                      pre_cp=None, soft_reset=False, unsafe_links=False,
                      reconnect=True, on_stopped=None):
        """Open a persistent streaming REPL session and return it (opened).

        Streams the target's stdout to log_path + an in-memory tail buffer and
        accepts injected stdin (session.send / .interrupt). The default target
        is the pod's own socket REPL at the resolved IPv6-first endpoint (where
        its asyncio app + aiorepl live); pass `device` to point the same session
        at any mpremote device string instead (e.g. a DUT CDC tty). Holds the
        pod's single socket-REPL slot for its lifetime - call .close() when done
        (the target keeps running). Auto-reconnects across drops / target
        reboots (reconnect=False to disable). See pod.session.ReplSession.

        Chained setup before the persistent connect (mirrors `mpremote <cmd>...
        repl`), applied in this order:
          soft_reset -> pre_cp -> pre_exec  (each a normal one-shot ampremote
              verb in its own connection; they are stateless and persist), then
          mount      (kept on the SESSION's connection - the mount fs hook RPCs
              back over it, so it cannot live in a throwaway process).
        pre_exec is a list of code strings; pre_cp a list of (src, dst) pairs;
        mount a host directory (stays mounted for the session's lifetime).
        pre_exec code must RETURN - it runs as a one-shot exec in its own
        connection before the session opens, so a non-returning snippet (e.g. a
        bare loop) hangs that exec; start long-running work via session.send
        after connecting instead.
        """
        from pod import session as _session
        target = device or self._resolver.ampremote_target(self.repl_port)

        # The setup chain runs against the SESSION'S target, so a DUT session
        # sets up the DUT. Routing it through self.exec()/self.cp() would send
        # it to the pod regardless of which target the session then connects to.
        def _setup(*argv, **kw):
            out = self._runner([_ampremote_exe(), "connect", target] + list(argv),
                               capture_output=True, text=True)
            if kw.get("check") and getattr(out, "returncode", 0) != 0:
                raise PodExecError(argv[0], out.returncode,
                                   getattr(out, "stdout", ""),
                                   getattr(out, "stderr", ""),
                                   caller=self.caller)
            return out

        if soft_reset:
            _setup("soft-reset")            # best-effort, own connection
        # cp and exec are checked: a setup step that failed silently would leave
        # the session connected to a target that is not in the state asked for.
        for src, dst in (pre_cp or []):
            _setup("fs", "cp", src, dst, check=True)
        for code in (pre_exec or []):
            _setup("exec", code, check=True)
        kwargs = {"log_path": log_path, "on_output": on_output,
                  "unsafe_links": unsafe_links, "reconnect": reconnect}
        if mount is not None:
            kwargs["mount"] = os.path.abspath(mount)
        if buffer_bytes is not None:
            kwargs["buffer_bytes"] = buffer_bytes
        if on_stopped:
            class LockedSession(_session.ReplSession):
                def _reader(self):
                    try:
                        super()._reader()
                    finally:
                        # close() owns teardown when it requested the stop.
                        if not self._stop.is_set():
                            self._teardown_transport()
                            on_stopped()
            session_type = LockedSession
        else:
            session_type = _session.ReplSession
        return session_type(target, **kwargs).open()

    # ── DUT-facing peripherals (curated machine helpers, workstream E) ────

    def i2c_target(self, addr: int = 0x42, regs=None, bus: int = 1,
                   scl: int = 11, sda: int = 10, size: int = 256,
                   name: str = "i2c_target") -> dict:
        """Bring up a persistent hardware I2C target (register file) on the pod.

        The pod becomes an I2C device at `addr` on hardware I2C `bus` (pins
        scl/sda), backing a `size`-byte register file the DUT controller reads
        and writes (e.g. readfrom_mem(addr, off, n)). `regs` seeds the file from
        offset 0. The target persists until released. Bench default: I2C1,
        SCL=GP11, SDA=GP10.
        """
        regs_arg = "None" if regs is None else repr([int(b) & 0xFF for b in regs])
        code = (
            "import annealage_pod.peripherals as p;"
            "print(p.i2c_target(addr=%d, regs=%s, bus=%d, scl=%d, sda=%d,"
            " size=%d, name=%r))"
            % (addr, regs_arg, bus, scl, sda, size, name)
        )
        return _last_dict(self.exec(code))

    def i2c_target_regs(self, off: int = 0, length: Optional[int] = None,
                        write=None, name: str = "i2c_target") -> dict:
        """Read or write the pod I2C target's register file from the host.

        With `write` set (iterable of bytes), write it at `off` first; returns
        the window [off:off+length] (length defaults to the rest of the file).
        """
        write_arg = "None" if write is None else repr([int(b) & 0xFF for b in write])
        len_arg = "None" if length is None else str(int(length))
        code = (
            "import annealage_pod.peripherals as p;"
            "print(p.i2c_target_regs(off=%d, length=%s, write=%s, name=%r))"
            % (off, len_arg, write_arg, name)
        )
        return _last_dict(self.exec(code))

    def spi_target(self, mode: int = 0, bits: int = 8, miso: int = 16,
                   mosi: int = 19, sck: int = 18, cs: int = 17, size: int = 1024,
                   personality: str = "stream", table_size: int = 256,
                   name: str = "spi_target") -> dict:
        """Bring up a persistent PIO SPI target on the pod.

        The pod becomes the SPI peripheral, SPI mode 0-3, 8-bit only. With
        `personality='stream'` (default), MISO replays a 0..255 counter for
        any transfer length, MOSI is captured into a `size`-byte overwrite
        ring. With `personality='regfile'`, the pod is a [reg_ptr][data...]
        register-file responder over `table_size` bytes each way (see
        spi_target_regs). Bench default pins: MISO=GP16, MOSI=GP19, SCK=GP18,
        CS=GP17.
        """
        code = (
            "import annealage_pod.peripherals as p;"
            "print(p.spi_target(mode=%d, bits=%d, miso=%d, mosi=%d, sck=%d,"
            " cs=%d, size=%d, personality=%r, table_size=%d, name=%r))"
            % (mode, bits, miso, mosi, sck, cs, size, personality, table_size, name)
        )
        return _last_dict(self.exec(code))

    def spi_target_status(self, name: str = "spi_target") -> dict:
        """Read the pod SPI target's status: byte count, transfer count, captured ring."""
        code = (
            "import annealage_pod.peripherals as p;"
            "print(p.spi_target_status(name=%r))" % name
        )
        return _last_dict(self.exec(code))

    def spi_target_regs(self, off: int = 0, length: Optional[int] = None,
                        write=None, table: str = "read",
                        name: str = "spi_target") -> dict:
        """Read or write the pod SPI target's regfile backing table from the host.

        `table` is 'read' (served on MISO) or 'write' (filled from MOSI). With
        `write` set (iterable of bytes), write it at `off` first; returns the
        window [off:off+length] (length defaults to the rest of the table).
        Only valid for a `personality='regfile'` instance.
        """
        write_arg = "None" if write is None else repr([int(b) & 0xFF for b in write])
        len_arg = "None" if length is None else str(int(length))
        code = (
            "import annealage_pod.peripherals as p;"
            "print(p.spi_target_regs(off=%d, length=%s, write=%s, table=%r,"
            " name=%r))"
            % (off, len_arg, write_arg, table, name)
        )
        return _last_dict(self.exec(code))

    def peripheral_release(self, name: str = "*") -> dict:
        """Release one named pod peripheral instance, or all of them with '*'."""
        code = ("import annealage_pod.peripherals as p; print(p.release(%r))"
                % name)
        return _last_dict(self.exec(code))

    def peripheral_list(self) -> dict:
        """List the live named pod peripheral instances."""
        code = "import annealage_pod.peripherals as p; print(p.instances())"
        return _last_dict(self.exec(code))

    def gpio(self, pin: int, value: Optional[int] = None, mode: str = "out",
             pull: Optional[str] = None) -> dict:
        """Read (value=None) or drive a pod GPIO; returns the resulting level."""
        val_arg = "None" if value is None else str(int(bool(value)))
        code = (
            "import annealage_pod.peripherals as p;"
            "print(p.gpio(%d, value=%s, mode=%r, pull=%r))"
            % (pin, val_arg, mode, pull)
        )
        return _last_dict(self.exec(code))

    def adc(self, pin: int) -> dict:
        """Sample a pod ADC channel; returns raw u16 and a 3.3V-ref voltage."""
        code = ("import annealage_pod.peripherals as p; print(p.adc(%d))" % pin)
        return _last_dict(self.exec(code))

    # ── DUT logic analyser (PIO capture on the pod, workstream E / Track 2) ─

    SYS_HZ = 150_000_000   # pod PIO clock; rate = SYS_HZ / clkdiv

    @staticmethod
    def _la_stream_cmd(base_pin: int, width: int, rate: int, depth: int,
                       trigger, port: int, sm_id: int) -> str:
        """Build the on-pod la_stream invocation (pure, for testability)."""
        trig = "None"
        if trigger is not None:
            trig = "(%d, %r)" % (int(trigger[0]), str(trigger[1]))
        return (
            "import annealage_pod.debug.ops as o;"
            "print(o.la_stream(%d, width=%d, rate=%d, depth=%d, trigger=%s,"
            " port=%d, sm_id=%d))"
            % (base_pin, width, int(rate), depth, trig, port, sm_id)
        )

    @staticmethod
    def _recv_exact(sock, n: int) -> bytes:
        """Read exactly n bytes from sock or raise EOFError."""
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise EOFError(
                    "pod closed mid-capture (%d/%d bytes)" % (len(buf), n))
            buf += chunk
        return bytes(buf)

    def logic_analyse(self, base_pin: int, width: int = 1, rate: int = 1000000,
                      depth: int = 8000, trigger=None, out_path: str = "capture.vcd",
                      port: int = 3336, sm_id: int = 0, names=None) -> dict:
        """Capture DUT pins with the pod logic analyser and write VCD to out_path.

        Swaps SWD out on the pod, captures `depth` samples of `width` contiguous
        pins from `base_pin` at ~`rate` Hz (optional trigger=(pin, cond) with cond
        in 'rise'/'fall'/'high'/'low'), streams the raw capture over TCP, and
        decodes it to VCD. SWD is restored lazily on the pod's next debug op.
        Returns {ok, out_path, width, rate, clkdiv, words, complete, samples}.
        """
        from pod import vcd

        result: dict = {}

        def _run():
            try:
                result["out"] = self.exec(self._la_stream_cmd(
                    base_pin, width, rate, depth, trigger, port, sm_id))
            except Exception as exc:  # noqa: BLE001 - surfaced to caller
                result["exc"] = exc

        worker = threading.Thread(target=_run)
        worker.start()
        sock = None
        for _ in range(150):
            if "exc" in result:
                break
            try:
                sock = socket.create_connection(
                    self._resolver.endpoint(port), timeout=5)
                break
            except OSError:
                time.sleep(0.1)
        if sock is None:
            worker.join()
            exc = result.get("exc")
            raise RuntimeError(
                "could not connect to pod LA port %d: %r\n%s"
                % (port, exc, getattr(exc, "stderr", "") or ""))
        # Bound the wait so a pod that accepts but never sends (capture error,
        # flaky link) raises instead of hanging the caller forever; generous
        # enough to cover a trigger wait plus a large capture.
        sock.settimeout(60)
        try:
            words, w, clkdiv, complete = struct.unpack(
                "<IIII", self._recv_exact(sock, 16))
            raw = self._recv_exact(sock, words * 4)
        finally:
            sock.close()
        worker.join()
        if "exc" in result:
            raise result["exc"]
        rate_actual = self.SYS_HZ / clkdiv
        samples = vcd.decode_to_vcd(raw, words, w, rate_actual, out_path,
                                    names=names)
        return {"ok": True, "out_path": out_path, "width": w,
                "rate": rate_actual, "clkdiv": clkdiv, "words": words,
                "complete": bool(complete), "samples": samples}

    @staticmethod
    def _swd_trace_cmd(action: str, pins, rate: int, depth: int,
                       sm_id: int, port: int) -> str:
        """Build the on-pod swd_trace invocation (pure, for testability)."""
        return (
            "import annealage_pod.debug.ops as o;"
            "print(o.swd_trace(%r, pins=%r, rate=%d, depth=%d, sm_id=%d, port=%d))"
            % (action, tuple(pins), int(rate), depth, sm_id, port)
        )

    def swd_trace(self, action: str = "sysreset", pins=(14, 15), rate: int = 12_500_000,
                  depth: int = 320000, out_path: str = "swd-trace.vcd",
                  port: int = 3337, sm_id: int = 1) -> dict:
        """Trace the pod's SWD lines around one SWD operation and write a VCD.

        Mirrors logic_analyse but brackets an op (action: 'sysreset'/'halt'/'info')
        and returns the pod's diaglog events plus the detection-time record.
        Returns {ok, out_path, width, rate, clkdiv, words, complete, samples, events, detection}.
        """
        from pod import vcd

        result: dict = {}

        def _run():
            try:
                result["out"] = self.exec(self._swd_trace_cmd(
                    action, pins, rate, depth, sm_id, port))
            except Exception as exc:  # noqa: BLE001 - surfaced to caller
                result["exc"] = exc

        worker = threading.Thread(target=_run)
        worker.start()
        sock = None
        for _ in range(150):
            if "exc" in result:
                break
            try:
                sock = socket.create_connection(
                    self._resolver.endpoint(port), timeout=5)
                break
            except OSError:
                time.sleep(0.1)
        if sock is None:
            worker.join()
            exc = result.get("exc")
            raise RuntimeError(
                "could not connect to pod SWD-trace port %d: %r\n%s"
                % (port, exc, getattr(exc, "stderr", "") or ""))
        sock.settimeout(60)
        try:
            words, w, clkdiv, complete = struct.unpack(
                "<IIII", self._recv_exact(sock, 16))
            raw = self._recv_exact(sock, words * 4)
        finally:
            sock.close()
        worker.join()
        if "exc" in result:
            raise result["exc"]

        rate_actual = self.SYS_HZ / clkdiv
        if pins == (14, 15):
            names = ["SWDIO", "SWCLK"]
        elif pins == (13, 15):
            names = ["NRST", "SWDIO", "SWCLK"]
        else:
            names = None
        samples = vcd.decode_to_vcd(raw, words, w, rate_actual, out_path,
                                    names=names)

        meta = _last_dict(result.get("out", ""))
        result_dict = {
            "ok": bool(meta.get("ok", True)),
            "out_path": out_path,
            "width": w,
            "rate": rate_actual,
            "clkdiv": clkdiv,
            "words": words,
            "complete": bool(complete),
            "samples": samples,
            "events": meta.get("events"),
            "detection": meta.get("detection"),
            "action": action,
        }
        if meta.get("ok") is False:
            result_dict["error"] = meta.get("err")
        return result_dict

    # ── stubbed methods (pending future phases) ──────────────────────────

    def _usbip_host(self):
        """The host string for the usbip client.

        Use the resolver's chosen target (IPv6-first, reachable, identity-checked)
        so the usbip path follows the same connect strategy as every other
        transport instead of a hostname/IPv4 that can be stale or unroutable.
        usbip-utils handles a v6 literal (ULA) and link-local-with-zone. Falls
        back to a static handle only if resolution fails entirely.
        """
        try:
            return self._resolver.resolve()
        except Exception:  # noqa: BLE001 - fall back to a static handle
            r = self._resolver
            return (r.hostname or r.addr4 or (r.addr6[0] if r.addr6 else None)
                    or self.address)

    def usbip_list(self) -> list:
        """The DUT USB devices the pod exports over USB/IP (live VID:PID + busid)."""
        from pod import usbip as _u
        return _u.list_remote(self._usbip_host())

    def reprobe_dut(self, force: bool = False) -> dict:
        """Recover a DUT the pod host is not exporting, without a cold power cycle.

        Runs usbhost.reprobe() on the pod. Two cases it covers:
          - mounted-but-unexportable: the DUT enumerated (tuh_mounted) but the
            USB/IP export slot was never populated because no rescan ran after it
            mounted (mount-after-initial-rescan / hot-plug-after-start). reprobe
            re-seeds the slot from the already-valid descriptor cache.
          - warm-reset connect-edge miss: the DUT re-presented D+ with no 0->1
            edge, so the host never enumerated it; reprobe synthesizes the attach
            to re-enumerate, then re-seeds.
        Non-destructive to a working forward held by THIS host. The synthesized
        re-enumeration in the second case would break one held by another host,
        so this refuses when another host holds the usbip import, naming it,
        unless force=True bumps it; a forced bump adds stole_from to the result.
        Returns {ok, mounted[, err, stole_from]} where mounted is the
        tuh_mounted address bitmask. ok=False if the pod firmware predates the
        reprobe verb.
        """
        stolen = self._gate_usbip(force)
        out = self.exec(
            "import usbhost\n"
            "if hasattr(usbhost, 'reprobe'):\n"
            "    usbhost.reprobe()\n"
            "    print({'ok': True, 'mounted': usbhost.mounted()})\n"
            "else:\n"
            "    print({'ok': False, 'err': 'pod firmware has no usbhost.reprobe'})\n"
        )
        result = _last_dict(out)
        if stolen:
            result["stole_from"] = stolen
        return result

    def usbip_attach(self, ensure: bool = True) -> dict:
        """Export the DUT over USB/IP and attach it on this host.

        With ensure=True, first brings the pod's USB host + usbip server up over
        the REPL (see pod.usbip.ensure_server - note the Wi-Fi risk). Lists the
        exported device for its live VID:PID + busid, attaches it (sudo), and
        returns {busid, vid, pid, tty}; tty is the DUT's CDC device, or None if
        it did not enumerate in time.

        If the pod exports nothing on the first list, reprobe_dut() is tried once
        (the DUT may be mounted-but-unexportable or a warm-reset edge-miss) and
        the list retried, so a consumer recovers without a manual step.
        """
        from pod import usbip as _u
        # Idempotent: the pod's usbip server allows one import per busid, so a
        # second attach while this host already holds one is refused with
        # "Request Failed". Reuse the attachment instead, which also avoids
        # needing the pod's REPL for ensure_server when there is nothing to do.
        held = self.attached_ports()
        if held:
            tty = _u.forwarded_tty(held)
            if tty:
                busid = next((p["busid"] for p in _u.ports()
                              if p["port"] in held), None)
                # Same keys as the attach path below, so a caller never has to
                # ask which route produced the result before reading it. Read
                # locally from sysfs: querying the pod would put a round trip on
                # the one route whose purpose is to touch nothing.
                vid, pid = _u.tty_usb_ids(tty)
                return {"busid": busid, "vid": vid, "pid": pid, "tty": tty,
                        "port": held[0], "already_attached": True}
        if ensure:
            _u.ensure_server(self)
        host = self._usbip_host()
        devs = _u.list_remote(host)
        if not devs:
            self.reprobe_dut()
            devs = _u.list_remote(host)
        if not devs:
            raise RuntimeError(
                "pod %s exports no USB device - is the DUT on the pod USB host "
                "port and enumerated? (reprobe did not recover it)" % host)
        dev = dict(devs[0])
        before = _u.serial_devices()
        _u.attach(host, dev["busid"])
        dev["tty"] = _u.wait_for_new_tty(before)
        return dev

    def attached_ports(self) -> list:
        """Host vhci ports currently attached to THIS pod.

        A port matches if its `usbip port` remote either

          - equals one of this pod's handles (hostname / addr4 / addr6 / seed /
            the resolver's cached connect address), each normalised to a
            canonical compressed IP or a lowercased, dot-stripped hostname
            (surrounding brackets and any %zone stripped) so a v4, ULA, global,
            or link-local attach matches however each side spelled it; or
          - is an IPv6 address whose EUI-64 interface id equals one of the pod's
            (see _iid6). This is the drift-proof match: if the pod's ULA prefix
            changed or it attached over a global/link-local not among the stored
            handles, the exact-string compare misses it but the interface id
            still identifies the same NIC. Without it detach silently no-ops and
            an SWD reset/flash runs under a live forward (the task-#1 hazard).

        The cached connect address is included because usbip_attach connects to
        resolver.resolve(), which on the mDNS-fallback tier returns a live-resolved
        address that need not be one of the static handles. Uses no network.
        """
        from pod import usbip as _u

        def _norm(a):
            a = (a or "").split("%")[0].strip().rstrip(".")
            if a.startswith("[") and a.endswith("]"):
                a = a[1:-1]
            try:
                return ipaddress.ip_address(a).compressed
            except ValueError:
                return a.lower()
        r = self._resolver
        handles = [r.hostname, r.addr4, r.cached] + list(r.addr6)
        if self._seed_address:
            handles.append(self._seed_address)
        mine = {_norm(a) for a in handles if a}
        my_iids = {i for i in (_iid6(a) for a in handles) if i is not None}
        matched = []
        for p in _u.ports():
            remote = p.get("remote")
            if _norm(remote) in mine or _iid6(remote) in my_iids:
                matched.append(p["port"])
        return matched

    def usbip_detach(self, port=None):
        """Detach a vhci port, or (port=None) every port attached to this pod.

        Returns True for an explicit port, or {"detached": [ports]} for the
        detach-all form.
        """
        from pod import usbip as _u
        if port is not None:
            return _u.detach(port)
        detached = []
        for p in self.attached_ports():
            try:
                _u.detach(p)
                detached.append(p)
            except Exception:  # noqa: BLE001 - continue detaching the rest
                pass
        return {"detached": detached}

    def uart_stream(self, port: int = 2000, duration: float = None,
                    on_output=None, interactive: bool = False,
                    out_path: str = None) -> dict:
        """Stream DUT UART output over TCP to stdout / on_output / file.

        Connects a TCP socket to the pod's UART listener (always-bound at boot,
        port advertised as uart_port in mDNS TXT). Two modes:
          - tail (default): stream pod->host bytes until duration or Ctrl-C;
          - interactive (interactive=True): also forward host stdin to the socket.
        Uses self._resolver.endpoint(port) for IPv6-first connect (same strategy
        as logic_analyse / flash_dut). Raw bytes, no framing. Returns
        {ok, bytes_received}.
        """
        sock = None
        for _ in range(150):
            try:
                sock = socket.create_connection(
                    self._resolver.endpoint(port), timeout=5)
                break
            except OSError:
                time.sleep(0.1)
        if sock is None:
            raise RuntimeError(
                "pod UART port %d refused connection - bridge may not be running"
                % port)
        sock.settimeout(0.1)
        return _uart.pump(sock, duration=duration, on_output=on_output,
                          interactive=interactive, out_path=out_path)

    def telemetry(self) -> None:
        """Read INA228 power telemetry from the pod carrier.

        Pending Phase 5: requires INA228 driver and custom carrier hardware.
        """
        raise NotImplementedError(
            "telemetry is not yet implemented - pending Phase 5 (INA228 telemetry, custom carrier)"
        )
