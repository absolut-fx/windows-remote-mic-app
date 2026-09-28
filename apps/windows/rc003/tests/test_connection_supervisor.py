"""Exercises connection_supervisor.ConnectionSupervisor with fake async
connect/cleanup/sleep callables - no real BLE/HID/audio backend needed (see
XRBM-014 review RETRY P1 #2).
"""

import asyncio
import threading
import unittest

from ovb_rc003 import advertisement_watcher
from ovb_rc003.connection_supervisor import (
    ConnectionSupervisor,
    TerminalConnectionError,
)


def _run(coro):
    # Explicitly closing the loop (XRBM-014 review round 2 evidence: a
    # ResourceWarning for an unclosed test event loop) rather than letting
    # it be garbage-collected.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _Recorder:
    def __init__(self):
        self.events = []

    def record(self, name):
        self.events.append(name)


class CleanupAlwaysRunsTests(unittest.TestCase):
    def test_cleanup_runs_after_a_successful_connect_once_stopped(self):
        recorder = _Recorder()

        async def connect():
            recorder.record("connect")

        async def cleanup():
            recorder.record("cleanup")

        async def fake_sleep(_seconds):
            recorder.record("sleep")

        async def scenario():
            supervisor = ConnectionSupervisor(connect, cleanup, sleep=fake_sleep)
            task = asyncio.ensure_future(supervisor.run_forever())
            await asyncio.sleep(0)  # let run_forever reach connect() + wait()
            await supervisor.stop()
            await task

        _run(scenario())
        self.assertEqual(recorder.events, ["connect", "cleanup"])

    def test_cleanup_runs_even_when_connect_raises(self):
        recorder = _Recorder()
        attempts = []

        async def connect():
            attempts.append(1)
            recorder.record("connect")
            raise RuntimeError("simulated connect failure")

        async def cleanup():
            recorder.record("cleanup")

        async def fake_sleep(_seconds):
            recorder.record("sleep")
            if len(attempts) >= 2:
                raise asyncio.CancelledError()  # stop the test after 2 attempts

        async def scenario():
            supervisor = ConnectionSupervisor(connect, cleanup, sleep=fake_sleep)
            with self.assertRaises(asyncio.CancelledError):
                await supervisor.run_forever()
            return supervisor

        supervisor = _run(scenario())
        self.assertEqual(supervisor.attempt_count, 2)
        self.assertEqual(supervisor.cleanup_count, 2)
        # Both attempts fully connect->cleanup before the second sleep call
        # is the one that raises CancelledError (ending the test scenario).
        self.assertEqual(
            recorder.events,
            ["connect", "cleanup", "sleep", "connect", "cleanup", "sleep"],
        )

    def test_request_reconnect_ends_the_wait_and_triggers_fresh_cleanup(self):
        recorder = _Recorder()
        connect_count = 0
        supervisor_ref = {}

        async def connect():
            nonlocal connect_count
            connect_count += 1
            recorder.record(f"connect{connect_count}")

        async def cleanup():
            recorder.record("cleanup")

        async def fake_sleep(_seconds):
            recorder.record("sleep")

        async def scenario():
            supervisor = ConnectionSupervisor(connect, cleanup, sleep=fake_sleep)
            supervisor_ref["supervisor"] = supervisor
            task = asyncio.ensure_future(supervisor.run_forever())
            await asyncio.sleep(0)
            supervisor.request_reconnect()  # simulate a BLE disconnect callback
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            await supervisor.stop()
            await task

        _run(scenario())
        self.assertGreaterEqual(connect_count, 2)
        self.assertGreaterEqual(supervisor_ref["supervisor"].cleanup_count, 2)


