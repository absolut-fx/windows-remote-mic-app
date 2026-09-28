"""How a voice session is announced to the host application.

The RC003's own mic button (ATVV control opcode 0x08) and its AUDIO_STOP
(opcode 0x00) are the *decision* to start and stop a host voice session. That
decision is made by ``voice_controller.VoiceController``, which is pure and
knows nothing about I/O.

This module is the *transport* that carries the decision the last few inches to
the host. It exists because that transport is the defect: today it is a
synthetic ``ralt+f5`` keystroke, and the receiving side installs a low-level
keyboard hook that has to *recognise* the chord flag-for-flag. Neither side can
observe the other, and ``keybd_event`` returns ``void``, so a rejected chord
leaves no trace in either log. Measured 2026-09-18: 205 bridge sessions emitted
the chord and the host admitted 70 presses.

Two transports are defined:

``keyboard``
    Today's behaviour, byte-for-byte: synthesize the configured chord with
    ``win32_input``. It cannot report whether the host received anything,
    because the Win32 primitive underneath cannot either. **This is the
    default and it is unchanged.**

``ipc``
    The replacement. The bridge owns the mic key and tells the host directly
    over a local named pipe, so the host no longer has to recognise a synthetic
    chord - and, critically, so that "the host is not running" becomes an
    answerable question instead of silence.

The transport is selected by the ``voice_trigger`` config key.

**Scope of this module right now:** both transports are complete. ``ipc``
connects, shakes hands, and sends the frame protocol specified in
``docs/input-seam.md``; the host side is ``voicetyper/src/ipc.rs``.

One thing ``ipc`` still cannot prove, and it is worth being precise about: the
pipe does not acknowledge a ``MIC_DOWN``, so this module cannot report that the
host *acted* on a press - only that it received the bytes. That is still the
whole point of the seam. The old transport could not distinguish "the host
ignored the chord" from "the chord was never sent"; this one can, and the
answer is in the log as ``host_absent``, a handshake rejection, or a write that
returned.

Nothing in this module decides *whether* to fire. It carries a decision and
reports what happened to it.
"""

from __future__ import annotations

import ctypes
import json
import logging
import struct
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass
from enum import Enum
from typing import Sequence

from . import __version__ as _PACKAGE_VERSION
from . import voice_controller, win32_input

_logger = logging.getLogger(__name__)

#: Identifies this bridge to the host, so the host's log can say who connected
#: when it is not the build it was tested against.
BRIDGE_NAME = f"ovb_rc003/{_PACKAGE_VERSION}"


class VoiceTriggerKind(str, Enum):
    """The configured transport. Persisted in ``config.json``."""

    KEYBOARD = "keyboard"
    IPC = "ipc"


class TriggerOutcome(str, Enum):
    """What became of one trigger notification.

    ``DELIVERED`` is deliberately not called "succeeded". For the keyboard
    transport it means the chord was handed to the OS - which is all that
    transport can ever know, and is why the host-side miss was invisible for
    so long.
    """

    DELIVERED = "delivered"
    #: The host application is not listening. Only the ``ipc`` transport can
    #: report this; it is the whole reason the transport exists.
    HOST_ABSENT = "host_absent"
    #: No usable transport on this host at all (e.g. no Win32 input backend).
    UNAVAILABLE = "unavailable"
    #: The transport exists but the notification did not get through.
    FAILED = "failed"


@dataclass(frozen=True)
class TriggerResult:
    """The outcome of one notification, plus enough detail to log it."""

    outcome: TriggerOutcome
    backend: str
    detail: str = ""

    @property
    def delivered(self) -> bool:
        return self.outcome is TriggerOutcome.DELIVERED


