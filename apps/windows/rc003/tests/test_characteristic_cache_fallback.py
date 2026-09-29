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


class CharacteristicCacheFallbackTests(_LoopOwningTestCase):
    """A failed UNCACHED characteristic query must not throw the attempt away.

    Measured 2026-09-29, one post-reboot connect:

        13:24:20  characteristic step UNREACHABLE (+14.0s) -> attempt died
        13:24:49  characteristic step UNREACHABLE (+12.2s) -> attempt died
        13:25:05  capabilities received      67 s after bridge start

    with the fallback live, the same boot recovered three consecutive
    characteristic failures in 48 ms, 32 ms and 4 ms.
    """

    def _require(self, env):
        winrt = env.build_winrt_modules()
        wanted = str(env.audio_characteristic.uuid)
        return self._run(
            ble_transport_winrt.RC003BleSession._require_characteristic(
                env.service, wanted, winrt
            )
        )

    def _env_answering(self, by_mode):
        env = fake_winrt.FakeWinRTEnvironment()

        async def query(cache_mode):
            return by_mode(cache_mode)

        env.service.get_characteristics_with_cache_mode_async = query
        return env

    def test_cached_table_recovers_what_the_uncached_query_lost(self):
        env = fake_winrt.FakeWinRTEnvironment()
        service = env.service

        def by_mode(cache_mode):
            if cache_mode == UNCACHED:
                return fake_winrt.FakeGattCharacteristicsResult(UNREACHABLE, [])
            return fake_winrt.FakeGattCharacteristicsResult(
                SUCCESS, list(service._characteristics.values())
            )

        env = self._env_answering(by_mode)
        captured = self._capture()

        found = self._require(env)

        self.assertIsNotNone(found, "the cached table should have supplied it")
        self.assertTrue(
            [m for m in captured if "characteristic step fallback: recovered" in m],
            f"the cached table must be consulted and must recover the UUID; "
            f"captured: {captured!r}",
        )
        self.assertFalse(
            [m for m in captured if "absent from the cached GATT table" in m],
            "the fallback reported a miss while another mode had the UUID",
        )

    def test_a_successful_uncached_query_is_unchanged(self):
        """No currently-working connect may change behaviour."""
        env = self._env_answering(
            lambda _mode: fake_winrt.FakeGattCharacteristicsResult(
                SUCCESS, list(env.service._characteristics.values())
            )
        )
        captured = self._capture()

        self.assertIsNotNone(self._require(env))
        self.assertFalse(
            [m for m in captured if "fallback" in m],
            f"the fallback must not run when UNCACHED succeeds: {captured!r}",
        )

    def test_a_miss_in_both_tables_still_raises_the_original_error(self):
        env = self._env_answering(
            lambda _mode: fake_winrt.FakeGattCharacteristicsResult(UNREACHABLE, [])
        )
        self._capture()

        with self.assertRaises(ConnectionError) as ctx:
            self._require(env)

        # Not softened or relabelled. Asserted on the integer because this fake
        # cannot resolve the symbolic enum name - the same limitation the
        # contract test documents as "UNKNOWN(3)".
        self.assertIn("ATVV characteristic not found", str(ctx.exception))
        self.assertIn("(1)", str(ctx.exception))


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
