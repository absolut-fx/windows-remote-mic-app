"""Exercises advertisement_watcher with fake WinRT modules and a fake clock -
no real BLE radio, no real adapter, no hardware.

Two properties get the most attention here, because they are the two that make
this module safe to ship without hardware validation:

1. **The name filter is the shared identity predicate**, not a second copy of
   it. A watcher that fires for a device the connect path refuses (or the
   reverse) is worse than no watcher, and two copies of a rule always drift.
2. **A waking device cannot make the retry loop spin.** A device that has just
   woken advertises in a burst; forwarding every match, or letting one match
   shorten more than one sleep, would defeat the exponential backoff exactly
   when the radio is least able to connect.
"""

import asyncio
import logging
import unittest

from ovb_rc003 import advertisement_watcher, device_profile, identity
from ovb_rc003.advertisement_watcher import (
    DEFAULT_QUIET_SECONDS,
    AdvertisementWake,
    AdvertisementWatcherUnavailableError,
    Rc003AdvertisementWatcher,
    ScanningWake,
    WatcherModules,
    advertised_address,
    advertised_name,
)

RC003_NAME = "MI RC"
OTHER_NAME = "JBL Flip 5"
RC003_ADDRESS = 0xA1B2C3D4E5F6
OTHER_ADDRESS = 0x112233445566


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _FakeToken:
    """Stands in for winrt's ``EventRegistrationToken``.

    The real token is an opaque value that only its own ``add_received`` can
    produce, and ``remove_received`` refuses anything else. Modelling that is
    the point: a fake that accepted the handler would let a regression to
    ``remove_received(self._handler)`` pass the suite.
    """

    def __init__(self, handler):
        self.handler = handler


class _FakeScanningMode:
    PASSIVE = 0
    ACTIVE = 1


class _FakeWatcher:
    """A stand-in whose *subscription surface matches the real class*.

    winrt 3.x projects ``received`` as ``add_received``/``remove_received``
    methods, and ``remove_received`` takes the **token** that ``add_received``
    returned. An earlier version of this fake instead offered
    ``self.received = _FakeEvent()`` with ``__iadd__``/``__isub__``, which is
    the abandoned winrt 1.x shape.

    That fake is why ``watcher.received += handler`` shipped and why the wake
    signal never existed on a real machine: the module was verified against a
    double that satisfied a contract the shipped object does not. So this
    class deliberately has **no** ``received`` attribute and no ``+=``, and
    ``remove_received`` raises ``TypeError`` for anything that is not a token
    this watcher issued. Do not add an attribute the real object lacks.
    """

    def __init__(self):
        self.scanning_mode = None
        self.start_calls = 0
        self.stop_calls = 0
        self._handlers = []
        self.remove_calls = []

    # --- the surface BluetoothLEAdvertisementWatcher actually exposes ---

    def add_received(self, handler):
        self._handlers.append(handler)
        return _FakeToken(handler)

    def remove_received(self, token):
        if not isinstance(token, _FakeToken):
            raise TypeError(
                "must be _FakeToken, not %s" % type(token).__name__
            )
        self._handlers.remove(token.handler)
        self.remove_calls.append(token)

    def start(self):
        self.start_calls += 1

    def stop(self):
        self.stop_calls += 1

    # --- test affordances; NOT part of the real API ---

    def fire_received(self, args):
        for handler in list(self._handlers):
            handler(object(), args)

    @property
    def received_handler_count(self):
        return len(self._handlers)


class _FakeAdvertisement:
    def __init__(self, local_name):
        self.local_name = local_name


class _FakeArgs:
    def __init__(
        self,
        local_name,
        bluetooth_address=None,
        advertisement_type=0,
    ):
        self.advertisement = _FakeAdvertisement(local_name)
        self.bluetooth_address = bluetooth_address
        self.advertisement_type = advertisement_type


class _FakeClock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _make_watcher(**kwargs):
    """A watcher wired to a fake radio, plus the pieces a test needs to drive it."""
    created = []

    def factory():
        watcher = _FakeWatcher()
        created.append(watcher)
        return watcher

    modules = WatcherModules(
        advertisement_watcher=factory, scanning_mode=_FakeScanningMode
    )
    names = []
    watcher = Rc003AdvertisementWatcher(
        on_advertisement=names.append, winrt=modules, **kwargs
    )
    return watcher, created, names


