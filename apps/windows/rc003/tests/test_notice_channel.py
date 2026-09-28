"""Tests for the child->parent notice channel
(src/ovb_rc003/notice_channel.py).

The channel carries exactly one thing today: "the host is not listening",
detected by the bridge process and shown as a tray balloon by the settings
window. Two properties make the design work, and both are tested here rather
than asserted in a docstring:

  * **The bridge process must not import Qt.** ``app.py`` imports this module
    and runs on the Raw Input thread; ``qt_settings_app`` owns the tray. If
    the sender side ever pulled Qt in, the split stops being a split. Pinned
    with a subprocess check *and* a positive control that the same check
    reports Qt when a Qt-importing module is loaded - a detector that cannot
    fail proves nothing.
  * **The dial has to be cheap.** A notice is posted from the Raw Input
    thread, so a connect that blocks would stall the mic key. Measured, not
    assumed.

Plus the receiving side's framing, over a real ``QLocalServer``: byte-mode
pipe reads return *all available bytes*, not the requested count, so both
coalesced lines and a line split across reads have to come out right.

Runs under offscreen QPA via ``QT_QPA_PLATFORM=offscreen``.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import unittest
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import List, Sequence
from unittest import mock

from ovb_rc003 import notice_channel, settings_ui

from . import qt_app

_OFFSCREEN = {"QT_QPA_PLATFORM": "offscreen"}

#: The package root (``src``), so the subprocess checks below import the same
#: source tree this test module did rather than an installed copy.
_SRC_DIR = Path(__file__).resolve().parent.parent / "src"


def _unique_pipe() -> str:
    """A pipe name no other test, and no live app, can be holding."""

    return f"ovb-rc003-notice-test-{uuid.uuid4().hex[:12]}"


def _raw_write(
    pipe_name: str, chunks: Sequence[bytes], gap_seconds: float = 0.0
) -> bool:
    """Write raw bytes to the notice pipe, one ``WriteFile`` per chunk.

    Deliberately bypasses ``send_notice``: that only ever writes one
    well-formed line per call, and the point of these tests is the *receiving*
    side's framing. Also the only way to produce a line with no terminator, or
    two lines in one write.

    One connection for all the chunks, with an optional pause between them -
    the buffering under test is **per connection**, so a split written on two
    connections is a different (and correctly non-buffered) case.
    """

    k = notice_channel._kernel32_lib()
    if k is None:
        return False
    handle = k.CreateFileW(
        rf"\\.\pipe\{pipe_name}", 0x40000000, 0, None, 3, 0, None
    )
    if not handle or handle == notice_channel._INVALID_HANDLE_VALUE:
        return False
    try:
        for index, chunk in enumerate(chunks):
            buf = ctypes.create_string_buffer(chunk, len(chunk))
            wrote = wintypes.DWORD(0)
            if not k.WriteFile(handle, buf, len(chunk), ctypes.byref(wrote), None):
                return False
            if gap_seconds and index < len(chunks) - 1:
                time.sleep(gap_seconds)
        return True
    finally:
        k.CloseHandle(handle)


class _Recorder:
    """Collects ``(kind, detail)`` pairs from a server."""

    def __init__(self) -> None:
        self.notices: List[tuple] = []

    def __call__(self, kind: str, detail: str) -> None:
        self.notices.append((kind, detail))

    @property
    def kinds(self) -> List[str]:
        return [kind for kind, _detail in self.notices]


class _FakeKernel32:
    """A recording stand-in for the bound Win32 calls.

    Exists to answer a question the real calls cannot: *was a dial even
    attempted?* The oversized-payload guard is only a guard if it refuses
    before calling ``CreateFileW``.
    """

    def __init__(self) -> None:
        self.created: List[str] = []
        self.written: List[bytes] = []
        self.closed = 0
        self._next = 1000

    def CreateFileW(  # noqa: N802 - mirrors the Win32 name
        self, name, _access, _share, _sa, _disposition, _flags, _template
    ):
        self.created.append(name)
        self._next += 1
        return self._next

    def WriteFile(self, _handle, buf, size, written, _overlapped):  # noqa: N802
        self.written.append(ctypes.string_at(buf, size))
        ctypes.cast(written, ctypes.POINTER(wintypes.DWORD)).contents.value = size
        return True

    def CloseHandle(self, _handle):  # noqa: N802
        self.closed += 1
        return True


class WireFormatTests(unittest.TestCase):
    """``encode_notice`` / ``decode_notice``: the whole protocol."""

    def test_a_notice_round_trips(self) -> None:
        payload = notice_channel.encode_notice("host_absent", "no listener")
        self.assertTrue(payload.endswith(b"\n"), "a notice must be line-delimited")
        self.assertEqual(
            notice_channel.decode_notice(payload.rstrip(b"\n")),
            {"kind": "host_absent", "detail": "no listener"},
        )

    def test_non_string_arguments_are_coerced_not_raised(self) -> None:
        payload = notice_channel.encode_notice(None, 42)  # type: ignore[arg-type]
        self.assertEqual(
            notice_channel.decode_notice(payload.rstrip(b"\n")),
            {"kind": "None", "detail": "42"},
        )

    def test_a_non_ascii_detail_survives(self) -> None:
        payload = notice_channel.encode_notice("host_absent", "主机未监听")
        self.assertEqual(
            notice_channel.decode_notice(payload.rstrip(b"\n"))["detail"],
            "主机未监听",
        )

    def test_malformed_input_returns_none_and_never_raises(self) -> None:
        """A notice channel that can be crashed by a bad line is worse than
        one that drops the line - the receiver is the settings window."""

        hostile = [
            b"",
            b"   ",
            b"{",
            b"not json at all",
            b"\xff\xfe\x00",
            b'"a bare string"',
            b"[1, 2, 3]",
            b"5",
            b"null",
            b"{}",  # a dict, but with no "kind"
            b'{"detail": "no kind here"}',
        ]
        for raw in hostile:
            with self.subTest(raw=raw):
                self.assertIsNone(notice_channel.decode_notice(raw))

    def test_an_unknown_key_is_ignored_not_rejected(self) -> None:
        """Forward compatibility, on purpose: a newer bridge may add a field
        without breaking an older settings window."""

        parsed = notice_channel.decode_notice(
            json.dumps({"kind": "host_absent", "detail": "", "extra": 1}).encode()
        )
        self.assertEqual(parsed["kind"], "host_absent")


class DefaultPipeNameTests(unittest.TestCase):
    def test_the_environment_override_wins(self) -> None:
        with mock.patch.dict(
            os.environ, {"OVB_RC003_NOTICE_PIPE": "some-other-pipe"}, clear=False
        ):
            self.assertEqual(notice_channel.default_pipe_name(), "some-other-pipe")

    def test_the_name_is_per_user_and_cannot_escape_the_pipe_namespace(self) -> None:
        """Windows named pipes are machine-global, so the name carries the
        user - and a user name is not allowed to contain a separator that
        would move the pipe somewhere else."""

        with mock.patch.dict(
            os.environ,
            {"USERNAME": r"..\..\evil user/name", "OVB_RC003_NOTICE_PIPE": ""},
            clear=False,
        ):
            name = notice_channel.default_pipe_name()
        self.assertNotIn("\\", name)
        self.assertNotIn("/", name)
        self.assertNotIn(" ", name)
        self.assertNotIn("..", name)
        self.assertTrue(name.startswith("ovb-rc003-notice-"))

    def test_an_empty_user_name_still_yields_a_usable_name(self) -> None:
        with mock.patch.dict(
            os.environ, {"USERNAME": "", "USER": "", "OVB_RC003_NOTICE_PIPE": ""},
            clear=False,
        ):
            self.assertEqual(
                notice_channel.default_pipe_name(), "ovb-rc003-notice-default"
            )


class SenderBudgetTests(unittest.TestCase):
    """The sender runs on the Raw Input thread. Its cost is a correctness
    property, not a performance nicety - a blocking dial stalls the mic key."""

    def test_a_dial_to_an_absent_server_fails_fast(self) -> None:
        name = _unique_pipe()  # nothing is serving this
        started = time.perf_counter()
        results = [
            notice_channel.send_notice("host_absent", "x", pipe_name=name)
            for _ in range(50)
        ]
        elapsed = time.perf_counter() - started
        self.assertEqual(results, [False] * 50)
        # Measured 0.04 ms per dial; the bound is set two orders of magnitude
        # above that so it cannot flake, and far below the seconds a
        # WaitNamedPipe-with-timeout would take.
        self.assertLess(
            elapsed,
            1.0,
            f"50 dials to an absent pipe took {elapsed * 1000:.1f} ms - the "
            "sender must not block the Raw Input thread",
        )

    def test_a_malformed_pipe_name_is_a_false_not_an_exception(self) -> None:
        self.assertFalse(notice_channel.send_notice("host_absent", "x", pipe_name=""))
        self.assertFalse(
            notice_channel.send_notice("host_absent", "x", pipe_name="bad/name")
        )

    def test_an_oversized_notice_is_refused_before_the_dial(self) -> None:
        """The guard is only a guard if it refuses *before* touching the OS.

        With a recording fake in place of the real Win32 calls, the positive
        control below proves the fake is reachable - otherwise "CreateFileW
        was never called" would be true of every input.
        """

        base = len(notice_channel.encode_notice("host_absent", ""))
        room = notice_channel.MAX_NOTICE_BYTES - base
        at_limit = "x" * room
        over_limit = "x" * (room + 1)
        self.assertEqual(
            len(notice_channel.encode_notice("host_absent", at_limit)),
            notice_channel.MAX_NOTICE_BYTES,
            "the boundary arithmetic in this test is wrong",
        )

        # Positive control: at the limit, a dial IS attempted.
        fake = _FakeKernel32()
        with mock.patch.object(
            notice_channel, "_kernel32_lib", lambda: fake
        ):
            self.assertTrue(
                notice_channel.send_notice("host_absent", at_limit, pipe_name="p")
            )
        self.assertEqual(len(fake.created), 1, "the fake never saw a dial")

        # ...and one byte over, it is not.
        fake = _FakeKernel32()
        with mock.patch.object(
            notice_channel, "_kernel32_lib", lambda: fake
        ):
            self.assertFalse(
                notice_channel.send_notice("host_absent", over_limit, pipe_name="p")
            )
        self.assertEqual(
            fake.created,
            [],
            "an oversized notice reached the OS - the size check is not "
            "happening before the dial",
        )

    def test_a_write_is_closed_even_when_it_fails(self) -> None:
        """A leaked handle per notice would be a slow leak on a path that runs
        once per outcome transition."""

        class _FailingWrite(_FakeKernel32):
            def WriteFile(self, *_args):  # noqa: N802
                return False

        fake = _FailingWrite()
        with mock.patch.object(
            notice_channel, "_kernel32_lib", lambda: fake
        ):
            self.assertFalse(
                notice_channel.send_notice("host_absent", "x", pipe_name="p")
            )
        self.assertEqual(fake.closed, 1)


class _PendingKernel:
    """A kernel32 stand-in whose write never completes inline.

    The point is to *force* the state the real OS reaches only when the receiver's
    event loop is busy - a write that stays pending. ``complete_on_poll`` is the
    poll number at which the I/O finally lands; ``None`` means never, which is the
    permanently-busy receiver.
    """

    def __init__(self, *, complete_on_poll=None, size: int = 0) -> None:
        self.complete_on_poll = complete_on_poll
        self.size = size
        self.created: List[str] = []
        self.flags: List[int] = []
        self.polls = 0
        self.cancelled = 0
        self.closed = 0

    def CreateFileW(  # noqa: N802 - mirrors the Win32 name
        self, name, _access, _share, _sa, _disposition, flags, _template
    ):
        self.created.append(name)
        self.flags.append(flags)
        return 4321

    def WriteFile(self, _handle, _buf, _size, _written, _overlapped):  # noqa: N802
        ctypes.set_last_error(notice_channel._ERROR_IO_PENDING)
        return False

    def GetOverlappedResult(  # noqa: N802
        self, _handle, _overlapped, got, _wait
    ):
        self.polls += 1
        if self.complete_on_poll is not None and self.polls >= self.complete_on_poll:
            ctypes.cast(got, ctypes.POINTER(wintypes.DWORD)).contents.value = self.size
            return True
        ctypes.set_last_error(notice_channel._ERROR_IO_INCOMPLETE)
        return False

    def CancelIoEx(self, _handle, _overlapped):  # noqa: N802
        self.cancelled += 1
        return True

    def CloseHandle(self, _handle):  # noqa: N802
        self.closed += 1
        return True


class BoundedWriteTests(unittest.TestCase):
    """The overlapped write, tested by forcing the stall it exists to bound.

    Without this class the suite passes with ``_await_overlapped`` never entered:
    every other sender test either fails the dial or completes the write inline.
    A test that cannot reach the new code proves nothing about it, and the whole
    reason this fix exists is a case that only a fake can produce on demand.
    """

    def test_the_dial_asks_for_an_overlapped_handle(self) -> None:
        """The regression guard for the fix itself. With flags ``0`` the write is
        synchronous and no bound can exist, however the rest of the code reads."""

        fake = _PendingKernel()
        with mock.patch.object(notice_channel, "_kernel32_lib", lambda: fake):
            notice_channel.send_notice("host_absent", "x", pipe_name="p")
        self.assertEqual(
            fake.flags,
            [notice_channel._FILE_FLAG_OVERLAPPED],
            "the dial did not ask for an overlapped handle - the write is "
            "synchronous again and the stall is unbounded",
        )

    def test_a_write_that_never_lands_gives_up_inside_the_bound(self) -> None:
        """The fix's whole purpose. Against the real OS this blocked past 2 s."""

        fake = _PendingKernel()
        with mock.patch.object(notice_channel, "_kernel32_lib", lambda: fake):
            started = time.perf_counter()
            delivered = notice_channel.send_notice("host_absent", "x", pipe_name="p")
            elapsed = time.perf_counter() - started

        bound = notice_channel.SEND_TIMEOUT_MS / 1000.0
        self.assertFalse(delivered, "a write that never completed reported success")
        self.assertGreater(fake.polls, 0, "the wait loop was never entered")
        self.assertGreaterEqual(
            elapsed, bound * 0.5, "it gave up before the bound it advertises"
        )
        self.assertLess(elapsed, bound * 4, "the wait was not bounded at all")
        self.assertEqual(fake.cancelled, 1, "the abandoned I/O was not cancelled")
        self.assertEqual(fake.closed, 1, "the handle leaked on the timeout path")

    def test_a_write_that_lands_late_is_reported_as_delivered(self) -> None:
        """The poll must be able to *succeed*, not merely time out - otherwise the
        bound would have converted a slow delivery into a silent drop, which is a
        worse bug than the stall it replaced."""

        size = len(notice_channel.encode_notice("host_absent", "late"))
        fake = _PendingKernel(complete_on_poll=2, size=size)
        with mock.patch.object(notice_channel, "_kernel32_lib", lambda: fake):
            delivered = notice_channel.send_notice(
                "host_absent", "late", pipe_name="p"
            )
        self.assertTrue(delivered)
        self.assertEqual(fake.cancelled, 0, "a delivered write was cancelled")
        self.assertEqual(fake.closed, 1)

    def test_a_partial_write_is_not_reported_as_delivered(self) -> None:
        """``WriteFile`` can complete short. Counting bytes is the check."""

        size = len(notice_channel.encode_notice("host_absent", "late"))
        fake = _PendingKernel(complete_on_poll=1, size=size - 1)
        with mock.patch.object(notice_channel, "_kernel32_lib", lambda: fake):
            self.assertFalse(
                notice_channel.send_notice("host_absent", "late", pipe_name="p")
            )

    def test_a_write_that_fails_outright_never_enters_the_wait(self) -> None:
        """Only ``ERROR_IO_PENDING`` means "wait". Any other failure is final, and
        must not cost the caller a timeout's worth of latency."""

        class _HardFail(_PendingKernel):
            def WriteFile(self, _h, _b, _s, _w, _o):  # noqa: N802
                ctypes.set_last_error(5)  # ERROR_ACCESS_DENIED
                return False

        fake = _HardFail()
        with mock.patch.object(notice_channel, "_kernel32_lib", lambda: fake):
            self.assertFalse(
                notice_channel.send_notice("host_absent", "x", pipe_name="p")
            )
        self.assertEqual(fake.polls, 0, "a hard failure entered the wait loop")
        self.assertEqual(fake.cancelled, 0)
        self.assertEqual(fake.closed, 1)