class KeyboardTrigger:
    """Synthesize the configured chord, exactly as before this module existed.

    Failure handling is deliberately *not* improved here. ``Win32InputUnavailableError``
    is turned into :attr:`TriggerOutcome.UNAVAILABLE` because callers already
    treat it as a soft failure; every other exception is left to propagate, so
    the surrounding error handling is unchanged. This transport's inability to
    report a rejected chord is a property of ``keybd_event``, not something
    this class can fix.
    """

    #: This transport puts the chord itself on the wire, so a log line naming
    #: the tokens is a statement about what was sent. The other transport
    #: declares the opposite - see `IpcTrigger.delivers_tokens`.
    delivers_tokens = True

    #: Which transport this is, in ``config.json``'s own vocabulary. Declared
    #: by the transport rather than derived from its class name, so the app can
    #: log what it actually built - see ``app.RC003App.__init__``, which logs
    #: this beside the configured value precisely because the two can differ.
    kind = VoiceTriggerKind.KEYBOARD

    def __init__(self, sender: object | None = None) -> None:
        # Injectable for tests; ``None`` means the real Win32 transport.
        self._sender = sender

    def backend_name(self) -> str:
        return win32_input.voice_backend_name()

    def notify(
        self,
        action: voice_controller.VoiceHostAction,
        tokens: Sequence[str],
    ) -> TriggerResult:
        try:
            if self._sender is None:
                if action == voice_controller.VoiceHostAction.TAP:
                    win32_input.send_voice_key_combo_tap(tokens)
                elif action == voice_controller.VoiceHostAction.KEY_DOWN:
                    win32_input.send_voice_key_combo_down(tokens)
                else:
                    win32_input.send_voice_key_combo_up(tokens)
            else:
                self._sender(action, tokens)
        except win32_input.Win32InputUnavailableError:
            return TriggerResult(
                TriggerOutcome.UNAVAILABLE,
                win32_input.voice_backend_name(),
                "no usable voice input backend",
            )
        return TriggerResult(TriggerOutcome.DELIVERED, win32_input.voice_backend_name())

    def close(self) -> None:
        """Nothing to hang up: the chord transport holds no connection.

        Present so both transports have the same shape, so the app's cleanup
        path does not have to know which one it is holding.
        """


#: The pipe the host listens on. See ``docs/input-seam.md``.
PIPE_NAME = r"\\.\pipe\voicetyper-rc003"

#: How long to wait for the host's ``HELLO_ACK`` before giving up on it.
#:
#: This is not a performance knob - a local pipe answers in well under a
#: millisecond, so half a second is three orders of magnitude of headroom. It
#: is the bound on how long a *mic press* can stall if the host accepts the
#: connection and then says nothing, and the press is a button callback.
HANDSHAKE_TIMEOUT = 0.5

# ── The frame protocol (VC1) ────────────────────────────────────────────────
#
# Mirrors ``voicetyper/src/ipc.rs``; ``docs/input-seam.md`` is the spec. Every
# constant here has a twin on the Rust side, and the pair is checked against
# each other by ``tests/test_voice_trigger.py``'s host-contract tests - two
# languages cannot be trusted to stay in step by inspection.

PROTO_VERSION = 1
FRAME_MAGIC = 0x564D3143
HEADER_LEN = 12
MAX_PAYLOAD = 1 << 20

T_HELLO = 0x0001
T_HELLO_ACK = 0x0002
T_MIC_DOWN = 0x0010
T_MIC_UP = 0x0011
T_PING = 0x0020
T_PONG = 0x0021
T_BYE = 0x00F0


class FrameError(Exception):
    """The byte stream is not a VC1 frame this build understands."""


def encode_frame(kind: int, payload: bytes = b"") -> bytes:
    """One VC1 frame: a 12-byte little-endian header, then the payload."""

    if len(payload) > MAX_PAYLOAD:
        raise FrameError(
            f"payload of {len(payload)} bytes exceeds the {MAX_PAYLOAD} ceiling"
        )
    return (
        struct.pack("<IHHI", FRAME_MAGIC, PROTO_VERSION, kind, len(payload)) + payload
    )