class ThreadSafetyTests(unittest.TestCase):
    """XRBM-014 review round 2 P1 #5: request_reconnect() must be safe to
    call from a thread other than the one running the event loop - exactly
    how WinRT/ATVV-worker-thread callbacks actually call it in app.py.
    """

    def test_request_reconnect_from_a_real_foreign_thread_wakes_the_loop(self):
        recorder = _Recorder()
        connect_count = 0

        async def connect():
            nonlocal connect_count
            connect_count += 1
            recorder.record(f"connect{connect_count}")

        async def cleanup():
            recorder.record("cleanup")

        async def fake_sleep(_seconds):
            recorder.record("sleep")

        async def scenario():
            supervisor = ConnectionSupervisor(connect, cleanup, sleep=fake_sleep)
            task = asyncio.ensure_future(supervisor.run_forever())
            await asyncio.sleep(0)  # let run_forever reach connect() + wait()

            called_from_another_thread = threading.Event()

            def call_from_a_real_os_thread():
                self.assertNotEqual(
                    threading.current_thread(), threading.main_thread(),
                    "this call must not happen on the event-loop thread itself, "
                    "or it would not exercise the call_soon_threadsafe path at all",
                )
                supervisor.request_reconnect()
                called_from_another_thread.set()

            worker = threading.Thread(target=call_from_a_real_os_thread)
            worker.start()
            worker.join(timeout=2.0)
            self.assertTrue(called_from_another_thread.is_set())

            # Give the loop a few ticks to run the call_soon_threadsafe
            # callback and let run_forever() react to it.
            for _ in range(10):
                await asyncio.sleep(0)

            await supervisor.stop()
            await task

        _run(scenario())
        self.assertGreaterEqual(connect_count, 2)


class CleanupFailureFailsClosedTests(unittest.TestCase):
    """XRBM-019 In-scope item 5 / changed threat model: "A cleanup timeout
    is an ownership failure, not a log-only event ... no replacement
    generation may start." A cleanup() failure (e.g. app.py's
    _cleanup_once() raising CleanupIncompleteError because it could not
    release a still-live HID listener or BLE session) must end
    run_forever() entirely, not be swallowed with the loop continuing to a
    fresh connect() over resources that might still be live.

    No change to connection_supervisor.py itself was needed for this: a
    cleanup() exception raised inside run_forever()'s `finally` block
    already propagates out of the whole loop by ordinary Python semantics -
    this test is the standing regression proof of that existing structural
    guarantee, since nothing previously exercised a raising cleanup().
    """

    def test_cleanup_raising_ends_run_forever_without_a_second_connect(self):
        recorder = _Recorder()
        boom = RuntimeError("simulated retained-owner cleanup failure")

        async def connect():
            recorder.record("connect")

        async def cleanup():
            recorder.record("cleanup")
            raise boom

        async def fake_sleep(_seconds):
            recorder.record("sleep")  # must never be reached

        async def scenario():
            supervisor = ConnectionSupervisor(connect, cleanup, sleep=fake_sleep)
            task = asyncio.ensure_future(supervisor.run_forever())
            await asyncio.sleep(0)  # let run_forever reach connect() + wait()
            # Unblock the wait() (a disconnect/protocol-error notification
            # in production) so the loop actually reaches its finally block
            # and calls cleanup() - request_reconnect() itself never raises.
            supervisor.request_reconnect()
            with self.assertRaises(RuntimeError) as ctx:
                await task
            self.assertIs(ctx.exception, boom)
            return supervisor

        supervisor = _run(scenario())
        self.assertEqual(supervisor.attempt_count, 1)
        # Exactly one connect, one cleanup, and critically no "sleep" (which
        # would have preceded a second connect attempt) - the loop ended
        # the instant cleanup() raised, never looping back around.
        self.assertEqual(recorder.events, ["connect", "cleanup"])


