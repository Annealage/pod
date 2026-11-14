"""Client for the pod's debug-log listener.

The pod keeps a RAM ring of event lines and serves it on a TCP port
(`log-port` in its mDNS TXT record, default 8268). One reader at a time: a
second connect gets one `# busy` line and is closed. On connect the pod sends

    # annealage-pod-log v1 boot=<id> now_ms=<ticks_ms>

then the whole ring, then live lines. Event lines are `<seq> <ms> <tag> k=v ...`
with a monotonically increasing `seq`; `# dropped <N>` marks a gap; any other
`#` line is meta. Events survive a reader disconnect but not a pod reset, which
shows up as a new boot id in the header.

PodLogCapture reads that stream on a daemon thread into a file and a bounded
in-memory tail. It never raises into its caller: a pod that has no listener, is
unreachable or is busy leaves `error` set and the caller's work proceeds.
"""

import os
import re
import socket
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

DEFAULT_LOG_PORT = 8268
DEFAULT_TAIL_LINES = 200

_HEADER_RE = re.compile(r"^# annealage-pod-log\b.*?\bboot=(\S+)")
_DROPPED_RE = re.compile(r"^# dropped (\d+)")
_EVENT_RE = re.compile(r"^(\d+) ")


def log_dir() -> Path:
    """Directory for capture files: ``$ANNEALAGE_POD_LOG_DIR`` if set, else
    ``$XDG_CACHE_HOME/annealage-pod/logs``, else ``~/.cache/annealage-pod/logs``."""
    env = os.environ.get("ANNEALAGE_POD_LOG_DIR")
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "annealage-pod" / "logs"


