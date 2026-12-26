"""Cold-start resilience in the BLE connect path.

The post-reboot dead window is a cold-transport flake that hits every GATT call
this path makes to the wire, and the steps were being repaired one at a time:

  * a failed UNCACHED *characteristic* query falls back to the cached GATT table
    (5ec443c) — measured to turn 12-14 s failures into 4-48 ms recoveries;
  * a failed CCCD *notification subscribe* is retried in place, because a write
    has no cached alternative to consult.

Both are tested by calling the unit under test directly - ``_require_characteristic``
needs a session (it reads the per-attempt cold flag) but not a ``connect()``, and
``_subscribe_notifications`` touches only the characteristic - so neither test
needs a device, and neither inherits the teardown discipline that comes with a
real connection. The full connect() path remains covered by
test_ble_transport_contract, which is where that discipline lives.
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


class _CacheModeAwareService:
    """A service whose answer depends on the cache mode it is asked with.

    The shared fake ignores ``cache_mode`` and always reports SUCCESS, which is
    why the fallback could not be tested against it: a test built on that fake
    would pass with the fallback deleted, because the *first* query would have
    returned the characteristic. This one refuses the wire query and answers the
    cached one, which is the shape measured on 2026-10-29.
    """

    def __init__(self, uncached_status, uncached, cached_status, cached):
        from tests.fakes.fake_winrt import (
            FakeGattCharacteristicsResult,
            FakeGattCommunicationStatus,
        )

        self._result = FakeGattCharacteristicsResult
        self._status = FakeGattCommunicationStatus
        self._answers = {
            UNCACHED: (uncached_status, uncached),
            CACHED: (cached_status, cached),
        }
        self.modes_asked: list[int] = []

    async def get_characteristics_with_cache_mode_async(self, cache_mode):
        self.modes_asked.append(cache_mode)
        status, characteristics = self._answers[cache_mode]
        return self._result(status, list(characteristics))


def _characteristic(characteristic_uuid):
    from tests.fakes.fake_winrt import FakeGattCharacteristic

    import uuid as _uuid

    return FakeGattCharacteristic(_uuid.UUID(characteristic_uuid), on_write=None)


class CharacteristicCacheFallbackTests(_LoopOwningTestCase):
    """A cold UNCACHED characteristic query falls back to the cached table.

    **Decision reversed 2026-10-29.** This class used to be
    ``CharacteristicCacheFallbackRemoved``: a tombstone asserting that
    ``bluetooth_cache_mode.CACHED`` never appeared in ``_require_characteristic``,
    left behind when 5ec443c was reverted by 383f75b. The reason for that revert
    was that a stale cache could hand back an outdated table and mis-subscribe
    silently. Three things answered it:

    1. the cache is refreshed on the same attempt - ``connect()`` calls the full
       uncached ``get_gatt_services_async()`` immediately before this, and in the
       2026-10-29 production logs that call succeeded with 9 services in ~110 ms
       on every failing attempt;
    2. a mis-subscribe cannot be silent - ``atvv_session`` rejects any CAPS
       payload that is not 16 kHz, and that gate is pinned below, in this file,
       because the safety of this fallback now depends on it;
    3. the cost was measured: six rotated bridge logs, 2026-09-27 -> 10-29,
       **4,714** ``ATVV characteristic not found ... (UNREACHABLE (1))``
       failures against **45** successful connects, and three days on which the
       remote never connected at all.

    Each test is built so that deleting the fallback, or asking the cache with
    the wrong mode, makes it fail.
    """

    def _session(self, env):
        return ble_transport_winrt.RC003BleSession(
            winrt=env.build_winrt_modules(),
            loop=self._loop,
            on_pcm_frame=lambda samples: None,
        )

    def _require(self, service, characteristic_uuid, env, session=None):
        # An instance, not the class: _require_characteristic reads and sets
        # ``_wire_is_cold`` on the session now.
        session = session or self._session(env)
        return self._run(
            session._require_characteristic(
                service, characteristic_uuid, env.build_winrt_modules()
            )
        )

    def test_a_cold_uncached_query_recovers_from_the_cached_table(self):
        env = fake_winrt.FakeWinRTEnvironment()
        wanted = "ab5e0002-5a21-4f05-bc7d-af01f617b664"
        service = _CacheModeAwareService(
            uncached_status=UNREACHABLE, uncached=[],
            cached_status=SUCCESS, cached=[_characteristic(wanted)],
        )
        captured = self._capture()

        result = self._require(service, wanted, env)

        self.assertEqual(wanted, str(result.uuid))
        self.assertEqual(
            [UNCACHED, CACHED], service.modes_asked,
            "the wire query must be tried first, then the cache - in that order",
        )
        self.assertTrue(
            [m for m in captured if "recovered from the CACHED GATT table" in m],
            f"a recovery must be visible in the log; captured: {captured!r}",
        )

    def test_a_healthy_connect_never_asks_the_cache(self):
        env = fake_winrt.FakeWinRTEnvironment()
        wanted = "ab5e0002-5a21-4f05-bc7d-af01f617b664"
        service = _CacheModeAwareService(
            uncached_status=SUCCESS, uncached=[_characteristic(wanted)],
            cached_status=SUCCESS, cached=[],
        )

        result = self._require(service, wanted, env)

        self.assertEqual(wanted, str(result.uuid))
        self.assertEqual(
            [UNCACHED], service.modes_asked,
            "a connect that already works must not change behaviour",
        )

    def test_an_incomplete_uncached_table_also_falls_back(self):
        """SUCCESS with the UUID missing is the 'incomplete cache' case.

        Distinct from UNREACHABLE - the transport answered - and it is the one
        the old code reported as 'status SUCCESS but returned [...]'.
        """
        env = fake_winrt.FakeWinRTEnvironment()
        wanted = "ab5e0002-5a21-4f05-bc7d-af01f617b664"
        service = _CacheModeAwareService(
            uncached_status=SUCCESS, uncached=[],
            cached_status=SUCCESS, cached=[_characteristic(wanted)],
        )

        result = self._require(service, wanted, env)

        self.assertEqual(wanted, str(result.uuid))

    def test_a_table_that_lacks_the_uuid_in_both_modes_still_raises(self):
        env = fake_winrt.FakeWinRTEnvironment()
        wanted = "ab5e0002-5a21-4f05-bc7d-af01f617b664"
        service = _CacheModeAwareService(
            uncached_status=UNREACHABLE, uncached=[],
            cached_status=UNREACHABLE, cached=[],
        )

        with self.assertRaises(ConnectionError) as ctx:
            self._require(service, wanted, env)

        message = str(ctx.exception)
        self.assertIn("ATVV characteristic not found", message)
        self.assertIn("uncached", message)
        self.assertIn("cached", message)

    def test_access_denied_does_not_consult_the_cache(self):
        """A permission verdict is not something a cache read can cure.

        Answering it from the cache would subscribe to characteristics this
        process is not allowed to write, and the failure would resurface later
        as a silent one - the exact trade this fallback is not allowed to make.
        """
        env = fake_winrt.FakeWinRTEnvironment()
        wanted = "ab5e0002-5a21-4f05-bc7d-af01f617b664"
        denied = fake_winrt.FakeGattCommunicationStatus.ACCESS_DENIED
        service = _CacheModeAwareService(
            uncached_status=denied, uncached=[],
            cached_status=SUCCESS, cached=[_characteristic(wanted)],
        )

        with self.assertRaises(ConnectionError):
            self._require(service, wanted, env)

        self.assertEqual(
            [UNCACHED], service.modes_asked,
            "ACCESS_DENIED must not be papered over with a cached table",
        )

    def test_a_cold_wire_reads_the_cache_first_and_skips_the_wire(self):
        """The half that actually rescues the connect.

        A fallback that only runs *after* each 7.7 s timeout rescues every call
        and still loses the attempt: three lookups at 7.7 s each is ~23 s against
        a 20 s budget. Once the wire has answered UNREACHABLE, the remaining
        lookups must not ask it again.
        """
        env = fake_winrt.FakeWinRTEnvironment()
        wanted = "ab5e0002-5a21-4f05-bc7d-af01f617b664"
        service = _CacheModeAwareService(
            uncached_status=UNREACHABLE, uncached=[],
            cached_status=SUCCESS, cached=[_characteristic(wanted)],
        )
        session = self._session(env)
        session._wire_is_cold = True

        result = self._require(service, wanted, env, session=session)

        self.assertEqual(wanted, str(result.uuid))
        self.assertEqual(
            [CACHED], service.modes_asked,
            "a cold wire must not be asked again inside the same attempt",
        )

    def test_a_cold_wire_still_asks_the_wire_when_the_cache_cannot_answer(self):
        """Cold is a preference, not a refusal: the error must name the device."""
        env = fake_winrt.FakeWinRTEnvironment()
        wanted = "ab5e0002-5a21-4f05-bc7d-af01f617b664"
        service = _CacheModeAwareService(
            uncached_status=SUCCESS, uncached=[_characteristic(wanted)],
            cached_status=SUCCESS, cached=[],
        )
        session = self._session(env)
        session._wire_is_cold = True

        result = self._require(service, wanted, env, session=session)

        self.assertEqual(wanted, str(result.uuid))
        self.assertEqual([CACHED, UNCACHED], service.modes_asked)

    def test_an_unreachable_wire_marks_the_attempt_cold(self):
        env = fake_winrt.FakeWinRTEnvironment()
        wanted = "ab5e0002-5a21-4f05-bc7d-af01f617b664"
        service = _CacheModeAwareService(
            uncached_status=UNREACHABLE, uncached=[],
            cached_status=UNREACHABLE, cached=[],
        )
        session = self._session(env)

        with self.assertRaises(ConnectionError):
            self._require(service, wanted, env, session=session)

        self.assertTrue(
            session._wire_is_cold,
            "a UNREACHABLE wire must be remembered for the rest of the attempt",
        )

    def test_a_healthy_wire_never_sets_the_cold_flag(self):
        env = fake_winrt.FakeWinRTEnvironment()
        wanted = "ab5e0002-5a21-4f05-bc7d-af01f617b664"
        service = _CacheModeAwareService(
            uncached_status=SUCCESS, uncached=[_characteristic(wanted)],
            cached_status=SUCCESS, cached=[],
        )
        session = self._session(env)

        self._require(service, wanted, env, session=session)

        self.assertFalse(session._wire_is_cold)

    def test_the_caps_gate_that_makes_the_fallback_safe_still_rejects_8khz(self):
        """The dependency that licenses the fallback above.

        ``atvv_session.handle_control`` already has its own test for this; it is
        repeated here in miniature so that the two facts sit in one file. If
        this gate is ever removed, a cached table that hands back the wrong
        characteristic stops failing loudly, and the fallback becomes the silent
        mis-subscribe the 2026-09-29 revert was afraid of.
        """
        from ovb_rc003 import atvv_session, atvv_protocol

        session = atvv_session.ATVVSession()
        # version 0x0100, codecs=0x01 (8 kHz only), interaction=0x03,
        # frame_size=120. The protocol derives sample_rate from the codec.
        eight_khz = bytes([atvv_protocol.OPCODE_CAPS, 0x01, 0x00, 0x01, 0x03, 0x00, 0x78])
        with self.assertRaises(atvv_session.UnsupportedSampleRateError):
            session.handle_control(eight_khz)

        sixteen_khz = bytes([atvv_protocol.OPCODE_CAPS, 0x01, 0x00, 0x03, 0x03, 0x00, 0x78])
        event = session.handle_control(sixteen_khz)
        self.assertEqual(16000.0, event.capabilities.sample_rate)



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
        # The ceiling is measured from the last call that proved the LINK works,
        # so a stalled attempt has to have no progress to be abandoned at all.
        session._last_wire_progress = started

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

    def test_a_wire_success_resets_the_budget(self):
        """The 2026-10-29 cold connect, as a rule.

        Measured: the audio CCCD write SUCCEEDED at 16:22:22 after 27.7 s of an
        attempt whose budget was 20 s, and the attempt was thrown away 23 ms
        later. The remaining work never ran and the next attempt - 6 s of
        backoff later - connected in 1.5 s, so a present device cost ~35 s.
        A success is proof the link is up; it must buy the attempt more time.
        """
        import time

        env = fake_winrt.FakeWinRTEnvironment()
        session = self._session(env)
        started = time.perf_counter() - (session._CONNECT_ATTEMPT_BUDGET + 7.7)

        session._note_wire_progress()

        # Must not raise: 27.7 s into the attempt, but the link just answered.
        elapsed = session._check_attempt_budget(started, "cccd")
        self.assertGreater(elapsed, session._CONNECT_ATTEMPT_BUDGET)

    def test_the_cache_answer_does_not_reset_the_budget(self):
        """A cache-served characteristic is not progress.

        The CACHED path answers while the link is dead - that is the point of
        it. Counting it as progress would let a doomed attempt reset its own
        budget forever, which is the 55 s grind the budget exists to stop.
        """
        import time

        env = fake_winrt.FakeWinRTEnvironment()
        session = self._session(env)
        started = time.perf_counter() - (session._CONNECT_ATTEMPT_BUDGET + 1.0)
        session._last_wire_progress = started

        service = _CacheModeAwareService(
            uncached_status=UNREACHABLE, uncached=[],
            cached_status=SUCCESS,
            cached=[_characteristic("ab5e0002-5a21-4f05-bc7d-af01f617b664")],
        )
        session._wire_is_cold = True
        got = self._run(
            session._require_characteristic(
                service,
                "ab5e0002-5a21-4f05-bc7d-af01f617b664",
                env.build_winrt_modules(),
            )
        )
        self.assertIsNotNone(got, "the cached path should have answered")
        # ... and the budget clock must not have moved.
        self.assertEqual(session._last_wire_progress, started)

    def test_a_doomed_attempt_still_trips_the_budget(self):
        """No wire success ever arrives, so the attempt is still capped."""
        import time

        env = fake_winrt.FakeWinRTEnvironment()
        session = self._session(env)
        started = time.perf_counter() - (session._CONNECT_ATTEMPT_BUDGET + 3.0)
        session._last_wire_progress = started

        with self.assertRaises(ConnectionError):
            session._check_attempt_budget(started, "cccd")


if __name__ == "__main__":
    unittest.main()