class StopBehaviorTests(unittest.TestCase):
    def test_stop_before_run_forever_starts_means_nothing_happens(self):
        recorder = _Recorder()

        async def connect():
            recorder.record("connect")

        async def cleanup():
            recorder.record("cleanup")

        async def scenario():
            supervisor = ConnectionSupervisor(connect, cleanup)
            await supervisor.stop()
            await supervisor.run_forever()

        _run(scenario())
        self.assertEqual(recorder.events, [])

    def test_last_error_is_recorded_for_diagnostics(self):
        boom = RuntimeError("boom")

        async def connect():
            raise boom

        async def cleanup():
            pass

        async def fake_sleep(_seconds):
            raise asyncio.CancelledError()

        async def scenario():
            supervisor = ConnectionSupervisor(connect, cleanup, sleep=fake_sleep)
            with self.assertRaises(asyncio.CancelledError):
                await supervisor.run_forever()
            return supervisor

        supervisor = _run(scenario())
        self.assertIs(supervisor.last_error, boom)


class RetryBackoffTests(unittest.TestCase):
    def test_consecutive_connect_failures_back_off_until_the_configured_cap(self):
        attempts = []
        delays = []

        async def connect():
            attempts.append(1)
            raise RuntimeError("simulated connect failure")

        async def cleanup():
            pass

        async def fake_sleep(seconds):
            delays.append(seconds)
            if len(delays) >= 4:
                raise asyncio.CancelledError()

        async def scenario():
            # Pin the jitter seed to a deterministic clock so the exact-
            # value assertions below remain stable across runs. The
            # 0x0000 / 0xFFFF sequence maps to jitter_unit values that
            # collapse to the no-jitter nominal (1.0 and 0.9 etc.); we
            # pick 0xFFFF last so the fourth sleep sees the maximum delay.
            from ovb_rc003.reconnect_policy import (
                ReconnectPolicy,
                ReconnectPolicyConfig,
            )
            clock_seq = iter([0x0000, 0xFFFF, 0x0000, 0xFFFF])
            def deterministic_clock() -> int:
                return next(clock_seq)
            policy = ReconnectPolicy(
                config=ReconnectPolicyConfig(
                    base_delay_seconds=5.0,
                    maximum_delay_seconds=20.0,
                ),
                clock=deterministic_clock,
            )
            supervisor = ConnectionSupervisor(
                connect,
                cleanup,
                retry_delay=5.0,
                max_retry_delay=20.0,
                sleep=fake_sleep,
                policy=policy,
            )
            with self.assertRaises(asyncio.CancelledError):
                await supervisor.run_forever()

        _run(scenario())
        # 0x0000 -> jitter_unit=0.0 -> factor=(1-0.1)+0.0=0.9
        # 0xFFFF -> jitter_unit=1.0 -> factor=(1-0.1)+0.2=1.1 (capped)
        self.assertEqual(delays, [4.5, 11.0, 18.0, 20.0])

    def test_successful_connection_resets_the_next_retry_delay_to_base(self):
        delays = []
        supervisor_ref = {}
        connect_count = 0

        async def connect():
            nonlocal connect_count
            connect_count += 1
            if connect_count <= 2:
                raise RuntimeError("simulated connect failure")
            supervisor_ref["supervisor"].request_reconnect()

        async def cleanup():
            pass

        async def fake_sleep(seconds):
            delays.append(seconds)
            if len(delays) >= 4:
                raise asyncio.CancelledError()

        async def scenario():
            from ovb_rc003.reconnect_policy import (
                ReconnectPolicy,
                ReconnectPolicyConfig,
            )
            # Same deterministic clock as the failure-case test so the
            # exact-value assertions below are stable across runs.
            clock_seq = iter([0x0000, 0xFFFF, 0x0000, 0xFFFF])
            def deterministic_clock() -> int:
                return next(clock_seq)
            policy = ReconnectPolicy(
                config=ReconnectPolicyConfig(
                    base_delay_seconds=5.0,
                    maximum_delay_seconds=20.0,
                ),
                clock=deterministic_clock,
            )
            supervisor = ConnectionSupervisor(
                connect,
                cleanup,
                retry_delay=5.0,
                max_retry_delay=20.0,
                sleep=fake_sleep,
                policy=policy,
            )
            supervisor_ref["supervisor"] = supervisor
            with self.assertRaises(asyncio.CancelledError):
                await supervisor.run_forever()

        _run(scenario())
        # Connect 1 fails -> failure_count=1 -> exp=0 -> nominal=5.0
        #   -> clock[0]=0x0000 -> factor=0.9 -> delay 1 = 4.5
        # Connect 2 fails -> failure_count=2 -> exp=1 -> nominal=10.0
        #   -> clock[1]=0xFFFF -> factor=1.1 -> delay 2 = 11.0
        # Connect 3 succeeds (connect_count==3, calls request_reconnect,
        #   then returns) -> reset(), connected=True so the post-loop
        #   code uses ``self._retry_delay`` directly (no jitter on the
        #   success path) -> delay 3 = 5.0
        # Connect 4 ALSO succeeds (same branch as connect 3; the test's
        #   fake connect does the same thing every iteration past #2) ->
        #   reset() is a no-op since failure_count is already 0, delay
        #   4 is again ``self._retry_delay`` = 5.0
        self.assertEqual(delays, [4.5, 11.0, 5.0, 5.0])