class NoQtInTheBridgeProcessTests(unittest.TestCase):
    """The load-bearing claim of the whole design: ``app.py`` imports this
    module, and ``app.py`` must stay a Qt-free process."""

    #: Reports which Qt modules, if any, the process ended up holding.
    _PROBE = (
        "import sys\n"
        "from ovb_rc003 import notice_channel\n"
        "notice_channel.send_notice('host_absent', 'probe')\n"
        "held = sorted({m.split('.')[0] for m in sys.modules})\n"
        "print('QT:' + ','.join(m for m in held if m in ('PySide6', 'shiboken6')))\n"
    )

    #: Positive control: the same detector against a module that *does*
    #: import Qt at module scope. Without this, a typo in the probe would
    #: make the real check pass forever.
    _CONTROL = (
        "import sys\n"
        "from ovb_rc003 import tray_icon  # noqa: F401\n"
        "held = sorted({m.split('.')[0] for m in sys.modules})\n"
        "print('QT:' + ','.join(m for m in held if m in ('PySide6', 'shiboken6')))\n"
    )

    def _run(self, source: str) -> str:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(_SRC_DIR)
        env.update(_OFFSCREEN)
        completed = subprocess.run(
            [sys.executable, "-c", source],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(_SRC_DIR.parent),
            timeout=120,
        )
        self.assertEqual(
            completed.returncode,
            0,
            f"probe failed: {completed.stderr.strip()[-2000:]}",
        )
        return completed.stdout.strip()

    def test_the_control_detects_qt_when_it_is_there(self) -> None:
        self.assertNotEqual(
            self._run(self._CONTROL),
            "QT:",
            "the Qt detector reported nothing for a module that imports "
            "PySide6 at module scope - it cannot fail, so it proves nothing",
        )

    def test_importing_and_using_the_channel_pulls_in_no_qt(self) -> None:
        self.assertEqual(
            self._run(self._PROBE),
            "QT:",
            "the notice channel dragged Qt into the process that must not "
            "have it (app.py, on the Raw Input thread)",
        )