def decode_frame(buf: bytes):
    """Return ``(kind, payload, consumed)``, or ``None`` if ``buf`` is short.

    Short is not an error - a pipe read can return part of a frame and the
    caller's job is then to read more. A *bad* frame is an error and the
    session cannot be resynchronised, which is the entire reason the header
    carries a magic number.
    """

    if len(buf) < HEADER_LEN:
        return None
    magic, version, kind, length = struct.unpack_from("<IHHI", buf, 0)
    if magic != FRAME_MAGIC:
        raise FrameError(f"bad magic 0x{magic:08X} (expected 0x{FRAME_MAGIC:08X})")
    if version != PROTO_VERSION:
        raise FrameError(
            f"the peer speaks protocol version {version}, this build speaks "
            f"{PROTO_VERSION}"
        )
    if length > MAX_PAYLOAD:
        raise FrameError(
            f"payload of {length} bytes exceeds the {MAX_PAYLOAD} ceiling"
        )
    if len(buf) < HEADER_LEN + length:
        return None
    return kind, buf[HEADER_LEN : HEADER_LEN + length], HEADER_LEN + length


#: Lazily-resolved kernel32, so importing this module off Windows never
#: touches ``ctypes.WinDLL`` (which has nothing to load there).
_kernel32 = None

_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_READ_CHUNK = 512
_POLL_INTERVAL = 0.002


def _kernel32_lib():
    """``kernel32`` with the pipe entry points declared.

    ``argtypes``/``restype`` are declared rather than left to ctypes' defaults
    because those default a 64-bit ``HANDLE`` to a 32-bit ``int``. This project
    has already paid for that mistake once: ``SetWindowsHookExW`` returned a
    truncated handle and the install failed with ``ERROR_MOD_NOT_FOUND``, which
    reads exactly like a permissions problem.
    """

    global _kernel32
    if _kernel32 is not None:
        return _kernel32
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    k.WaitNamedPipeW.restype = wintypes.BOOL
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
    for name in ("ReadFile", "WriteFile"):
        fn = getattr(k, name)
        fn.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        fn.restype = wintypes.BOOL
    k.PeekNamedPipe.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    k.PeekNamedPipe.restype = wintypes.BOOL
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle.restype = wintypes.BOOL
    _kernel32 = k
    return k


def _wait_named_pipe(pipe_name: str) -> bool:
    """Whether a server instance exists on ``pipe_name``, *without connecting*.

    ``WaitNamedPipeW(name, 0)`` asks "is anyone listening?" and returns
    immediately. It creates no connection, so it is idempotent and the server
    never sees it.

    The obvious alternative - ``open(pipe_name, "r+b")`` - is wrong, and wrong
    in a way that stays invisible until a real server is running. Opening a
    named pipe *connects* to it: the probe consumes the server's available
    instance, and until that server accepts and creates another, every later
    probe fails. Measured 2026-09-18 against a real ``CreateNamedPipe`` server:
    probe 1 ``True``, probes 2-6 ``OSError 22 (EINVAL)``, and the server saw
    each probe as a client connection - i.e. a presence check that both lied
    on the second call and polluted the host's accept loop.

    Returns ``False`` off Windows: there is no named-pipe host there to be
    present.

    A malformed name is not an error path - the call returns FALSE with
    ``ERROR_BAD_PATHNAME`` (161), the same answer as "absent". A server whose
    instances are all busy also answers FALSE (``ERROR_SEM_TIMEOUT``, 121);
    for a presence check that is the honest answer, since the host could not
    be reached at that moment either.
    """

    if sys.platform != "win32":
        return False
    return bool(_kernel32_lib().WaitNamedPipeW(pipe_name, 0))


class HostAbsent(Exception):
    """Nothing is listening on the pipe."""


class HandshakeFailed(Exception):
    """Something is listening but would not talk to this bridge."""