class NameFilterTests(unittest.TestCase):
    def test_a_matching_advertisement_fires_the_callback(self):
        watcher, created, names = _make_watcher()
        watcher.start()
        created[0].fire_received(_FakeArgs(RC003_NAME))
        self.assertEqual(names, [RC003_NAME])
        self.assertEqual(watcher.matches_seen, 1)

    def test_a_non_matching_name_does_not_fire(self):
        watcher, created, names = _make_watcher()
        watcher.start()
        created[0].fire_received(_FakeArgs(OTHER_NAME))
        self.assertEqual(names, [])
        self.assertEqual(watcher.advertisements_seen, 1)
        self.assertEqual(watcher.matches_seen, 0)

    def test_the_filter_is_exactly_the_shared_identity_predicate(self):
        """Every name the identity predicate accepts, the watcher must accept;
        every name it rejects, the watcher must reject.

        Asserted behaviourally rather than by checking the import, so a future
        edit that inlines a second copy of the rule fails here.
        """
        candidates = sorted(device_profile.BLUETOOTH_NAMES) + [
            RC003_NAME,
            RC003_NAME.lower(),
            f"  {RC003_NAME}  ",
            OTHER_NAME,
            "",
            "mi rc pro",
            "小米蓝牙语音遥控器 2",
        ]
        for name in candidates:
            with self.subTest(name=name):
                watcher, created, fired = _make_watcher()
                watcher.start()
                created[0].fire_received(_FakeArgs(name))
                self.assertEqual(
                    fired,
                    [name] if identity.matches_rc003_name(name) else [],
                    f"watcher and identity.matches_rc003_name disagree on {name!r}",
                )

    def test_advertised_name_tolerates_a_missing_advertisement(self):
        self.assertEqual(advertised_name(object()), "")

    def test_advertised_name_tolerates_a_missing_local_name(self):
        args = _FakeArgs(None)
        self.assertEqual(advertised_name(args), "")

    def test_advertised_name_tolerates_an_empty_local_name(self):
        self.assertEqual(advertised_name(_FakeArgs("")), "")


class PairedAddressWakeTests(unittest.TestCase):
    """The 2026-12-25 wake burst is a *directed* advertisement with an empty
    local name. The name filter matched 0 of ~100 of them; the paired address
    is what makes the wake visible."""

    def test_a_directed_unnamed_advertisement_from_the_paired_address_fires(self):
        watcher, created, names = _make_watcher(
            remote_address=lambda: RC003_ADDRESS
        )
        watcher.start()
        created[0].fire_received(
            _FakeArgs(
                "",
                bluetooth_address=RC003_ADDRESS,
                advertisement_type=1,
            )
        )
        self.assertEqual(names, [""])
        self.assertEqual(watcher.matches_seen, 1)
        self.assertEqual(watcher.notifications_fired, 1)

    def test_an_unnamed_advertisement_from_another_address_does_not_fire(self):
        watcher, created, names = _make_watcher(
            remote_address=lambda: RC003_ADDRESS
        )
        watcher.start()
        created[0].fire_received(
            _FakeArgs(
                "",
                bluetooth_address=OTHER_ADDRESS,
                advertisement_type=1,
            )
        )
        self.assertEqual(names, [])
        self.assertEqual(watcher.matches_seen, 0)

    def test_without_a_known_paired_address_only_names_match(self):
        watcher, created, names = _make_watcher(remote_address=lambda: None)
        watcher.start()
        created[0].fire_received(
            _FakeArgs(
                "",
                bluetooth_address=RC003_ADDRESS,
                advertisement_type=1,
            )
        )
        self.assertEqual(names, [])
        self.assertEqual(watcher.matches_seen, 0)

    def test_the_address_is_read_at_match_time_not_at_construction(self):
        """The watcher is built before the first discovery supplies the
        address, so a provider that starts empty must start working later."""
        known = {"address": None}
        watcher, created, names = _make_watcher(
            remote_address=lambda: known["address"]
        )
        watcher.start()
        directed = _FakeArgs(
            "", bluetooth_address=RC003_ADDRESS, advertisement_type=1
        )
        created[0].fire_received(directed)
        self.assertEqual(names, [])
        known["address"] = RC003_ADDRESS
        created[0].fire_received(directed)
        self.assertEqual(names, [""])

    def test_a_burst_of_directed_wakes_fires_once(self):
        clock = _FakeClock()
        watcher, created, names = _make_watcher(
            clock=clock, remote_address=lambda: RC003_ADDRESS
        )
        watcher.start()
        for _ in range(10):
            created[0].fire_received(
                _FakeArgs(
                    "",
                    bluetooth_address=RC003_ADDRESS,
                    advertisement_type=1,
                )
            )
            clock.advance(0.1)
        self.assertEqual(names, [""])
        self.assertEqual(watcher.notifications_fired, 1)

    def test_a_raising_address_provider_still_allows_name_matching(self):
        def boom():
            raise RuntimeError("no discovery yet")

        watcher, created, names = _make_watcher(remote_address=boom)
        watcher.start()
        created[0].fire_received(_FakeArgs(RC003_NAME))
        self.assertEqual(names, [RC003_NAME])

    def test_advertised_address_tolerates_missing_or_invalid_fields(self):
        self.assertIsNone(advertised_address(object()))
        self.assertIsNone(advertised_address(_FakeArgs(RC003_NAME)))
        self.assertIsNone(advertised_address(_FakeArgs("", bluetooth_address=0)))
        self.assertIsNone(
            advertised_address(_FakeArgs("", bluetooth_address="C05D39C2C9C3"))
        )
        self.assertEqual(
            advertised_address(
                _FakeArgs("", bluetooth_address=RC003_ADDRESS)
            ),
            RC003_ADDRESS,
        )


