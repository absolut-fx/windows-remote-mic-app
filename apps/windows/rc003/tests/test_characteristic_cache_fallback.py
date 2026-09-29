"""Cold-start characteristic recovery — the fix for the post-reboot dead window.

Kept in its own module because the class it exercises
(``ble_transport_winrt.RC003BleSession._require_characteristic``) is reached
through a long connect() path, and the two branches that matter here — "the
UNCACHED query failed but the cached table has it" and "neither has it" — are
distinguished only by which cache mode the service answers.
"""

import asyncio
import logging
import unittest

from ovb_rc003 import ble_transport_winrt
from tests.fakes import fake_winrt
from tests.test_ble_transport_contract import _run


class CharacteristicCacheFallbackTests(unittest.TestCase):
    """A failed UNCACHED characteristic query must not throw the attempt away.

    Measured 2026-09-29: one post-reboot connect burned 22 s and 24 s on two
    attempts that both died on `characteristic step UNREACHABLE`, while the
    service step 44 ms earlier had already recovered the same way. The link
    only came up on the third attempt, 67 s after the bridge started — and every
    button press in that window is lost, because the press is transmitted over
    the BLE link that did not exist yet.
    """

    def setUp(self):
        super().setUp()
        # `_connect_session` reaches `asyncio.get_event_loop()`. In 3.12 that
        # raises when no loop is current, and whether one happens to be current
        # depends on test ORDER - this passed alone and errored in the full
        # discover. Own a loop rather than depend on a neighbour's, which is
        # the same rule XRBM-026 / EventLoopOwnershipRegressionTests documents.
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self.addCleanup(self._close_loop)

    def _close_loop(self):
        asyncio.set_event_loop(None)
        if not self._loop.is_closed():
            self._loop.close()

    def _service_returning(self, by_mode):
        """A service whose characteristic query answers per cache mode."""
        env = fake_winrt.FakeWinRTEnvironment()
        service = env.service

        async def query(cache_mode):
            return by_mode(cache_mode)

        service.get_characteristics_with_cache_mode_async = query
        return env

    def test_cached_table_recovers_what_the_uncached_query_lost(self):
        env = fake_winrt.FakeWinRTEnvironment()

        def by_mode(cache_mode):
            result_cls = fake_winrt.FakeGattCharacteristicsResult
            if cache_mode == fake_winrt.FakeBluetoothCacheMode.UNCACHED:
                return result_cls(fake_winrt.FakeGattCommunicationStatus.UNREACHABLE, [])
            return result_cls(
                fake_winrt.FakeGattCommunicationStatus.SUCCESS,
                list(env.service._characteristics.values()),
            )

        env = self._service_returning(by_mode)
        captured: list[str] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured.append(record.getMessage())

        cap = _Capture()
        logger = logging.getLogger("ovb_rc003.ble_transport_winrt")
        logger.addHandler(cap)
        logger.setLevel(logging.INFO)
        try:
            session, candidate = self._connect_session(env)
            _run(session.connect(candidate))
        finally:
            logger.removeHandler(cap)

        recoveries = [m for m in captured if "characteristic step fallback: recovered" in m]
        self.assertTrue(
            recoveries,
            "the cached table must be consulted and must recover the UUID; "
            f"captured: {captured!r}",
        )
        self.assertFalse(
            [m for m in captured if "absent from the cached GATT table" in m],
            "the fallback reported a miss while another mode had the UUID",
        )

    def test_a_miss_in_both_tables_still_raises_the_original_error(self):
        def by_mode(_cache_mode):
            return fake_winrt.FakeGattCharacteristicsResult(
                fake_winrt.FakeGattCommunicationStatus.UNREACHABLE, []
            )

        env = self._service_returning(by_mode)

        async def scenario():
            session, candidate = self._connect_session(env)
            await session.connect(candidate)

        with self.assertRaises(ConnectionError) as ctx:
            _run(scenario())

        # The fallback must not soften or relabel the failure: the caller sees
        # exactly the error it saw before the fallback existed. Asserted on the
        # integer because this fake cannot resolve the symbolic enum name -
        # the same limitation the contract test documents as "UNKNOWN(3)".
        self.assertIn("ATVV characteristic not found", str(ctx.exception))
        self.assertIn("(1)", str(ctx.exception))

    def _connect_session(self, env, on_pcm_frame=None):
        """Build a (session, candidate) pair the way the contract tests do.

        ``ConnectTests._connect_session`` is a helper, not a test - binding the
        unbound function to this case reuses it without re-running that whole
        class's 20-odd tests under this module.
        """
        from tests.test_ble_transport_contract import ConnectTests

        return ConnectTests._connect_session(
            self, env, on_pcm_frame=on_pcm_frame
        )


if __name__ == "__main__":
    unittest.main()