class TerminalErrorTests(unittest.TestCase):
    """Port of Mac ``0af93c3``'s ``shouldReleaseCentral`` decision: a permanent
    ``connect`` failure breaks the retry loop after a single cleanup instead
    of spinning through the backoff window for the lifetime of the process.
    On the Windows side this is signalled by ``TerminalConnectionError`` -
    raised by the transport when ``from_id_async`` returns
    ``E_ACCESSDENIED`` / ``ERROR_NOT_SUPPORTED`` or a ``PermissionError``
    bubbles up out of the WinRT layer.
    """

    def test_terminal_connect_error_exits_loop_after_one_cleanup(self):
        recorder = _Recorder()

        async def connect():
            recorder.record("connect")
            raise TerminalConnectionError(
                "adapter permission denied - port of Mac 0af93c3 .unauthorized"
            )

        async def cleanup():
            recorder.record("cleanup")

        async def fake_sleep(_seconds):
            recorder.record("sleep")
            self.fail(
                "fake_sleep should never be called on a terminal error: "
                "the loop must exit before scheduling the next retry"
            )

        async def scenario():
            supervisor = ConnectionSupervisor(connect, cleanup, sleep=fake_sleep)
            await supervisor.run_forever()  # returns cleanly on terminal error

        _run(scenario())
        # Exactly one connect + one cleanup + zero sleeps. No retry window.
        self.assertEqual(recorder.events, ["connect", "cleanup"])

    def test_transient_connect_error_still_retries_after_terminal_classification(self):
        """Regression: only ``TerminalConnectionError`` short-circuits the
        loop. A plain ``RuntimeError`` (or any non-terminal exception) must
        still flow through the backoff path.
        """
        recorder = _Recorder()

        async def connect():
            recorder.record("connect")
            raise RuntimeError("transient GATT timeout")

        async def cleanup():
            recorder.record("cleanup")

        async def fake_sleep(_seconds):
            recorder.record("sleep")
            if len(recorder.events) >= 5:
                raise asyncio.CancelledError()  # bail after a few retries

        async def scenario():
            supervisor = ConnectionSupervisor(
                connect,
                cleanup,
                retry_delay=5.0,
                max_retry_delay=20.0,
                sleep=fake_sleep,
            )
            with self.assertRaises(asyncio.CancelledError):
                await supervisor.run_forever()

        _run(scenario())
        # We expect at least two connect attempts separated by sleeps and
        # cleanups. The exact count depends on how the fake_sleep cancels
        # itself, but the structure must be connect/cleanup/sleep repeated.
        events = recorder.events
        self.assertGreater(events.count("connect"), 1)
        self.assertGreater(events.count("sleep"), 1)
        self.assertEqual(events.count("connect"), events.count("cleanup"))

    def test_terminal_error_is_recorded_for_diagnostics(self):
        boom = TerminalConnectionError("bluetooth adapter unsupported")

        async def connect():
            raise boom

        async def cleanup():
            pass

        async def fake_sleep(_seconds):
            self.fail("no sleep on terminal error")

        async def scenario():
            supervisor = ConnectionSupervisor(connect, cleanup, sleep=fake_sleep)
            await supervisor.run_forever()
            return supervisor

        supervisor = _run(scenario())
        # Parity with StopBehaviorTests.test_last_error_is_recorded_for_diagnostics
        self.assertIs(supervisor.last_error, boom)


