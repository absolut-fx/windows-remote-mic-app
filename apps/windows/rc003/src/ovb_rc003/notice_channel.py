"""A one-way notice channel: bridge process -> settings window.

## Why this exists

``docs/hook-architecture-recommendation.md`` step 4 says the bridge must *say* when
the host is absent - "tray notification + log, instead of firing keys into the
void" - because the transport it replaces could not report a dropped keystroke at
all. The log half is ``app.py``'s outcome-transition line. The balloon half is
``tray_icon.TrayController.notify``.

Those two live in **different processes**, and this module is the wire between
them:

* ``app.py`` (the bridge) detects ``host_absent`` on the Raw Input thread and
  imports **no Qt at all**.
* ``qt_settings_app`` owns the tray and is the bridge's **parent** - it spawned it
  via ``bridge_launcher.launch_bridge``, which passes nothing but ``creationflags``,
  so no channel existed.

## Why not the obvious shortcuts

**Not a poll.** The settings window could ask ``WaitNamedPipeW`` for itself, and
that would be wrong: while connected, the *bridge* holds the host's single pipe
instance, and ``WaitNamedPipeW(name, 0)`` answers False for a **busy** pipe as well
as an absent one. The settings window would therefore announce "host absent" at the
exact moment the bridge was connected and working - the false-absence case
``voice_trigger.IpcTrigger.host_present``'s own docstring warns about. The notice
has to come from the process that knows its own connection state.

**Not the child's stdout.** ``stdout=PIPE`` would mix a machine protocol into human
log output, and the parent would have to drain it continuously or the child blocks
on a full pipe - the 64 KiB cliff measured in ``docs/probe_write_backpressure.py``,
with no timeout on the write.

So: a dedicated one-way pipe, the settings window serving and the bridge dialling.

## Shape, and why

Measured 2026-09-19 (``docs/probe_notice_channel.py``): a plain
``CreateFileW``/``WriteFile`` client reaches a Qt ``QLocalServer``, 49 bytes intact,
in **0.16 ms**, and a dial to an absent server fails with ``ERROR_FILE_NOT_FOUND``
(2) in **0.04 ms** rather than blocking. So the server side is Qt with no extra
thread, and the client side is ctypes with no Qt - which is what lets the bridge
process import this module without dragging Qt in.

**Correction, 2026-09-19 - those two figures measure the connect, not the send.**
Instrumenting the calls separately against a server that was *listening but not
turning its event loop* gives a different picture: ``CreateFileW`` returns in
**0.1 ms**, and then ``WriteFile`` **blocks** - still blocked after 2 s, completing
only when the loop turns. ``WaitNamedPipeW(name, 0)`` answers True in that state, so
it is not a usable non-blocking guard. The earlier 0.16 ms was measured against a
receiver that had *already* accepted, i.e. the happy case.

This mattered because :func:`send_notice` is called from the Raw Input thread: a
settings window with a busy event loop would stall the mic key for as long as it
stayed busy. **Fixed the same day** - the client now opens with
``FILE_FLAG_OVERLAPPED`` and waits at most :data:`SEND_TIMEOUT_MS`, so the worst
case is bounded by this side rather than by the receiver's loop. The claim below
that the sender "never waits meaningfully" was true only while the receiver's loop
was free; it is now true unconditionally, but for a different reason.

**The Qt import is lazy on purpose** (the same reason ``tray_icon`` defers
``QtWidgets``): the bridge imports this module, and a module-level
``import PySide6.QtNetwork`` would put Qt in a process that must not have it.
``tests/test_notice_channel.py`` pins that with a subprocess check.

## Protocol

Newline-delimited JSON, one object per connection, UTF-8. Deliberately tiny:

    {"kind": "host_absent", "detail": "no listener on \\\\.\\pipe\\voicetyper-rc003"}

Unknown keys are ignored and an unparseable line is dropped with a log line, so a
future sender cannot break an older receiver by adding a field. The reader buffers
across reads - a byte-mode pipe read returns whatever is available, not what you
asked for, which is the trap that cost three runs in ``probe_trigger_frames.py``.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import sys
import time
from ctypes import wintypes
from typing import Callable, Optional

logger = logging.getLogger(__name__)

#: Wire limit. A notice is a short sentence; anything larger is a bug upstream, and
#: refusing it here keeps a malformed sender from growing the receiver's buffer.
MAX_NOTICE_BYTES = 4096

#: How long :func:`send_notice` will wait for a receiver to take the bytes.
#:
#: This is the bound the function did not have, and the reason the write is
#: overlapped. The healthy case is sub-millisecond (measured 0.1 ms connect plus an
#: immediate write against a receiver whose loop is turning), so this is ~2500x
#: headroom; the case it caps is a receiver whose event loop is busy, where a
#: synchronous ``WriteFile`` was measured still blocked past 2 s.
#:
#: Generous rather than tight on purpose. The only caller posts on a *transition*
#: to ``host_absent`` (``app.py``, guarded by ``_voice_trigger_last_outcome``) -
#: a moment when the mic key has already failed to do anything. A stall here cannot
#: delay a working action, only the balloon explaining why nothing happened.
SEND_TIMEOUT_MS = 250

_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
#: Same numeric value as ``_GENERIC_WRITE`` and deliberately a separate name: one is
#: a desired-access bit and the other a creation flag, and they only coincide here.
_FILE_FLAG_OVERLAPPED = 0x40000000
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_ERROR_IO_INCOMPLETE = 996
_ERROR_IO_PENDING = 997

#: Notice kinds. A string enum would be nicer, but the wire is JSON and the point
#: of the channel is that it stays trivially debuggable with a text editor.
KIND_HOST_ABSENT = "host_absent"

_kernel32 = None

#: The most recent payload buffer, held for the life of the process.
#:
#: An overlapped write that times out is *cancelled*, not necessarily *finished* -
#: the driver may still be reading the buffer when this side gives up on it, so
#: freeing it at the end of the call would be a use-after-free. One 4 KiB buffer
#: that is never released is the cheapest correct answer, and notices are rare and
#: short.
_last_buffer = None


class _OVERLAPPED(ctypes.Structure):
    """``OVERLAPPED``. ``Internal``/``InternalHigh`` are the status words
    ``GetOverlappedResult`` reads, so they are pointer-sized rather than DWORDs."""

    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


def _kernel32_lib():
    """The Win32 calls, bound once. Returns None off Windows."""

    global _kernel32
    if sys.platform != "win32":
        return None
    if _kernel32 is not None:
        return _kernel32
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k.CreateFileW.restype = wintypes.HANDLE
    k.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(_OVERLAPPED),
    ]
    k.WriteFile.restype = wintypes.BOOL
    k.GetOverlappedResult.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_OVERLAPPED),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
    ]
    k.GetOverlappedResult.restype = wintypes.BOOL
    k.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED)]
    k.CancelIoEx.restype = wintypes.BOOL
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle.restype = wintypes.BOOL
    _kernel32 = k
    return k


def default_pipe_name() -> str:
    """The pipe name both sides compute independently.

    Derived from the user name so two accounts on one machine do not share a
    channel - Windows named pipes are machine-global, and a shared name would let
    one user's bridge post a balloon into another user's tray. Computed rather than
    passed so a bridge started *by hand* still reaches a settings window that is
    already running, which passing it via the launcher's environment would not
    allow.

    ``OVB_RC003_NOTICE_PIPE`` overrides it, which exists for tests and for a future
    multi-instance story rather than for normal operation.
    """

    override = os.environ.get("OVB_RC003_NOTICE_PIPE")
    if override:
        return override
    user = os.environ.get("USERNAME") or os.environ.get("USER") or "default"
    safe = "".join(ch for ch in user if ch.isalnum() or ch in "-_") or "default"
    return f"ovb-rc003-notice-{safe}"


def encode_notice(kind: str, detail: str = "") -> bytes:
    """One newline-terminated JSON object. Shared so the two sides cannot drift."""

    return (
        json.dumps({"kind": str(kind), "detail": str(detail)}, ensure_ascii=False)
        + "\n"
    ).encode("utf-8")


def decode_notice(raw: bytes) -> Optional[dict]:
    """Parse one line. ``None`` for anything malformed, never an exception.

    Forgiving on purpose: a notice channel that can take down its receiver on a
    bad line is worse than one that drops the line and says so.
    """

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict) or "kind" not in parsed:
        return None
    return parsed


def _await_overlapped(k, handle, ov, expected: int) -> bool:
    """Wait at most :data:`SEND_TIMEOUT_MS` for a pending write to land.

    Polls rather than blocking on an event: an event handle would have to be
    created, carried and closed for a call that reaches this path only when the
    receiver is already misbehaving, and ``GetOverlappedResult(bWait=False)``
    answers the same question by reading the OVERLAPPED's own status word.

    On timeout the I/O is cancelled and deliberately *not* waited for afterwards.
    The caller is the Raw Input thread, and the whole point of this function is
    that it does not get to stall it.
    """

    deadline = time.monotonic() + SEND_TIMEOUT_MS / 1000.0
    got = wintypes.DWORD(0)
    while time.monotonic() < deadline:
        if k.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(got), False):
            return got.value == expected
        if ctypes.get_last_error() != _ERROR_IO_INCOMPLETE:
            return False
        time.sleep(0.001)
    k.CancelIoEx(handle, ctypes.byref(ov))
    logger.debug(
        "notice not delivered within %d ms - the receiver's event loop is busy",
        SEND_TIMEOUT_MS,
    )
    return False


def send_notice(
    kind: str, detail: str = "", *, pipe_name: Optional[str] = None
) -> bool:
    """Post one notice. Best-effort: never raises, and never waits meaningfully.

    Returns True only if the bytes were written. False means "no settings window is
    listening", which is an ordinary condition - the bridge can outlive the window,
    and a notice is a convenience while the log line is the durable record.

    **Called from the Raw Input thread**, so the budget matters - but the budget is
    not what the module docstring first claimed. Measured 2026-09-19, per call:

    * an **absent** server: 0.04 ms (``CreateFileW`` fails at once);
    * a listening server whose **event loop is turning**: connect 0.1 ms + write
      completes immediately;
    * a listening server whose **event loop is busy**: ``CreateFileW`` still 0.1 ms,
      then ``WriteFile`` **blocks until the loop turns** - measured past 2 s.

    So there is no bound of this function's own, and the third case is the one that
    matters, because a stall here stalls the mic key. ``WaitNamedPipeW(name, 0)`` is
    **not** a guard: it answers True in exactly that state.

    Fixed the same day: the handle is opened with ``FILE_FLAG_OVERLAPPED`` and the
    write is waited on for at most :data:`SEND_TIMEOUT_MS`, so the worst case is
    bounded by this side rather than by the receiver's event loop. A timeout means
    "not delivered" - the log line is the durable record, so a dropped notice costs
    nothing.

    There is deliberately still no retry, no queue and no thread here - all three
    would add a way for the mic key to stall, and the thing being reported is already
    a failure to act. The overlapped write is the exception that proves it: it
    *bounds* the wait rather than adding one.
    """

    if sys.platform != "win32":
        return False
    k = _kernel32_lib()
    if k is None:
        return False
    name = pipe_name or default_pipe_name()
    payload = encode_notice(kind, detail)
    if len(payload) > MAX_NOTICE_BYTES:
        logger.debug("notice too large, dropped: %d bytes", len(payload))
        return False

    global _last_buffer
    try:
        handle = k.CreateFileW(
            rf"\\.\pipe\{name}",
            _GENERIC_WRITE,
            0,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_OVERLAPPED,
            None,
        )
        if not handle or handle == _INVALID_HANDLE_VALUE:
            return False
        try:
            buf = ctypes.create_string_buffer(payload, len(payload))
            # Held past this call on purpose - see _last_buffer.
            _last_buffer = buf
            wrote = wintypes.DWORD(0)
            ov = _OVERLAPPED()
            # Cleared first, so "WriteFile returned false" can be told apart from
            # "it is merely pending" by the error alone.
            ctypes.set_last_error(0)
            if k.WriteFile(
                handle, buf, len(payload), ctypes.byref(wrote), ctypes.byref(ov)
            ):
                # Completed inline: the common case, and the only one the happy
                # path ever takes.
                return wrote.value == len(payload)
            if ctypes.get_last_error() != _ERROR_IO_PENDING:
                return False
            return _await_overlapped(k, handle, ov, len(payload))
        finally:
            k.CloseHandle(handle)
    except OSError as exc:
        # A dial failure is not an error worth a warning: it is the normal case
        # whenever the settings window is not running.
        logger.debug("notice not delivered: %s", exc)
        return False


class NoticeServer:
    """Serves the notice pipe and hands each notice to a callback.

    Qt-side only, and the Qt import is inside :meth:`start` so that importing this
    module never pulls Qt into the bridge process.

    The callback runs on the Qt main thread - ``QLocalServer`` is event-loop
    driven - which is exactly what ``TrayController.notify`` needs.
    """

    def __init__(
        self,
        on_notice: Callable[[str, str], None],
        *,
        pipe_name: Optional[str] = None,
    ) -> None:
        self._on_notice = on_notice
        self._pipe_name = pipe_name or default_pipe_name()
        self._server = None
        self._sockets: list = []
        self._buffers: dict = {}

    @property
    def pipe_name(self) -> str:
        return self._pipe_name

    def start(self) -> bool:
        """Begin serving. False only if the name genuinely cannot be served.

        **Corrected 2026-09-19: on Windows a second server on the same name
        succeeds.** ``QLocalServer.removeServer`` is a no-op there (the pipe
        disappears when the last handle closes) and ``CreateNamedPipeW`` happily
        creates additional instances of an existing name - so two settings
        windows both end up "listening", and a client's connect lands on
        whichever instance is free. That is not a failure mode worth fighting:
        both windows own a tray, both would show the balloon, and one notice
        reaching one of them is the whole contract. It does mean ``start()``
        returning True says "this process is serving", not "this process is the
        only one serving".

        The one case that does return False is a name the OS refuses - an
        over-long or malformed one - and it logs at debug rather than warning,
        because a notice channel is a convenience.
        """

        from PySide6.QtNetwork import QLocalServer  # noqa: PLC0415 - see module docstring

        if self._server is not None:
            return True
        server = QLocalServer()
        # Clear a pipe left behind by a crashed instance. A no-op on some Qt
        # versions, which is fine - listen() failing is handled below.
        QLocalServer.removeServer(self._pipe_name)
        if not server.listen(self._pipe_name):
            logger.debug(
                "notice channel not served (%s): %s",
                self._pipe_name,
                server.errorString(),
            )
            return False
        server.newConnection.connect(self._on_new_connection)
        self._server = server
        return True

    def stop(self) -> None:
        """Stop serving and drop every connection. Idempotent."""

        for sock in self._sockets:
            try:
                sock.close()
            except Exception:  # noqa: BLE001 - teardown must not raise
                pass
        self._sockets.clear()
        self._buffers.clear()
        if self._server is not None:
            try:
                self._server.close()
            except Exception:  # noqa: BLE001
                pass
            self._server = None

    def _on_new_connection(self) -> None:
        sock = self._server.nextPendingConnection()
        if sock is None:
            return
        self._sockets.append(sock)
        self._buffers[sock] = b""
        sock.readyRead.connect(lambda: self._on_ready_read(sock))
        sock.disconnected.connect(lambda: self._forget(sock))

    def _forget(self, sock) -> None:
        self._buffers.pop(sock, None)
        try:
            self._sockets.remove(sock)
        except ValueError:
            pass
        sock.deleteLater()

    def _on_ready_read(self, sock) -> None:
        """Buffer across reads, then dispatch whole lines.

        A byte-mode pipe read returns whatever is available, not what you asked
        for, so a notice split across two reads is the *normal* case rather than a
        corner - carrying the remainder on the socket is what makes it not lose
        frames silently.
        """

        chunk = bytes(sock.readAll().data())
        if not chunk:
            return
        buf = self._buffers.get(sock, b"") + chunk
        if len(buf) > MAX_NOTICE_BYTES:
            logger.debug("notice channel: oversized line, dropping the buffer")
            self._buffers[sock] = b""
            return
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if not line.strip():
                continue
            notice = decode_notice(line)
            if notice is None:
                logger.debug("notice channel: unparseable line dropped")
                continue
            try:
                self._on_notice(str(notice["kind"]), str(notice.get("detail", "")))
            except Exception:  # noqa: BLE001 - a notice must never break the server
                logger.exception("notice channel: handler raised")
        self._buffers[sock] = buf


__all__ = [
    "KIND_HOST_ABSENT",
    "MAX_NOTICE_BYTES",
    "NoticeServer",
    "decode_notice",
    "default_pipe_name",
    "encode_notice",
    "send_notice",
]
