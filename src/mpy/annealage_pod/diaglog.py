# Debug event log: a RAM ring of text events plus a one-reader TCP stream.
#
# The SWD, flash and ops layers append short events (log()); a host that wants
# them connects to the log port and receives the backlog then the live stream.
# The ring survives reader disconnects, not a pod reset (the header's boot id
# changes). Nothing here blocks the operation being logged: sends are
# non-blocking, and if the reader falls behind the ring overwrites its oldest
# events and the stream carries a "# dropped N" marker.
#
# Wire format (UTF-8 text, newline terminated):
#   # annealage-pod-log v1 boot=<id> now_ms=<ticks_ms>     header, on connect
#   <seq> <ms> <tag> <k=v ...>                              one event
#   # dropped <N>                                           ring overran reader
#   # busy                                                  a reader is already attached
#   <seq> <ms> repeat n=<N>                                 N identical events collapsed
#
# A synchronous operation (flash_stream) holds the event loop, so serve() cannot
# run during it; such operations call drain() at their own loop boundaries.
# Follows the control/uart_bridge pattern: bind() from netboot.main() before the
# first mDNS advertise, then serve() as a task that never exits.

import socket
import sys
import time

try:
    import asyncio
except ImportError:  # CPython without asyncio is not a supported host
    asyncio = None

_N = 256
_MAX_LINES_PER_DRAIN = 32
_IDLE_POLL_MS = 100
_EAGAIN = 11

_ticks = getattr(time, "ticks_ms", None) or (lambda: int(time.monotonic() * 1000))

_ring = [None] * _N
_seq = 0            # seq of the next event
_last_body = None   # tag + fields of the last event, for repeat collapsing
_rep = 0            # identical events suppressed since _last_body was logged

_server_sock = None
_cli = None
_next = 0           # seq of the next event to send to _cli
_pend = b""         # bytes accepted from the ring but not yet sent


def _boot_id():
    try:
        import os
        return "".join("%02x" % b for b in os.urandom(4))
    except Exception:  # noqa: BLE001
        return "%08x" % (_ticks() & 0xFFFFFFFF)


BOOT = _boot_id()


def h(v):
    """Format an int as 0x%08x for an event field."""
    return "0x%08x" % (v & 0xFFFFFFFF)


def _flush_rep():
    global _rep
    if _rep:
        _append("repeat n=%d" % _rep)
        _rep = 0


def _append(body):
    global _seq
    _ring[_seq % _N] = "%d %d %s\n" % (_seq, _ticks(), body)
    _seq += 1


def log(tag, **fields):
    """Append one event. Identical consecutive events collapse into a single
    "repeat" event so a retry storm cannot flush the ring."""
    global _last_body, _rep
    if fields:
        body = tag + " " + " ".join("%s=%s" % (k, fields[k]) for k in fields)
    else:
        body = tag
    if body == _last_body:
        _rep += 1
        return
    _flush_rep()
    _last_body = body
    _append(body)


_TB_LINES = 10

def exc(tag, e):
    """Log exception e with its traceback (one `tb` event per line, at most
    _TB_LINES), so the log names the call site that raised."""
    log(tag, exc=repr(e).replace(" ", "_"))
    import io
    buf = io.StringIO()
    try:
        sys.print_exception(e, buf)
    except AttributeError:        # CPython
        import traceback
        traceback.print_exception(type(e), e, e.__traceback__, file=buf)
    for ln in buf.getvalue().strip().split("\n")[-_TB_LINES:]:
        log("tb", at=ln.strip().replace(" ", "_"))


def seq():
    """Seq the next event will get; events logged so far are [0, seq())."""
    return _seq


def tail(n=40):
    """Last n events as a list of lines (no newline), oldest first."""
    _flush_rep()              # make a pending repeat count visible
    first = max(0, _seq - _N, _seq - n)
    return [_ring[i % _N].rstrip("\n") for i in range(first, _seq)]


def since(mark):
    """Events with seq >= mark as a list of lines (no newline), oldest first."""
    _flush_rep()
    first = max(0, _seq - _N, mark)
    return [_ring[i % _N].rstrip("\n") for i in range(first, _seq)]


def clear():
    """Reset the ring and reader cursor (tests, and a fresh capture)."""
    global _seq, _last_body, _rep, _next, _pend
    for i in range(_N):
        _ring[i] = None
    _seq = 0
    _last_body = None
    _rep = 0
    _next = 0
    _pend = b""


def _close_cli():
    global _cli, _pend
    c, _cli, _pend = _cli, None, b""
    if c is not None:
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass


def drain():
    """Push pending events to the attached reader without blocking. Safe to
    call from any synchronous loop; a no-op with no reader."""
    global _next, _pend
    if _cli is None:
        return
    try:
        while True:
            if not _pend:
                _flush_rep()
                oldest = max(0, _seq - _N)
                if _next < oldest:
                    _pend = ("# dropped %d\n" % (oldest - _next)).encode()
                    _next = oldest
                lines = []
                while _next < _seq and len(lines) < _MAX_LINES_PER_DRAIN:
                    lines.append(_ring[_next % _N])
                    _next += 1
                if lines:
                    _pend += "".join(lines).encode()
            if not _pend:
                return
            try:
                n = _cli.send(_pend)
            except OSError as e:
                if e.args and e.args[0] == _EAGAIN:
                    return
                raise
            if n:
                _pend = _pend[n:]
            if _pend:
                return           # socket full; resume on the next drain
    except Exception:  # noqa: BLE001 - a dead reader must not affect the operation
        _close_cli()


def bind(port):
    """Bind the dual-stack log listener; return the port, or None on failure.
    The caller gates the mDNS log-port TXT key on the return value."""
    global _server_sock
    try:
        s = socket.socket(socket.AF_INET6)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("::", port))
        s.listen(2)
        s.setblocking(False)
        _server_sock = s
        return port
    except Exception as e:  # noqa: BLE001
        try:
            sys.print_exception(e)
        except Exception:  # noqa: BLE001
            pass
        _server_sock = None
        return None


def _attach(cli):
    global _cli, _next, _pend
    cli.setblocking(False)
    _cli = cli
    _next = max(0, _seq - _N)           # replay the whole retained backlog
    _pend = ("# annealage-pod-log v1 boot=%s now_ms=%d\n" % (BOOT, _ticks())).encode()
    drain()


def _reader_gone():
    # A closed reader shows as an empty recv; no data is expected from it. Any
    # error other than "nothing to read" (reset, not connected) also means the
    # reader is gone, so an idle pod does not keep a dead reader's slot.
    try:
        return _cli.recv(16) == b""
    except OSError as e:
        return not (e.args and e.args[0] == _EAGAIN)


async def serve(port):
    """Accept a reader, keep it fed, notice when it leaves. Never exits."""
    s = _server_sock
    if s is None:
        print("diaglog: no server socket - listener not started")
        return
    print("diaglog: log listener on port", port)
    while True:
        try:
            try:
                cli, _ = s.accept()
            except OSError:
                cli = None
            if cli is not None:
                if _cli is None:
                    _attach(cli)
                else:
                    try:
                        cli.send(b"# busy\n")
                    except Exception:  # noqa: BLE001
                        pass
                    cli.close()
            if _cli is not None:
                if _reader_gone():
                    _close_cli()
                else:
                    drain()
        except Exception as e:  # noqa: BLE001 - this task never exits
            try:
                sys.print_exception(e)
            except Exception:  # noqa: BLE001
                pass
        await asyncio.sleep_ms(_IDLE_POLL_MS)