class WakeSeamTests(unittest.TestCase):
    """The optional ``wake`` seam, added 2026-09-25.

    Before it, nothing observed the device between attempts: a failed attempt
    costs 15.65 s and the sleep after it is 60.017 s, so the bridge was blind
    for 62 s and a press in that window left no trace in either log. ``wake``
    lets a device that reappears end the wait early - see
    advertisement_watcher.py.

    These tests pin the two things that make it safe: it *replaces* ``sleep``
    when supplied, and its absence changes nothing.
    """

    def test_the_wake_seam_replaces_sleep_and_keeps_the_loop_retrying(self):
        attempts = []
        wake_delays = []
        sleep_calls = []

        async def connect():
            attempts.append(1)
            raise RuntimeError("device asleep")

        async def cleanup():
            pass

        async def fake_sleep(seconds):
            sleep_calls.append(seconds)

        async def fake_wake(seconds):
            wake_delays.append(seconds)
            # Yield, or run_forever spins the whole loop inside one step: none
            # of connect/cleanup/this coroutine would otherwise reach an await
            # point, so the supervisor task would never hand control back.
            await asyncio.sleep(0)

        async def scenario():
            supervisor = ConnectionSupervisor(
                connect, cleanup, sleep=fake_sleep, wake=fake_wake
            )
            task = asyncio.ensure_future(supervisor.run_forever())
            for _ in range(40):
                await asyncio.sleep(0)
            await supervisor.stop()
            await task

        _run(scenario())
        self.assertGreaterEqual(len(attempts), 3)
        self.assertGreaterEqual(len(wake_delays), 2)
        self.assertEqual(sleep_calls, [], "wake must replace sleep, not accompany it")
        # The first delay is the policy's base (3 s +/- 10% jitter), not the
        # 60 s cap - so a wake that returns early really is an early retry.
        self.assertGreaterEqual(wake_delays[0], 2.7)
        self.assertLessEqual(wake_delays[0], 3.3)

    def test_without_a_wake_seam_sleep_is_used_exactly_as_before(self):
        sleep_calls = []
        attempts = []

        async def connect():
            attempts.append(1)
            raise RuntimeError("device asleep")

        async def cleanup():
            pass

        async def fake_sleep(seconds):
            sleep_calls.append(seconds)
            # Break out of the loop the way the pre-existing tests do: without
            # an await point or a raise, run_forever would spin in one step.
            if len(attempts) >= 3:
                raise asyncio.CancelledError()

        async def scenario():
            supervisor = ConnectionSupervisor(connect, cleanup, sleep=fake_sleep)
            with self.assertRaises(asyncio.CancelledError):
                await supervisor.run_forever()

        _run(scenario())
        # Three attempts, so three sleeps: the third one is the raise, and it
        # is recorded before it breaks out.
        self.assertEqual(len(sleep_calls), 3)