class StartStopTests(unittest.TestCase):
    def test_start_uses_active_scanning(self):
        """PASSIVE would not request the scan response, which is where the local
        name normally lives - the name filter would then silently match nothing,
        which is indistinguishable from "the device is asleep"."""
        watcher, created, _ = _make_watcher()
        watcher.start()
        self.assertEqual(created[0].scanning_mode, _FakeScanningMode.ACTIVE)

    def test_start_subscribes_and_starts_the_radio(self):
        watcher, created, _ = _make_watcher()
        watcher.start()
        self.assertEqual(created[0].received_handler_count, 1)
        self.assertEqual(created[0].start_calls, 1)
        self.assertTrue(watcher.running)

    def test_stop_unsubscribes_and_stops_the_radio(self):
        watcher, created, _ = _make_watcher()
        watcher.start()
        watcher.stop()
        self.assertEqual(created[0].received_handler_count, 0)
        self.assertEqual(created[0].stop_calls, 1)
        self.assertFalse(watcher.running)

    def test_start_is_idempotent(self):
        watcher, created, _ = _make_watcher()
        watcher.start()
        watcher.start()
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].received_handler_count, 1)
        self.assertEqual(created[0].start_calls, 1)

    def test_stop_is_safe_when_never_started(self):
        watcher, _created, _ = _make_watcher()
        watcher.stop()  # must not raise
        self.assertFalse(watcher.running)

    def test_a_raising_callback_does_not_escape_into_the_winrt_dispatcher(self):
        """The callback runs on a WinRT thread; an exception escaping there is
        swallowed by the projection and takes the watcher down silently."""
        def boom(_name):
            raise RuntimeError("callback exploded")

        created = []

        def factory():
            watcher = _FakeWatcher()
            created.append(watcher)
            return watcher

        modules = WatcherModules(
            advertisement_watcher=factory, scanning_mode=_FakeScanningMode
        )
        watcher = Rc003AdvertisementWatcher(on_advertisement=boom, winrt=modules)
        watcher.start()
        created[0].fire_received(_FakeArgs(RC003_NAME))  # must not raise
        self.assertEqual(watcher.notifications_fired, 1)