def _safe(label: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", label or "pod").strip("_") or "pod"


def default_path(label: str, directory=None) -> Path:
    """``<dir>/<label>-<UTC timestamp>.log``, unique per capture."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    base = Path(directory) if directory else log_dir()
    return base / ("%s-%s.log" % (_safe(label), stamp))


class PodLogCapture:
    """Capture the pod's debug log to a file and an in-memory tail.

    endpoint: a ``(host, port)`` tuple, or a callable returning one. A callable
    is resolved on the reader thread, so a slow or failing pod resolution never
    delays the caller.

    Use as a context manager (``with PodLogCapture(...) as cap``) or call
    ``start()`` / ``close()``. ``error`` is None while the capture is healthy and
    otherwise names why no log is arriving; it is cleared when a header is read.
    """

    def __init__(self, endpoint, label: str = "pod", *, path=None,
                 directory=None, max_lines: int = DEFAULT_TAIL_LINES,
                 on_line: Optional[Callable[[str], None]] = None,
                 connect_timeout: float = 3.0, retry_delay: float = 1.0,
                 settle: float = 0.3):
        self._endpoint = endpoint
        self.label = label
        self._explicit_path = Path(path) if path else None
        self._directory = directory
        self._on_line = on_line
        self._connect_timeout = connect_timeout
        self._retry_delay = retry_delay
        self._settle = settle

        self.path: Optional[Path] = None
        self.error: Optional[str] = None
        self.boot: Optional[str] = None
        self.boots: list = []
        self.dropped = 0

        self._lines = deque(maxlen=max(1, max_lines))   # (seq or None, text)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._sock: Optional[socket.socket] = None
        self._file = None
        self._last_seq = -1
        self._last_rx = time.monotonic()
        self._header_seen = False
        self._skip_dropped = False
        self._connected_once = False
        self._done = threading.Event()

    # ── lifecycle ────────────────────────────────────────────────────────

    def start(self) -> "PodLogCapture":
        if self._thread is not None:
            return self
        try:
            path = self._explicit_path or default_path(self.label, self._directory)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._file = open(path, "a", encoding="utf-8", buffering=1)
            self.path = path
        except OSError as exc:
            self._file = None
            self.error = "log file not writable: %s" % exc
        self._last_rx = time.monotonic()
        self._thread = threading.Thread(
            target=self._run, name="pod-log-capture", daemon=True)
        self._thread.start()
        return self

    def close(self, settle: Optional[float] = None) -> None:
        """Stop reading. When connected, first wait until the stream has been
        quiet for `settle` seconds (at most 1 s) so lines the pod emitted just
        before the caller's operation returned are still captured."""
        if self._thread is None:
            return
        wait = self._settle if settle is None else settle
        if wait > 0 and self._header_seen and not self._done.is_set():
            deadline = time.monotonic() + 1.0
            while (time.monotonic() < deadline and not self._done.is_set()
                   and time.monotonic() - self._last_rx < wait):
                time.sleep(0.02)
        self._stop.set()
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        self._thread.join(timeout=2.0)
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass

    def __enter__(self) -> "PodLogCapture":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()

    # ── reading what was captured ────────────────────────────────────────

    def tail(self, n: int = 40) -> list:
        """The last `n` captured lines (events and meta), oldest first."""
        with self._lock:
            lines = [text for _seq, text in self._lines]
        return lines[-n:] if n > 0 else []

    def lines_since(self, seq: int) -> list:
        """Event lines with a sequence number above `seq`, oldest first."""
        with self._lock:
            return [text for s, text in self._lines if s is not None and s > seq]

    @property
    def last_seq(self) -> int:
        return self._last_seq

    @property
    def connected(self) -> bool:
        return self._header_seen and self._sock is not None

    @property
    def finished(self) -> bool:
        """True once the reader thread has stopped for good."""
        return self._done.is_set()

    def wait_idle(self, idle: float = 1.0, timeout: float = 10.0) -> None:
        """Block until the stream has been quiet for `idle` seconds after a
        header (or the reader gave up), but no longer than `timeout`."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._done.is_set():
            if (self._header_seen
                    and time.monotonic() - self._last_rx >= idle):
                return
            time.sleep(0.02)

    # ── reader thread ────────────────────────────────────────────────────

    def _resolve(self):
        ep = self._endpoint
        return ep() if callable(ep) else ep

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                retry = self._session()
                if not retry or self._stop.is_set():
                    break
                self._stop.wait(self._retry_delay)
        except Exception as exc:  # noqa: BLE001 - never raise into the caller
            self.error = "log capture failed: %r" % (exc,)
        finally:
            self._done.set()

    def _session(self) -> bool:
        """One connection. Returns whether to try again."""
        try:
            host, port = self._resolve()
            sock = socket.create_connection(
                (host, port), timeout=self._connect_timeout)
        except Exception as exc:  # noqa: BLE001 - unreachable / refused / unresolved
            self.error = "cannot connect to pod log port: %s" % (exc,)
            return self._connected_once
        self._sock = sock
        sock.settimeout(0.5)
        self._header_seen = False
        buf = b""
        try:
            while not self._stop.is_set():
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.decode("utf-8", "replace").rstrip("\r")
                    if line == "# busy":
                        self.error = ("pod log listener is busy: another "
                                      "reader holds it")
                        return True
                    self._ingest(line)
        finally:
            try:
                sock.close()
            except OSError:
                pass
            self._sock = None
        if not self._stop.is_set() and self._header_seen:
            self.error = "pod log connection closed"
        return self._connected_once

    def _ingest(self, line: str) -> None:
        """Record one line. A reconnect to the same boot replays the ring, so
        events already seen are skipped, and so are the gap markers that arrive
        before the first new event."""
        self._last_rx = time.monotonic()
        m = _HEADER_RE.match(line)
        if m:
            boot = m.group(1)
            note = None
            rebooted = self.boot is not None and boot != self.boot
            if rebooted:
                note = "# host: pod rebooted, boot %s -> %s" % (self.boot, boot)
                self._last_seq = -1
            self._skip_dropped = self._last_seq >= 0
            self.boot = boot
            if boot not in self.boots:
                self.boots.append(boot)
            self._connected_once = True
            self._header_seen = True
            self.error = None
            if note:
                self._store(None, note)
            self._store(None, line)
            return
        e = _EVENT_RE.match(line)
        if e:
            seq = int(e.group(1))
            if seq <= self._last_seq:
                return
            self._last_seq = seq
            self._skip_dropped = False
            self._store(seq, line)
            return
        d = _DROPPED_RE.match(line)
        if d:
            if self._skip_dropped:
                return
            self.dropped += int(d.group(1))
        self._store(None, line)

    def _store(self, seq, line: str) -> None:
        with self._lock:
            self._lines.append((seq, line))
        if self._file is not None:
            try:
                self._file.write(line + "\n")
            except (OSError, ValueError):
                self._file = None
        if self._on_line is not None:
            try:
                self._on_line(line)
            except Exception:  # noqa: BLE001 - a bad callback must not stop capture
                pass