class _PipeClient:
    """A blocking named-pipe client for the host's listener.

    Blocking is deliberate rather than overlapped. The one call that could
    otherwise wait unboundedly is ``CreateFileW``, and the trigger only reaches
    it after ``WaitNamedPipeW`` has said an instance is free.

    A write does **not** return unconditionally, which is what this docstring
    claimed until 2026-09-20. The host normally reads continuously and its input
    buffer is 64 KiB while a control frame is a few dozen bytes, so a write
    returns at once in normal operation - but only *until* that buffer fills.
    Measured against a peer that holds the buffer and then reads nothing: 2666
    frames absorbed, then a 1478.6 ms block with 65543 of 65536 bytes
    outstanding, 5 runs of 5. ``send`` passes no overlapped structure and no
    timeout, so such a stall is unbounded.

    What keeps it unreachable is the call graph, not the transport: one
    ``notify`` call site, no loop in this module, ping frames defined but never
    sent, and the button in question excluded from auto-repeat by name - two
    frames per press, so ~1333 presses against a peer that never reads. That is
    a condition rather than a guarantee. Adding a heartbeat, retrying on
    failure, or restoring that auto-repeat entry would each make a full buffer
    reachable, and none of those changes would touch this file or fail a test.
    """

    def __init__(
        self, pipe_name: str = PIPE_NAME, timeout: float = HANDSHAKE_TIMEOUT
    ) -> None:
        self._pipe_name = pipe_name
        self._timeout = timeout
        self._handle = None
        self._buffered = b""

    @property
    def connected(self) -> bool:
        return self._handle is not None

    def connect(self) -> None:
        """Open the pipe. Raises ``OSError`` if the host is not there."""

        k = _kernel32_lib()
        handle = k.CreateFileW(
            self._pipe_name,
            _GENERIC_READ | _GENERIC_WRITE,
            0,  # no sharing: the host serves one client per instance
            None,
            _OPEN_EXISTING,
            0,
            None,
        )
        if not handle or handle == _INVALID_HANDLE_VALUE:
            raise ctypes.WinError(ctypes.get_last_error())
        self._handle = handle
        self._buffered = b""

    def send(self, kind: int, payload: bytes = b"") -> None:
        """Write one frame. Raises ``OSError`` if it could not be written."""

        if self._handle is None:
            raise OSError("the pipe is not connected")
        wire = encode_frame(kind, payload)
        buf = ctypes.create_string_buffer(wire, len(wire))
        written = wintypes.DWORD(0)
        if not _kernel32_lib().WriteFile(
            self._handle, buf, len(wire), ctypes.byref(written), None
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if written.value != len(wire):
            raise OSError(f"short write: {written.value} of {len(wire)} bytes")

    def _fill(self, want: int) -> None:
        """Buffer at least ``want`` bytes, giving up after ``self._timeout``.

        ``PeekNamedPipe`` first rather than a bare blocking ``ReadFile``, so a
        host that accepts the connection and then says nothing costs a bounded
        wait instead of a frozen mic button.
        """

        k = _kernel32_lib()
        buf = ctypes.create_string_buffer(_READ_CHUNK)
        deadline = time.monotonic() + self._timeout
        while len(self._buffered) < want:
            available = wintypes.DWORD(0)
            if not k.PeekNamedPipe(
                self._handle, None, 0, None, ctypes.byref(available), None
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            if available.value:
                got = wintypes.DWORD(0)
                if not k.ReadFile(
                    self._handle, buf, _READ_CHUNK, ctypes.byref(got), None
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
                if got.value == 0:
                    raise OSError("the host closed the pipe")
                self._buffered += buf.raw[: got.value]
                continue
            if time.monotonic() >= deadline:
                raise OSError(
                    f"the host sent nothing for {self._timeout}s while {want} "
                    f"bytes were expected"
                )
            time.sleep(_POLL_INTERVAL)

    def recv_frame(self):
        """Read one frame. Raises ``OSError`` on a dead pipe, ``FrameError`` on junk."""

        self._fill(HEADER_LEN)
        # Validate the header before trusting its length. A desynchronised
        # stream can claim a 1 MiB payload, and waiting for bytes that are
        # never coming would turn a framing error into a timeout - the wrong
        # diagnosis, logged with the wrong reason.
        if decode_frame(self._buffered) is None:
            length = struct.unpack_from("<IHHI", self._buffered, 0)[3]
            self._fill(HEADER_LEN + length)
        decoded = decode_frame(self._buffered)
        if decoded is None:
            raise FrameError("the host sent an incomplete frame")
        kind, payload, consumed = decoded
        self._buffered = self._buffered[consumed:]
        return kind, payload

    def handshake(self, bridge_name: str = BRIDGE_NAME) -> dict:
        """Say ``HELLO`` and read the host's ``HELLO_ACK``."""

        hello = json.dumps(
            {"bridge": bridge_name, "proto": PROTO_VERSION}
        ).encode("utf-8")
        self.send(T_HELLO, hello)
        kind, payload = self.recv_frame()
        if kind != T_HELLO_ACK:
            raise FrameError(
                f"expected HELLO_ACK (0x{T_HELLO_ACK:04X}), got 0x{kind:04X}"
            )
        try:
            ack = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise FrameError(f"the host's HELLO_ACK was not JSON: {exc}") from exc
        if not isinstance(ack, dict):
            raise FrameError("the host's HELLO_ACK was not a JSON object")
        return ack

    def close(self) -> None:
        handle, self._handle = self._handle, None
        self._buffered = b""
        if handle is not None:
            _kernel32_lib().CloseHandle(handle)


class IpcTrigger:
    """Announce the session to the host over a local named pipe.

    One connection is opened on the first press and held. Reconnecting per
    press would put a handshake on the mic button's critical path, and since
    the host serves a single instance at a time it would also race the host's
    own accept loop.

    It never falls back to injecting the chord. A silent fallback would
    recreate exactly the failure this transport removes - a keystroke fired
    into the void with nothing in the log to say so - so a host that is absent
    or mute is reported, not worked around.
    """

    #: The frame carries a *kind*, not a chord: the host resolves the configured
    #: hotkey itself and the payload holds only a sequence number, so ``notify``
    #: never reads its ``tokens``. Declared so the app's delivered-line can tell
    #: the truth about what left this process - see the mirror on
    #: ``KeyboardTrigger.delivers_tokens``.
    delivers_tokens = False

    #: See the mirror on ``KeyboardTrigger.kind``.
    kind = VoiceTriggerKind.IPC

    def __init__(
        self,
        pipe_name: str = PIPE_NAME,
        client_factory=None,
        timeout: float = HANDSHAKE_TIMEOUT,
    ) -> None:
        self._pipe_name = pipe_name
        self._timeout = timeout
        # Injectable so this transport's *policy* - never fall back, never
        # claim a delivery it did not perform, keep the session state honest
        # across a reconnect - can be tested without standing up a real pipe
        # server. The OS calls themselves are exercised for real by the
        # Windows-only tests in tests/test_voice_trigger.py.
        self._factory = client_factory if client_factory is not None else _PipeClient
        self._client = None
        #: Whether the host is believed to be *recording* - not merely whether
        #: this side pressed something. It is what makes the toggle-mode tap
        #: sequence legible and what makes a reconnect safe.
        self._pressed = False
        self._seq = 0

    def backend_name(self) -> str:
        return "ipc"

    def host_present(self) -> bool:
        """Whether the host is reachable.

        A live connection answers this better than a probe can: the host serves
        one instance at a time, so ``WaitNamedPipeW`` reports "absent" for the
        instance *we* are holding. Asking the OS while connected would say the
        host had gone at the exact moment we were talking to it.
        """

        if self._client is not None:
            return True
        return _wait_named_pipe(self._pipe_name)

    def notify(
        self,
        action: voice_controller.VoiceHostAction,
        tokens: Sequence[str],
    ) -> TriggerResult:
        kind = self._frame_for(action)
        try:
            client = self._ensure_client()
        except HostAbsent as exc:
            return TriggerResult(TriggerOutcome.HOST_ABSENT, "ipc", str(exc))
        except HandshakeFailed as exc:
            return TriggerResult(TriggerOutcome.FAILED, "ipc", str(exc))

        self._seq += 1
        payload = json.dumps({"seq": self._seq}).encode("utf-8")
        try:
            client.send(kind, payload)
        except OSError as exc:
            # Drop the connection so the next press reconnects.
            #
            # `_pressed` is left exactly as it is, and that is the whole rule:
            # it is only ever *raised* by a write that succeeded, so a failed
            # MIC_DOWN leaves it False - the host never saw the press, and
            # there is nothing to settle - while a failed MIC_UP leaves it
            # True, because the host is still recording and the reconnect has
            # to release it. A missing release is a stuck microphone; a
            # redundant one is nothing.
            self._client = None
            client.close()
            return TriggerResult(
                TriggerOutcome.FAILED, "ipc", f"pipe write failed: {exc}"
            )

        self._pressed = kind == T_MIC_DOWN
        return TriggerResult(TriggerOutcome.DELIVERED, "ipc", f"seq={self._seq}")

    def close(self) -> None:
        """Say ``BYE`` and hang up. Idempotent.

        Called from the app's cleanup path so the host learns the bridge is
        leaving rather than having to infer it from a broken pipe: it logs the
        reason and ends the session at once instead of waiting for EOF.
        """

        client, self._client = self._client, None
        self._pressed = False
        if client is None:
            return
        try:
            client.send(
                T_BYE, json.dumps({"reason": "bridge shutting down"}).encode("utf-8")
            )
        except OSError:
            # Best effort by definition - we are leaving either way, and the
            # host releases an open session when the pipe breaks.
            pass
        client.close()

    def _frame_for(self, action: voice_controller.VoiceHostAction) -> int:
        """Which frame carries this action.

        HOLD mode is one-to-one: a key-down opens the session and a key-up
        closes it. TOGGLE mode emits the *same* action - a tap - both to start
        and to stop, so the action alone cannot say which end of the session
        this is; the open/closed state does. That mapping is right for both
        modes because the device drives the session either way - the press
        starts the stream and AUDIO_STOP ends it - and only the *chord* differs
        between the modes.
        """

        if action == voice_controller.VoiceHostAction.KEY_DOWN:
            return T_MIC_DOWN
        if action == voice_controller.VoiceHostAction.KEY_UP:
            return T_MIC_UP
        return T_MIC_UP if self._pressed else T_MIC_DOWN

    def _ensure_client(self) -> _PipeClient:
        """The live connection, connecting and handshaking if there is none.

        Raises :class:`HostAbsent` when nothing is listening and
        :class:`HandshakeFailed` when something is listening but will not talk
        to us. The two are kept apart because they call for different actions:
        the first is normal (the user has not started the host), the second is
        a version or configuration problem worth a log line.
        """

        if self._client is not None:
            return self._client
        if not _wait_named_pipe(self._pipe_name):
            raise HostAbsent("no listener on " + self._pipe_name)

        client = self._factory(self._pipe_name, self._timeout)
        try:
            client.connect()
            ack = client.handshake()
        except (OSError, FrameError) as exc:
            client.close()
            raise HandshakeFailed(f"the host did not complete the handshake: {exc}") from exc
        if not ack.get("accepted"):
            reason = ack.get("reason", "unspecified")
            client.close()
            raise HandshakeFailed(f"the host rejected this bridge (reason: {reason})")

        self._client = client
        if self._pressed:
            # A connection arriving while a session is still marked open means
            # the previous one died mid-session. The host releases the mic on
            # its own when the pipe breaks, so this is belt-and-braces - but it
            # is one small frame, it is idempotent, and it means this side never
            # carries a phantom open session into a new connection.
            try:
                self._seq += 1
                client.send(
                    T_MIC_UP, json.dumps({"seq": self._seq}).encode("utf-8")
                )
            except OSError as exc:
                self._client = None
                client.close()
                raise HandshakeFailed(
                    f"the host dropped the pipe while closing an interrupted "
                    f"session: {exc}"
                ) from exc
            self._pressed = False
            _logger.info(
                "voice trigger ipc: closed a session the host had already dropped"
            )
        return client


def build_trigger(kind: str | VoiceTriggerKind) -> KeyboardTrigger | IpcTrigger:
    """Construct the configured transport.

    An unrecognised value yields the keyboard transport: an unknown transport
    must not silently disable the mic key. ``config._normalize_voice_trigger``
    repairs the persisted value, so this is a second line of defence for a
    caller that bypassed config loading.
    """

    try:
        resolved = VoiceTriggerKind(kind)
    except ValueError:
        resolved = VoiceTriggerKind.KEYBOARD
    if resolved is VoiceTriggerKind.IPC:
        return IpcTrigger()
    return KeyboardTrigger()