class EdgeTriggerTests(unittest.TestCase):
    """A waking device advertises in a burst. Only the first match may fire."""

    def test_a_burst_of_matches_fires_once(self):
        clock = _FakeClock()
        watcher, created, names = _make_watcher(clock=clock)
        watcher.start()
        for _ in range(5):
            created[0].fire_received(_FakeArgs(RC003_NAME))
            clock.advance(0.2)
        self.assertEqual(names, [RC003_NAME])
        self.assertEqual(watcher.matches_seen, 5)
        self.assertEqual(watcher.notifications_fired, 1)

    def test_a_match_after_the_quiet_window_fires_again(self):
        clock = _FakeClock()
        watcher, created, names = _make_watcher(clock=clock)
        watcher.start()
        created[0].fire_received(_FakeArgs(RC003_NAME))
        clock.advance(DEFAULT_QUIET_SECONDS + 0.1)
        created[0].fire_received(_FakeArgs(RC003_NAME))
        self.assertEqual(names, [RC003_NAME, RC003_NAME])
        self.assertEqual(watcher.notifications_fired, 2)

    def test_a_non_matching_burst_does_not_open_the_quiet_window(self):
        """Only matches may move the edge clock, or a noisy room would keep
        resetting it and the real wake would be swallowed."""
        clock = _FakeClock()
        watcher, created, names = _make_watcher(clock=clock)
        watcher.start()
        created[0].fire_received(_FakeArgs(RC003_NAME))
        for _ in range(5):
            created[0].fire_received(_FakeArgs(OTHER_NAME))
            clock.advance(0.2)
        clock.advance(DEFAULT_QUIET_SECONDS)
        created[0].fire_received(_FakeArgs(RC003_NAME))
        self.assertEqual(names, [RC003_NAME, RC003_NAME])


class WakePrimitiveTests(unittest.TestCase):
    def test_a_signal_during_the_sleep_returns_early(self):
        async def scenario():
            loop = asyncio.get_running_loop()
            wake = AdvertisementWake(loop)

            async def notifier():
                await asyncio.sleep(0.01)
                wake.notify()

            asyncio.ensure_future(notifier())
            started = loop.time()
            await wake.sleep(10.0)
            return loop.time() - started, wake.early_returns

        elapsed, early = _run(scenario())
        self.assertLess(elapsed, 1.0)
        self.assertEqual(early, 1)

    def test_a_signal_that_arrived_before_the_sleep_still_returns_early(self):
        """The case that matters most: the device advertises *while a connect
        attempt is still running*, so by the time the loop reaches the sleep the
        signal is already there. Clearing the latch before waiting would discard
        exactly the notification this module exists to deliver."""
        async def scenario():
            loop = asyncio.get_running_loop()
            wake = AdvertisementWake(loop)
            wake.notify()
            await asyncio.sleep(0)  # let the scheduled set() land
            started = loop.time()
            await wake.sleep(10.0)
            return loop.time() - started, wake.early_returns

        elapsed, early = _run(scenario())
        self.assertLess(elapsed, 1.0)
        self.assertEqual(early, 1)

    def test_one_signal_shortens_exactly_one_sleep(self):
        """The anti-spin property. Combined with the edge trigger, a waking
        device can shorten at most one sleep, so the loop cannot spin."""
        async def scenario():
            loop = asyncio.get_running_loop()
            wake = AdvertisementWake(loop)
            wake.notify()
            await asyncio.sleep(0)
            first = loop.time()
            await wake.sleep(10.0)
            first_elapsed = loop.time() - first
            second = loop.time()
            await wake.sleep(0.05)
            return first_elapsed, loop.time() - second, wake.early_returns

        first_elapsed, second_elapsed, early = _run(scenario())
        self.assertLess(first_elapsed, 1.0, "the latched signal must return early")
        self.assertGreaterEqual(
            second_elapsed, 0.04, "the consumed signal must not shorten a second sleep"
        )
        self.assertEqual(early, 1)

    def test_without_a_signal_the_full_delay_is_waited(self):
        async def scenario():
            loop = asyncio.get_running_loop()
            wake = AdvertisementWake(loop)
            started = loop.time()
            await wake.sleep(0.05)
            return loop.time() - started, wake.early_returns

        elapsed, early = _run(scenario())
        self.assertGreaterEqual(elapsed, 0.04)
        self.assertEqual(early, 0)

    def test_notify_is_safe_from_another_thread(self):
        """The watcher's callback runs on a WinRT thread, not the loop's."""
        import threading

        async def scenario():
            loop = asyncio.get_running_loop()
            wake = AdvertisementWake(loop)
            thread = threading.Thread(target=wake.notify)
            thread.start()
            thread.join()
            started = loop.time()
            await wake.sleep(10.0)
            return loop.time() - started, wake.early_returns

        elapsed, early = _run(scenario())
        self.assertLess(elapsed, 1.0)
        self.assertEqual(early, 1)


