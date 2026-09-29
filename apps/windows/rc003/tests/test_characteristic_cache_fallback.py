"""Cold-start resilience in the BLE connect path.

The post-reboot dead window is a cold-transport flake that hits every GATT call
this path makes to the wire, and the steps were being repaired one at a time:

  * a failed UNCACHED *characteristic* query falls back to the cached GATT table
    (5ec443c) — measured to turn 12-14 s failures into 4-48 ms recoveries;
  * a failed CCCD *notification subscribe* is retried in place, because a write
    has no cached alternative to consult.

Both are tested by calling the unit under test directly - ``_require_characteristic``
is a staticmethod and ``_subscribe_notifications`` touches only the
characteristic - so neither test needs a session, a connect(), or any of the
teardown discipline that comes with them. The full connect() path remains
covered by test_ble_transport_contract, which is where that discipline lives.
"""

import asyncio
import logging
import unittest

from ovb_rc003 import ble_transport_winrt
from tests.fakes import fake_winrt

UNCACHED = fake_winrt.FakeBluetoothCacheMode.UNCACHED
CACHED = fake_winrt.FakeBluetoothCacheMode.CACHED
SUCCESS = fake_winrt.FakeGattCommunicationStatus.SUCCESS
UNREACHABLE = fake_winrt.FakeGattCommunicationStatus.UNREACHABLE


class _LoopOwningTestCase(unittest.TestCase):
    """Owns an event loop; these units are coroutines.

    The loop is created, driven and closed here, and nothing else in the test
    opens one — which is what keeps the Windows Proactor self-pipe from leaking
    and tripping the suite's no-ResourceWarning-at-shutdown meta-test.
    """

    def setUp(self):
        super().setUp()
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self.addCleanup(self._close_loop)

    def _close_loop(self):
        asyncio.set_event_loop(None)
        if not self._loop.is_closed():
            self._loop.close()

    def _run(self, coro):
        return self._loop.run_until_complete(coro)

    def _capture(self, logger_name="ovb_rc003.ble_transport_winrt"):
        """Return (captured-messages list, handler) wired to this module's logger."""
        captured: list[str] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured.append(record.getMessage())

        handler = _Capture()
        logger = logging.getLogger(logger_name)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        self.addCleanup(logger.removeHandler, handler)
        return captured


class CharacteristicCacheFallbackRemoved(unittest.TestCase):
    """Tombstone: the cached-GATT characteristic fallback (5ec443c) is reverted.

    Kept in the suite so the decision is visible where a future change would
    hit it, not only in a commit message. It measured well - 12-14 s failures
    recovered in 4-48 ms, three for three on hardware - and was removed
    anyway, because it contradicted the documented reason the characteristic
    query uses UNCACHED: a stale or incomplete Windows GATT cache can hide the
    ATVV characteristics, so a cache fallback can hand back an outdated table
    and mis-subscribe silently.

    Later evidence made the speed unnecessary anyway: the bridge connects
    3.6 s after the device announces itself ("RC003 is awake" 13:52:26.408 ->
    capabilities 13:52:31.288), and the first-press delay is the device's own
    wake time, not this call.
    """

    def test_the_cached_gatt_fallback_is_absent_from_the_source(self):
        import inspect

        source = inspect.getsource(
            ble_transport_winrt.RC003BleSession._require_characteristic
        )
        self.assertNotIn(
            "bluetooth_cache_mode.CACHED",
            source,
            "the CACHED GATT fallback is reverted; if this fails the revert was "
            "undone and the stale-cache mis-subscribe risk is back",
        )