class WakeContractTests(unittest.TestCase):
    """The REAL wake objects must satisfy ``WakeFn`` - not just the fakes.

    Added 2026-09-26 after a P0 in production. ``WakeSeamTests`` above injects
    ``async def fake_wake(seconds)``, which is callable by construction, so it
    verified the seam against a stand-in that satisfied a contract the shipped
    implementation did not:

    * ``ConnectionSupervisor.run_forever`` calls ``await self._wake(delay)``
      (``WakeFn = Callable[[float], Awaitable[None]]``, ``app.py:193`` passes a
      real ``ScanningWake``);
    * ``ScanningWake`` and ``AdvertisementWake`` each defined ``sleep(delay)``
      and **neither defined ``__call__``**.

    So the first retry after a failed connect raised ``TypeError: 'ScanningWake'
    object is not callable`` at line 207 - outside the supervisor's try/except -
    and the bridge process died instead of retrying. Silent, because the settings
    window launches it with ``CREATE_NO_WINDOW`` and no bound std handles.

    These tests drive the real classes, so they fail on the pre-fix code.
    """

    class _FakeWatcher:
        """Stands in only for the WinRT watcher, which needs a real radio.

        The bug was never here: ``ScanningWake``'s delegation to the watcher is
        what ``ScanningWake``'s own ``sleep`` already exercised.
        """

        def __init__(self):
            self.starts = 0
            self.stops = 0

        def start(self):
            self.starts += 1

        def stop(self):
            self.stops += 1

    def test_advertisement_wake_is_callable(self):
        wake = advertisement_watcher.AdvertisementWake()
        self.assertTrue(
            callable(wake),
            "ConnectionSupervisor calls `await self._wake(delay)`; "
            "AdvertisementWake.sleep alone is not that interface",
        )

        async def scenario():
            # The timeout path: no notification, so it must still return.
            await wake(0.01)
            # The early-return path: a notification that arrived first is
            # consumed by the sleep, not discarded.
            wake.notify()
            await asyncio.sleep(0)
            await wake(5.0)

        _run(scenario())
        self.assertGreaterEqual(wake.early_returns, 1)

    def test_scanning_wake_is_callable_and_bounds_the_scan(self):
        watcher = self._FakeWatcher()
        scanning = advertisement_watcher.ScanningWake(
            watcher, advertisement_watcher.AdvertisementWake()
        )
        self.assertTrue(
            callable(scanning),
            "this is the object app.py passes as `wake`",
        )

        async def scenario():
            await scanning(0.01)

        _run(scenario())
        # A *fresh* scan every wait: stop then start. Not just start - see
        # ScanningWake.sleep for why an idempotent start is not enough, and why
        # the pre-fix stop/start was accidentally self-healing.
        self.assertEqual(watcher.starts, 1)
        self.assertEqual(watcher.stops, 1)
        scanning.link_state(True)
        self.assertEqual(watcher.stops, 2)

    def test_the_supervisor_reports_the_link_down_before_every_attempt(self):
        """The scan has to be running *before* the attempt, not only before the
        sleep, and the supervisor is the only object that spans both halves of
        a cycle.

        Pre-2026-09-27 there was no such report at all, so the scan was bounded
        by the sleep and the 15.6 s attempt went unscanned - which is the one
        window the early-return latch exists for.
        """
        edges = []

        async def scenario():
            class _ReportingWake:
                # Callable, not just ``sleep``-able: ``run_forever`` ends with
                # ``await self._wake(delay)``. This suite exists because a real
                # wake object once lacked ``__call__``.
                def __call__(self, delay):
                    return self.sleep(delay)

                async def sleep(self, delay):
                    await asyncio.sleep(0)

                def link_state(self, up):
                    edges.append(up)

            async def connect():
                raise RuntimeError("device asleep")

            async def cleanup():
                pass

            supervisor = ConnectionSupervisor(
                connect, cleanup,
                retry_delay=0.001, max_retry_delay=0.001, wake=_ReportingWake(),
            )
            task = asyncio.ensure_future(supervisor.run_forever())
            for _ in range(200):
                await asyncio.sleep(0)
            await supervisor.stop()
            await task

        _run(scenario())
        self.assertGreaterEqual(
            len(edges), 4, "one report per attempt; the loop must keep retrying"
        )
        self.assertEqual(
            set(edges), {False},
            "a connect that always fails must never report the link up",
        )

    def test_the_scan_is_running_before_the_attempt_not_after_it(self):
        """The ordering *is* the fix, and the bridge log is where you see it.

        Pre-fix the live log read ``connection attempt failed`` ->
        ``advertisement watcher started``: the radio came on only after the
        attempt was already lost, so a press that woke the remote mid-attempt
        was missed and the loop then waited out the whole backoff. Post-fix it
        must read ``advertisement watcher started`` ->
        ``startup: resolving RC003 identity``.

        This drives the real ``ScanningWake`` and records the interleaving, so
        it fails on the pre-fix code without needing a radio.
        """
        events = []

        class _OrderedWatcher:
            def start(self):
                events.append("scan-on")

            def stop(self):
                events.append("scan-off")

        async def scenario():
            scanning = advertisement_watcher.ScanningWake(
                _OrderedWatcher(), advertisement_watcher.AdvertisementWake()
            )

            async def connect():
                events.append("connect")
                raise RuntimeError("device asleep")

            async def cleanup():
                events.append("cleanup")

            supervisor = ConnectionSupervisor(
                connect, cleanup,
                retry_delay=0.001, max_retry_delay=0.001, wake=scanning,
            )
            task = asyncio.ensure_future(supervisor.run_forever())
            for _ in range(100):
                await asyncio.sleep(0)
            await supervisor.stop()
            await task

        _run(scenario())
        first_connect = events.index("connect")
        self.assertIn(
            "scan-on", events[:first_connect],
            "the radio must be on before the attempt, not only before the sleep "
            f"- got {events[:first_connect + 1]}",
        )

    def test_a_broken_link_state_hook_cannot_fail_the_loop(self):
        """The seam is an addition to the timer, so a hook that throws must not
        turn a successful connect into `connection attempt failed`."""
        connects = []

        async def scenario():
            class _ExplodingWake:
                def __call__(self, delay):
                    return self.sleep(delay)

                async def sleep(self, delay):
                    await asyncio.sleep(0)

                def link_state(self, up):
                    raise RuntimeError("hook is broken")

            async def connect():
                connects.append(1)

            async def cleanup():
                pass

            supervisor = ConnectionSupervisor(
                connect, cleanup,
                retry_delay=0.001, max_retry_delay=0.001, wake=_ExplodingWake(),
            )
            task = asyncio.ensure_future(supervisor.run_forever())
            for _ in range(100):
                await asyncio.sleep(0)
            await supervisor.stop()
            await task
            return supervisor

        supervisor = _run(scenario())
        self.assertGreaterEqual(len(connects), 1)
        self.assertIsNone(
            supervisor.last_error,
            "a throwing hook must be swallowed, not recorded as a connect failure",
        )

    def test_a_failed_connect_retries_with_the_real_scanning_wake(self):
        """The production failure, reproduced end to end.

        Pre-fix this raised ``TypeError: 'ScanningWake' object is not callable``
        on the first retry, and ``await task`` below would re-raise it. The
        bridge log's session 12 (2026-09-26 09:20:08: one try, one failure, the
        cleanup line, then silence) is this test in production.
        """

        attempts = []

        async def scenario():
            loop = asyncio.get_event_loop()
            wake = advertisement_watcher.AdvertisementWake(loop)
            scanning = advertisement_watcher.ScanningWake(
                self._FakeWatcher(), wake
            )

            async def connect():
                attempts.append(1)
                # The device advertised while this attempt was still running -
                # the case the latch exists for. It must shorten this retry and
                # must not end the loop.
                wake.notify()
                raise RuntimeError("device asleep")

            async def cleanup():
                pass

            supervisor = ConnectionSupervisor(
                connect, cleanup,
                # A tiny positive delay: ReconnectPolicyConfig rejects 0
                # ("base_delay_seconds must be > 0"). The wait does not depend on
                # it anyway - connect() notifies the latch every time, so each
                # retry returns immediately instead of on the timer.
                retry_delay=0.001, max_retry_delay=0.001, wake=scanning,
            )
            task = asyncio.ensure_future(supervisor.run_forever())
            for _ in range(200):
                await asyncio.sleep(0)
            await supervisor.stop()
            await task          # pre-fix: re-raises the TypeError here

        _run(scenario())
        self.assertGreaterEqual(
            len(attempts), 2,
            "a failed connect must lead to another attempt",
        )


if __name__ == "__main__":
    unittest.main()