class LoggingTests(unittest.TestCase):
    def test_the_first_match_is_logged_once(self):
        import io

        stream = io.StringIO()
        logger = logging.getLogger("test.advertisement_watcher")
        logger.handlers = [logging.StreamHandler(stream)]
        logger.setLevel(logging.INFO)

        clock = _FakeClock()
        watcher, created, _ = _make_watcher(clock=clock, logger=logger)
        watcher.start()
        created[0].fire_received(_FakeArgs(RC003_NAME))
        created[0].fire_received(_FakeArgs(RC003_NAME))

        output = stream.getvalue()
        self.assertEqual(output.count("RC003 is awake"), 1)
        self.assertIn(RC003_NAME, output)


class _RecordingWake:
    def __init__(self):
        self.calls = 0

    async def sleep(self, delay):
        self.calls += 1
        await asyncio.sleep(0)


class ScanningWakeTests(unittest.TestCase):
    """The scan is bounded by the *link*, not by the wait, and a missing wake is
    never fatal - both are what keep this an addition to the timer rather than a
    dependency on it."""

    def test_the_scan_is_fresh_every_cycle_and_running_across_the_attempt(self):
        """Two properties, both load-bearing.

        * **Fresh**: ``sleep`` restarts the scan every cycle. ``start()`` alone is
          a no-op when the wrapper already believes it is running, and nothing
          subscribes to the watcher's ``stopped`` event, so a scan the radio
          aborted would stay dead for the life of the process, silently. The
          pre-fix per-sleep stop/start was accidentally self-healing.
        * **Running across the attempt**: the scan must outlive the sleep,
          because the connect attempt that follows is the window the
          early-return latch exists for.

        Fails on the pre-2026-09-27 code, where ``sleep`` stopped the watcher in
        its ``finally``: ``running`` was False entering the next attempt.
        """

        async def scenario():
            watcher, created, _ = _make_watcher()
            inner = _RecordingWake()
            scanning = ScanningWake(watcher, inner)
            scanning.link_state(False)      # before attempt #1
            await scanning.sleep(0.01)      # the sleep that followed it
            scanning.link_state(False)      # before attempt #2
            # ``_make_watcher``'s factory mints a NEW fake per ``start()``, so
            # ``len(created)`` is the count of fresh scans and the per-fake call
            # counts only ever reach 1. Measure the property, not a fake's tally.
            mid = (
                len(created),                            # fresh scans created
                sum(f.stop_calls for f in created),      # old scans stopped
                watcher.running,
            )
            scanning.link_state(True)       # attempt #2 succeeded
            return created, inner, watcher, mid

        created, inner, watcher, mid = _run(scenario())
        self.assertEqual(inner.calls, 1)
        self.assertEqual(
            mid, (2, 1, True),
            "a fresh scan must be created for every cycle, and it must still be "
            "running when the next attempt begins",
        )
        # One stop for the restart, one for the link coming up.
        self.assertEqual(sum(f.stop_calls for f in created), 2)
        self.assertFalse(watcher.running)

    def test_a_never_reported_link_still_restarts_every_cycle(self):
        """``link_state`` is optional, so a caller that never reports it must
        still get a self-healing scan rather than one that can silently die.

        Guards the other direction of the same regression: if someone drops the
        restart to "start only once", this and the test above go red together.
        """

        async def scenario():
            watcher, created, _ = _make_watcher()
            scanning = ScanningWake(watcher, _RecordingWake())
            await scanning.sleep(0.01)
            await scanning.sleep(0.01)
            return created, watcher

        created, watcher = _run(scenario())
        self.assertEqual(len(created), 2, "one fresh scan per cycle")
        # One stop, not two: the first wait's stop is a no-op because nothing was
        # running yet. That is the "safe to call when not running" contract.
        self.assertEqual(sum(f.stop_calls for f in created), 1)
        self.assertTrue(watcher.running)

    def test_it_logs_what_the_scan_saw_each_cycle(self):
        """The instrument that was missing on 2026-09-27.

        The scan produced no match for five minutes and *neither log could say
        whether it had seen a single advertisement*. The two candidate causes
        are different bugs, and this line tells them apart:

            advertisements flat                  -> the scan is dead
            advertisements growing, matches flat -> the filter/name is wrong
            matches growing, notifications flat  -> the edge trigger is stuck

        Drives a wake that mutates the counters mid-wait, so the logged delta is
        a real number rather than a hard-coded zero.
        """
        import io

        stream = io.StringIO()
        logger = logging.getLogger("test.advertisement_watcher.counters")
        logger.handlers = [logging.StreamHandler(stream)]
        logger.setLevel(logging.INFO)
        logger.propagate = False

        class _CountingWake:
            """Stands in for the WinRT callback thread: the counters move while
            the loop is waiting, which is the only way the delta is non-zero."""

            def __init__(self, target):
                self._target = target

            async def sleep(self, delay):
                self._target.advertisements_seen += 4
                self._target.matches_seen += 1
                await asyncio.sleep(0)

        async def scenario():
            watcher, _created, _ = _make_watcher()
            scanning = ScanningWake(watcher, _CountingWake(watcher), logger=logger)
            await scanning.sleep(0.01)
            return watcher

        watcher = _run(scenario())
        text = stream.getvalue()
        self.assertIn("advertisement scan this wait:", text)
        self.assertIn("advertisements=+4", text)
        self.assertIn("matches=+1", text)
        self.assertIn("notifications=+0", text)
        self.assertEqual(watcher.advertisements_seen, 4)

    def test_it_degrades_to_a_plain_sleep_when_the_watcher_cannot_start(self):
        class _RefusingWatcher:
            """A radio that refuses to start. ``start()`` raises before the
            module can mark itself running, so ``remove_received`` is never
            reached — but the subscription surface is modelled anyway, because
            a fake that is *missing* it would hide a wrong call shape."""

            def __init__(self):
                self.scanning_mode = None

            def add_received(self, handler):
                return _FakeToken(handler)

            def remove_received(self, token):  # pragma: no cover - unreached
                pass

            def start(self):
                raise AdvertisementWatcherUnavailableError("no radio")

            def stop(self):  # pragma: no cover - never reached
                pass

        modules = WatcherModules(
            advertisement_watcher=_RefusingWatcher, scanning_mode=_FakeScanningMode
        )
        watcher = Rc003AdvertisementWatcher(
            on_advertisement=lambda _name: None, winrt=modules
        )
        inner = _RecordingWake()
        scanning = ScanningWake(watcher, inner)

        _run(scanning.sleep(0.01))  # must not raise
        self.assertEqual(inner.calls, 1)

    def test_the_unavailable_warning_is_logged_once_across_retries(self):
        """A 60 s retry cadence would otherwise turn one unavailable adapter
        into a log flood."""
        import io

        stream = io.StringIO()
        logger = logging.getLogger("test.advertisement_watcher.unavailable")
        logger.handlers = [logging.StreamHandler(stream)]
        logger.setLevel(logging.WARNING)

        class _RefusingWatcher:
            """A radio that refuses to start. ``start()`` raises before the
            module can mark itself running, so ``remove_received`` is never
            reached — but the subscription surface is modelled anyway, because
            a fake that is *missing* it would hide a wrong call shape."""

            def __init__(self):
                self.scanning_mode = None

            def add_received(self, handler):
                return _FakeToken(handler)

            def remove_received(self, token):  # pragma: no cover - unreached
                pass

            def start(self):
                raise AdvertisementWatcherUnavailableError("no radio")

            def stop(self):  # pragma: no cover - never reached
                pass

        modules = WatcherModules(
            advertisement_watcher=_RefusingWatcher, scanning_mode=_FakeScanningMode
        )
        watcher = Rc003AdvertisementWatcher(
            on_advertisement=lambda _name: None, winrt=modules
        )
        scanning = ScanningWake(watcher, _RecordingWake(), logger=logger)

        async def scenario():
            for _ in range(3):
                await scanning.sleep(0.01)

        _run(scenario())
        self.assertEqual(
            stream.getvalue().count("advertisement watcher unavailable"), 1
        )


