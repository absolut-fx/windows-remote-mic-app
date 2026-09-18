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

**Scope of this module right now:** the ``ipc`` transport probes for the host
and reports absence, but does not yet speak the protocol. The framing and the
message set are specified in ``docs/input-seam.md`` and land with the host-side
listener; shipping untested framing against a server that does not exist yet
would be an unverifiable claim. What ``ipc`` buys today is the diagnosis: the
bridge log says whether the host is reachable, which it has never been able to
say before.

Nothing in this module decides *whether* to fire. It carries a decision and
reports what happened to it.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from dataclasses import dataclass
from enum import Enum
from typing import Sequence

from . import voice_controller, win32_input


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


#: The pipe the host listens on. See ``docs/input-seam.md``.
PIPE_NAME = r"\\.\pipe\voicetyper-rc003"

#: Lazily-resolved kernel32, so importing this module off Windows never
#: touches ``ctypes.WinDLL`` (which has nothing to load there).
_kernel32 = None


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

    global _kernel32
    if sys.platform != "win32":
        return False
    if _kernel32 is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
        kernel32.WaitNamedPipeW.restype = wintypes.BOOL
        _kernel32 = kernel32
    return bool(_kernel32.WaitNamedPipeW(pipe_name, 0))


class IpcTrigger:
    """Announce the session to the host over a local named pipe.

    Today this probes for the host and reports :attr:`TriggerOutcome.HOST_ABSENT`
    when nothing is listening. It never falls back to injecting the chord: a
    silent fallback would recreate exactly the failure this transport removes -
    a keystroke fired into the void with nothing in the log to say so.
    """

    def __init__(self, pipe_name: str = PIPE_NAME, host_probe=None) -> None:
        self._pipe_name = pipe_name
        # Injectable so this transport's *policy* - never fall back, never
        # claim a delivery it did not perform - can be tested without standing
        # up a real pipe server. The OS call itself is exercised for real by
        # the Windows-only test in tests/test_voice_trigger.py.
        self._host_probe = host_probe if host_probe is not None else _wait_named_pipe

    def backend_name(self) -> str:
        return "ipc"

    def host_present(self) -> bool:
        """Whether a server is listening on the pipe.

        A query, not a connection - see :func:`_wait_named_pipe` for why the
        distinction is load-bearing.
        """

        return bool(self._host_probe(self._pipe_name))

    def notify(
        self,
        action: voice_controller.VoiceHostAction,
        tokens: Sequence[str],
    ) -> TriggerResult:
        if not self.host_present():
            return TriggerResult(
                TriggerOutcome.HOST_ABSENT,
                "ipc",
                "no listener on " + self._pipe_name,
            )
        # The host is there, but the framing is not written yet - see this
        # module's docstring. Reporting FAILED rather than DELIVERED keeps the
        # log honest: nothing was actually delivered.
        return TriggerResult(
            TriggerOutcome.FAILED,
            "ipc",
            "host present but the pipe protocol is not implemented yet",
        )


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