class ServerTests(unittest.TestCase):
    """End-to-end over a real ``QLocalServer``, with a real ctypes client.

    Every send here runs on a worker thread while this thread pumps the event
    loop, and that is not a convenience. Measured 2026-09-19: a client's
    ``CreateFileW`` against a listening Qt server returns in 0.1 ms, but the
    following ``WriteFile`` does not complete until the server's event loop has
    accepted and read it - issued from the main thread with nothing pumping, the
    pair deadlocks. ``app.py`` calls the sender from the Raw Input thread while
    the settings window's own loop runs, so a worker thread here is the honest
    shape of production, not a workaround.
    """

    @classmethod
    def setUpClass(cls) -> None:
        # NOT a bare QCoreApplication: unittest discover runs every module in
        # one process, so whichever app is built first fixes the type for the
        # whole run - and a QCoreApplication cannot host the QWidget classes
        # the tray tests construct (Qt calls qFatal, and the suite dies with no
        # report at all). ``tests/qt_app.py`` is this project's one entry point
        # for that, with an isinstance guard that turns the abort into an
        # ordinary failure.
        cls._app = qt_app.get_application()

    def setUp(self) -> None:
        self.recorder = _Recorder()
        self.pipe = _unique_pipe()
        self.server = notice_channel.NoticeServer(self.recorder, pipe_name=self.pipe)
        if not self.server.start():
            self.skipTest("could not serve a QLocalServer on this host")

    def tearDown(self) -> None:
        self.server.stop()
        self._app.processEvents()

    # -- the two ways a client can write ----------------------------------

    def _run_with_pump(self, operation, timeout: float = 5.0):
        """Run ``operation`` on a worker thread while pumping the loop.

        Fails rather than hangs if the operation never completes - a test that
        deadlocks reports nothing at all, which is how this whole mechanism was
        found in the first place.
        """

        box = {}

        def _run():
            try:
                box["value"] = operation()
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                box["value"] = exc

        worker = threading.Thread(target=_run, daemon=True)
        worker.start()
        deadline = time.monotonic() + timeout
        while worker.is_alive() and time.monotonic() < deadline:
            self._app.processEvents()
            time.sleep(0.002)
        worker.join(timeout=1.0)
        if worker.is_alive():
            self.fail(
                "the client never completed: the receiver was listening but not "
                "accepting - which is exactly the unbounded wait send_notice's "
                "docstring records"
            )
        if isinstance(box.get("value"), BaseException):
            raise box["value"]
        return box.get("value")

    def _send(self, kind: str, detail: str, pipe_name: str = None):
        return self._run_with_pump(
            lambda: notice_channel.send_notice(
                kind, detail, pipe_name=pipe_name or self.pipe
            )
        )

    def _raw(self, chunks: Sequence[bytes], pipe_name: str = None) -> bool:
        return self._run_with_pump(
            lambda: _raw_write(pipe_name or self.pipe, chunks)
        )

    def _pump(self, seconds: float = 0.4) -> None:
        """Spin the loop until a notice has landed or time runs out."""

        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self._app.processEvents()
            time.sleep(0.005)

    def _pump_quiet(self, seconds: float = 0.3) -> None:
        """Same, but for asserting that *nothing* arrives."""

        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self._app.processEvents()
            time.sleep(0.005)

    # -- tests -------------------------------------------------------------

    def test_a_notice_crosses_the_pipe(self) -> None:
        self.assertTrue(
            self._send(
                notice_channel.KIND_HOST_ABSENT,
                r"no listener on \\.\pipe\voicetyper-rc003",
            )
        )
        self._pump()
        self.assertEqual(
            self.recorder.notices,
            [("host_absent", r"no listener on \\.\pipe\voicetyper-rc003")],
        )

    def test_two_notices_in_one_write_are_both_dispatched(self) -> None:
        """Byte-mode pipe reads return everything available, so the two lines
        can arrive together. A reader that kept its partial buffer in a local
        would drop the second one silently."""

        both = notice_channel.encode_notice("host_absent", "first")
        both += notice_channel.encode_notice("host_absent", "second")
        self.assertTrue(self._raw([both]))
        self._pump()
        self.assertEqual(
            self.recorder.notices,
            [("host_absent", "first"), ("host_absent", "second")],
        )

    def test_a_notice_with_no_terminator_is_never_dispatched(self) -> None:
        """The newline is the frame boundary, not decoration - a fragment must
        not be handed to the handler as if it were complete.

        Both halves go out on **one** connection, with a pause between them: the
        buffer under test is per connection, so writing the second half on a
        fresh connection would test nothing. The pause is what makes the first
        assertion meaningful - the server has demonstrably read the fragment by
        then, and still must not have dispatched it.
        """

        complete = notice_channel.encode_notice("host_absent", "split detail")
        box = {}

        def _two_phase():
            box["ok"] = _raw_write(
                self.pipe, [complete[:-1], complete[-1:]], gap_seconds=0.6
            )

        worker = threading.Thread(target=_two_phase, daemon=True)
        worker.start()
        # Long enough for the partial to have been read and buffered; the
        # worker is still sleeping, so nothing more can have arrived.
        self._pump(0.3)
        self.assertEqual(
            self.recorder.notices,
            [],
            "a line with no terminator was dispatched",
        )
        deadline = time.monotonic() + 2.0
        while worker.is_alive() and time.monotonic() < deadline:
            self._app.processEvents()
            time.sleep(0.005)
        worker.join(timeout=1.0)
        self.assertFalse(worker.is_alive(), "the two-phase write never finished")
        self.assertTrue(box.get("ok"))
        self._pump(0.2)
        self.assertEqual(
            self.recorder.notices,
            [("host_absent", "split detail")],
            "the terminator did not complete the buffered line",
        )

    def test_an_unparseable_line_does_not_poison_the_next_one(self) -> None:
        self.assertTrue(self._raw([b"this is not json\n"]))
        self._pump_quiet(0.1)
        self.assertEqual(self.recorder.notices, [])
        self.assertTrue(self._send("host_absent", "after the garbage"))
        self._pump()
        self.assertEqual(
            self.recorder.notices, [("host_absent", "after the garbage")]
        )

    def test_a_blank_line_is_ignored(self) -> None:
        self.assertTrue(self._raw([b"\n\n"]))
        self._pump_quiet(0.1)
        self.assertEqual(self.recorder.notices, [])

    def test_a_raising_handler_does_not_kill_the_server(self) -> None:
        """The receiver is the settings window. A notice must never be able to
        take it down, or to stop the *next* one from arriving."""

        calls: List[str] = []

        def _handler(kind: str, detail: str) -> None:
            calls.append(kind)
            raise RuntimeError("the tray went away")

        pipe = _unique_pipe()
        server = notice_channel.NoticeServer(_handler, pipe_name=pipe)
        if not server.start():
            self.skipTest("could not serve a second QLocalServer on this host")
        try:
            # assertLogs, not a bare try: the handler's failure must be *logged*
            # as well as survived - a silently swallowed exception would leave
            # the next reader with no way to tell the notice ever arrived.
            with self.assertLogs("ovb_rc003.notice_channel", level="ERROR"):
                self.assertTrue(self._send("host_absent", "one", pipe_name=pipe))
                self._pump()
                self.assertTrue(self._send("host_absent", "two", pipe_name=pipe))
                self._pump()
            self.assertEqual(
                calls,
                ["host_absent", "host_absent"],
                "the server stopped dispatching after the handler raised",
            )
        finally:
            server.stop()

    def test_a_second_server_on_the_same_name_is_not_an_error(self) -> None:
        """Corrects an assumption that was wrong, and says so.

        The first design claimed a second settings window would find the name
        taken and ``start()`` would return False. Measured 2026-09-19: it returns
        **True**. ``QLocalServer.removeServer`` is a no-op on Windows (the pipe
        goes when the last handle closes) and ``CreateNamedPipeW`` allows extra
        instances of an existing name, so both windows really do serve. The
        consequence is benign and is what this pins: one notice reaches exactly
        one of them, and stopping the second does not disturb the first.
        """

        second_recorder = _Recorder()
        second = notice_channel.NoticeServer(second_recorder, pipe_name=self.pipe)
        self.assertTrue(
            second.start(),
            "a second server on the same name was refused - if Windows has "
            "started refusing this, the docstring is now wrong in the other "
            "direction and needs re-measuring",
        )
        try:
            self.assertTrue(self._send("host_absent", "to one of them"))
            self._pump()
            delivered = len(self.recorder.notices) + len(second_recorder.notices)
            self.assertEqual(
                delivered,
                1,
                "the notice was delivered to both servers or to neither",
            )
        finally:
            second.stop()

        # ...and the first is still serving after the second goes away.
        self.assertTrue(self._send("host_absent", "still served"))
        self._pump()
        self.assertIn(("host_absent", "still served"), self.recorder.notices)

    def test_start_and_stop_are_idempotent(self) -> None:
        self.assertTrue(self.server.start(), "a second start() on a live server")
        self.server.stop()
        self.server.stop()

    def test_a_stopped_server_stops_accepting(self) -> None:
        self.server.stop()
        self._app.processEvents()
        self.assertFalse(
            self._send("host_absent", "x"),
            "a notice was accepted after the server was stopped",
        )