class RealWinRTProjectionTests(unittest.TestCase):
    """The only tests here that touch the *real* winrt package.

    Every other test in this file injects ``WatcherModules`` built from the
    fakes above, which are importable by construction. That is the right
    default - it keeps the module testable with no radio - but it means the
    suite could not observe that the real projection was not installed.

    Measured 2026-09-27: it was not. ``requirements.txt`` pinned seven winrt
    projections and not ``Bluetooth.Advertisement``, so ``_import_winrt()``
    raised on every real machine while these tests stayed green. The caller
    logs that as a WARNING and degrades to the reconnect timer:

        advertisement watcher unavailable (winrt advertisement packages are
        not installed; the wake signal is unavailable and the reconnect timer
        stays in charge)

    The consequence, from the same logon: 18 connect attempts at ~75 s
    intervals over 21 minutes, every one of them blind. A press in that window
    delivers no frame and shows no panel - the reported "cold start".

    These tests FAIL when the projection is absent. That is deliberate.
    Absence is not a reason to skip; it is a broken environment, and a skip is
    precisely the shape that hid this.
    """

    def test_the_real_winrt_advertisement_projection_imports(self):
        modules = advertisement_watcher._import_winrt()
        self.assertIsNotNone(modules.advertisement_watcher)
        self.assertIsNotNone(modules.scanning_mode)

    def test_the_real_projection_is_the_winrt_c_type_not_a_stand_in(self):
        """Distinguishes "it imported" from "it imported the real thing".

        A module-level stub, a vendored shim or one of this file's own fakes
        would all satisfy the test above. What a stand-in cannot answer by
        accident is that the object is a **C extension projection**: winrt's
        generated types are instances of the ``winrt._winrt.IInspectable_Static``
        metaclass, whereas any Python stub — however carefully shaped — has
        ``type`` for a metaclass.

        **Do not assert an exact ``__module__`` here.** An earlier version of
        this test asserted ``__module__ == "_winrt"``, which was measured on
        one interpreter and is not a property of the package. Measured
        2026-09-27, both venvs on this machine hold the identical
        ``winrt-Windows.Devices.Bluetooth.Advertisement 3.2.1`` and disagree:

        | interpreter | ``__module__`` |
        |---|---|
        | 3.11.15 (the runtime venv the bridge uses) | ``_winrt`` |
        | 3.12.8 (this seam venv) | ``winrt._winrt_windows_devices_bluetooth_advertisement`` |

        The module name is compiled into the per-ABI ``.pyd``, so it tracks the
        Python minor version, not the winrt release. An exact match would pass
        in one venv and fail in the other — a guard that depends on which
        interpreter you happen to run. The metaclass is stable across both, so
        that is what is asserted; ``"_winrt" in __module__`` is kept as a
        secondary signal because both real spellings contain it and a stub
        defined in the namespace package (``winrt.windows.devices.bluetooth.
        advertisement``) does not.
        """

        modules = advertisement_watcher._import_winrt()
        self.assertIsNot(modules.advertisement_watcher, _FakeWatcher)
        self.assertIsNot(modules.scanning_mode, _FakeScanningMode)
        self.assertEqual(
            modules.advertisement_watcher.__name__, "BluetoothLEAdvertisementWatcher"
        )
        # The discriminator: a C projection's metaclass, not `type`.
        self.assertEqual(type(modules.advertisement_watcher).__module__, "winrt._winrt")
        self.assertEqual(type(modules.advertisement_watcher).__name__, "IInspectable_Static")
        self.assertIn("_winrt", modules.advertisement_watcher.__module__)
        for attr in ("scanning_mode", "start", "stop"):
            self.assertTrue(hasattr(modules.advertisement_watcher, attr), attr)
        self.assertTrue(hasattr(modules.scanning_mode, "ACTIVE"))

    def test_the_real_class_subscribes_the_way_the_module_subscribes(self):
        """The API contract the module's subscription depends on.

        ``Rc003AdvertisementWatcher`` calls ``add_received`` and then
        ``remove_received`` **with the returned token**. This asserts that
        shape against the real class, so a winrt release that changes it fails
        here by name rather than as a silent warning at runtime.

        An earlier version of this docstring claimed ``received`` was "an
        instance-level event, so it is absent from the class". That was wrong
        — measured 2026-09-27, the real projection has no ``received`` at any
        level. The old-style attribute belongs to the abandoned ``winrt`` 1.x
        package. The assertion below is what corrected it.
        """

        cls = advertisement_watcher._import_winrt().advertisement_watcher
        self.assertTrue(hasattr(cls, "add_received"))
        self.assertTrue(hasattr(cls, "remove_received"))
        self.assertFalse(
            hasattr(cls, "received"),
            "winrt 3.x has no `received` attribute; `+=` subscription is the "
            "abandoned winrt 1.x shape and does not exist here",
        )

    def test_remove_received_takes_the_token_not_the_handler(self):
        """Why ``start()`` keeps the token rather than the handler.

        The module stores what ``add_received`` returned, because the handler
        itself is not an acceptable argument. Measured on the real projection:
        ``remove_received(handler)`` raises ``TypeError: must be
        EventRegistrationToken, not function``, and ``stop()`` catches
        ``Exception`` — so getting this wrong would be one ``info`` line and a
        subscription left alive past the sleep, not a visible failure.

        The radio is never started: ``start``/``stop`` are replaced on the
        class for the duration of the test, and restored in ``finally``.
        """

        cls = advertisement_watcher._import_winrt().advertisement_watcher
        saved = (cls.start, cls.stop)
        cls.start = lambda self: None
        cls.stop = lambda self: None
        try:
            watcher = cls()

            def handler(_sender, _args):
                pass

            token = watcher.add_received(handler)
            self.assertIsNotNone(token)
            self.assertEqual(type(token).__name__, "EventRegistrationToken")

            with self.assertRaises(TypeError):
                watcher.remove_received(handler)

            watcher.remove_received(token)  # the token is what it accepts
        finally:
            cls.start, cls.stop = saved

    def test_start_and_stop_drive_the_real_object(self):
        """The gap that let this ship three times.

        Every other test drives ``Rc003AdvertisementWatcher`` with a fake, so
        none of them ever called its subscription path against the real
        object. Against the previous code — ``watcher.received += handler`` —
        this raises ``AttributeError: 'BluetoothLEAdvertisementWatcher' object
        has no attribute 'received'`` from inside ``start()``, which does not
        catch. That is the failure this test exists to make loud.

        The radio is not switched on: only ``start``/``stop`` are replaced, and
        only for this test. ``scanning_mode`` and both subscription methods are
        the real projections, so the token captured is a real one.
        """

        modules = advertisement_watcher._import_winrt()
        cls = modules.advertisement_watcher
        saved = (cls.start, cls.stop)
        cls.start = lambda self: None
        cls.stop = lambda self: None
        try:
            watcher = Rc003AdvertisementWatcher(
                on_advertisement=lambda _name: None, winrt=modules
            )
            watcher.start()
            self.assertTrue(watcher.running)
            self.assertIsNotNone(
                watcher._token, "start() must keep the registration token"
            )
            self.assertEqual(
                type(watcher._token).__name__, "EventRegistrationToken"
            )

            watcher.stop()
            self.assertFalse(watcher.running)
            self.assertIsNone(watcher._token)
        finally:
            cls.start, cls.stop = saved

    def test_a_missing_projection_raises_rather_than_degrading_silently(self):
        """The control for the two tests above.

        They only mean something if the import can fail. Blocking the real
        package and re-calling ``_import_winrt()`` must raise
        ``AdvertisementWatcherUnavailableError`` - if it returned normally, the
        tests above would pass on a machine with no projection installed, and
        the guard would be worthless.
        """

        import sys

        blocked = "winrt.windows.devices.bluetooth.advertisement"
        saved = sys.modules.pop(blocked, None)
        finders = sys.meta_path[:]
        sys.meta_path.insert(0, _BlockingFinder(blocked))
        try:
            with self.assertRaises(AdvertisementWatcherUnavailableError):
                advertisement_watcher._import_winrt()
        finally:
            sys.meta_path[:] = finders
            if saved is not None:
                sys.modules[blocked] = saved


class _BlockingFinder:
    """A ``sys.meta_path`` finder that refuses one module name."""

    def __init__(self, name):
        self._name = name

    def find_module(self, fullname, path=None):  # pragma: no cover - py2 shape
        return None

    def find_spec(self, fullname, path=None, target=None):
        if fullname == self._name:
            raise ImportError(f"blocked by _BlockingFinder: {fullname}")
        return None


if __name__ == "__main__":
    unittest.main()