class SubscribeRetryTests(_LoopOwningTestCase):
    """A CCCD write that fails cold must not cost a whole connect attempt.

    Measured 2026-09-29: three attempts the characteristic fallback had just
    rescued (48 ms, 32 ms, 4 ms) all still died here, one function later, at
    13:52:08 — after ~40 s of GATT walking the earlier fallbacks had made
    nearly free.
    """

    def _characteristic_answering(self, statuses):
        calls: list[int] = []
        remaining = list(statuses)

        class _Characteristic:
            async def write_client_characteristic_configuration_descriptor_async(
                self, value
            ):
                calls.append(value)
                return remaining.pop(0) if remaining else statuses[-1]

        return _Characteristic(), calls

    def _session(self, env):
        return ble_transport_winrt.RC003BleSession(
            winrt=env.build_winrt_modules(),
            loop=self._loop,
            on_pcm_frame=lambda samples: None,
        )

    def test_a_cold_cccd_write_is_retried_and_recovers(self):
        env = fake_winrt.FakeWinRTEnvironment()
        session = self._session(env)
        # UNREACHABLE, UNREACHABLE, then SUCCESS.
        characteristic, calls = self._characteristic_answering([UNREACHABLE, UNREACHABLE, SUCCESS])
        captured = self._capture()

        self._run(session._subscribe_notifications(characteristic, env.build_winrt_modules()))

        self.assertEqual(3, len(calls), "the CCCD must be written once per attempt")
        self.assertTrue(
            [m for m in captured if "CCCD write succeeded on attempt" in m],
            f"expected the retry to rescue the write; captured: {captured!r}",
        )

    def test_a_write_that_succeeds_first_time_is_not_retried(self):
        env = fake_winrt.FakeWinRTEnvironment()
        session = self._session(env)
        characteristic, calls = self._characteristic_answering([SUCCESS])

        self._run(session._subscribe_notifications(characteristic, env.build_winrt_modules()))

        self.assertEqual(1, len(calls), "a working connect must not change behaviour")

    def test_exhausting_the_retries_still_raises_the_original_error(self):
        env = fake_winrt.FakeWinRTEnvironment()
        session = self._session(env)
        characteristic, calls = self._characteristic_answering([UNREACHABLE])

        with self.assertRaises(ConnectionError) as ctx:
            self._run(
                session._subscribe_notifications(characteristic, env.build_winrt_modules())
            )

        self.assertIn("subscribing to notifications failed", str(ctx.exception))
        self.assertEqual(
            session._SUBSCRIBE_ATTEMPTS,
            len(calls),
            "exactly the configured number of attempts, no more",
        )


class AttemptBudgetTests(_LoopOwningTestCase):
    """A connect attempt must not grind out every call against a silent device.

    MEASURED 2026-09-29: every UNCACHED GATT call against an absent device
    costs ~7.7 s and one attempt makes seven, so the fallbacks in 5ec443c and
    e6ef4ba - which rescue each call individually - let a doomed attempt run
    all seven for ~55 s. Ten of those spanned 17 minutes on a device that was
    not advertising at all.
    """

    def _session(self, env):
        return ble_transport_winrt.RC003BleSession(
            winrt=env.build_winrt_modules(),
            loop=self._loop,
            on_pcm_frame=lambda samples: None,
        )

    def test_the_budget_leaves_headroom_over_a_measured_healthy_connect(self):
        env = fake_winrt.FakeWinRTEnvironment()
        session = self._session(env)

        # 08:08:14.417 -> 08:08:18.566 is 4.1 s for a full healthy connect on
        # this machine. The ceiling must stay a multiple of that, not a guess.
        self.assertGreaterEqual(
            session._CONNECT_ATTEMPT_BUDGET,
            4.0 * 4.1,
            "the budget must keep >=4x headroom over a measured healthy connect",
        )

    def test_an_exhausted_budget_raises_before_the_next_call(self):
        import time

        env = fake_winrt.FakeWinRTEnvironment()
        session = self._session(env)
        started = time.perf_counter() - (session._CONNECT_ATTEMPT_BUDGET + 1.0)

        with self.assertRaises(ConnectionError) as ctx:
            session._check_attempt_budget(started, "characteristics")

        self.assertIn("budget", str(ctx.exception))
        self.assertIn("characteristics", str(ctx.exception))

    def test_a_healthy_attempt_is_not_aborted(self):
        import time

        env = fake_winrt.FakeWinRTEnvironment()
        session = self._session(env)
        started = time.perf_counter()  # just began

        elapsed = session._check_attempt_budget(started, "characteristics")

        self.assertLess(elapsed, session._CONNECT_ATTEMPT_BUDGET)


if __name__ == "__main__":
    unittest.main()