class HostAbsenceWordingTests(unittest.TestCase):
    """``settings_ui.describe_host_absence`` - the balloon body.

    The function lives in ``settings_ui`` because that is where this project
    keeps user-facing text; it is tested here because the notice channel is
    its only caller and the balloon is the reason it exists.
    """

    def test_the_detail_is_echoed_verbatim(self) -> None:
        """It names the pipe, which is the one fact that makes a mismatch
        between the two halves diagnosable at a glance."""

        detail = r"no listener on \\.\pipe\voicetyper-rc003"
        body = settings_ui.describe_host_absence(detail)
        self.assertIn(detail, body)

    def test_a_blank_detail_leaves_no_empty_parentheses(self) -> None:
        for blank in ("", "   ", None):
            with self.subTest(detail=blank):
                body = settings_ui.describe_host_absence(blank)  # type: ignore[arg-type]
                self.assertNotIn("（）", body)
                self.assertEqual(body, body.rstrip())

    def test_the_message_does_not_claim_what_this_side_cannot_see(self) -> None:
        """Same wording contract as ``describe_launch_result``: say what was
        observed. Nothing was listening on the pipe - that is all. VoiceTyper
        crashing, and the RC003 being disconnected, are both things this side
        has no evidence for and must not assert."""

        body = settings_ui.describe_host_absence("no listener on pipe")
        for forbidden in ("崩溃", "未连接", "断开", "故障"):
            self.assertNotIn(
                forbidden,
                body,
                f"the balloon claims '{forbidden}', which the ipc transport "
                "never observed",
            )
        self.assertIn("主机没有在监听", body)


if __name__ == "__main__":
    unittest.main()
