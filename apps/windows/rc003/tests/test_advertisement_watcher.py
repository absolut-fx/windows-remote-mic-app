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
    advertised_name,
)

RC003_NAME = "MI RC"
OTHER_NAME = "JBL Flip 5"


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _FakeEvent:
    """Mimics the winrt event surface ``watcher.received += handler`` uses."""

    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def __isub__(self, handler):
        self.handlers.remove(handler)
        return self

    def fire(self, args):
        for handler in list(self.handlers):
            handler(object(), args)

    @property
    def handler_count(self):
        return len(self.handlers)


class _FakeScanningMode:
    PASSIVE = 0
    ACTIVE = 1


class _FakeWatcher:
    def __init__(self):
        self.scanning_mode = None
        self.received = _FakeEvent()
        self.start_calls = 0
        self.stop_calls = 0

    def start(self):
        self.start_calls += 1

    def stop(self):
        self.stop_calls += 1


class _FakeAdvertisement:
    def __init__(self, local_name):
        self.local_name = local_name


class _FakeArgs:
    def __init__(self, local_name):
        self.advertisement = _FakeAdvertisement(local_name)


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
        created[0].received.fire(_FakeArgs(RC003_NAME))
        self.assertEqual(names, [RC003_NAME])
        self.assertEqual(watcher.matches_seen, 1)

    def test_a_non_matching_name_does_not_fire(self):
        watcher, created, names = _make_watcher()
        watcher.start()
        created[0].received.fire(_FakeArgs(OTHER_NAME))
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
                created[0].received.fire(_FakeArgs(name))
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
        self.assertEqual(created[0].received.handler_count, 1)
        self.assertEqual(created[0].start_calls, 1)
        self.assertTrue(watcher.running)

    def test_stop_unsubscribes_and_stops_the_radio(self):
        watcher, created, _ = _make_watcher()
        watcher.start()
        watcher.stop()
        self.assertEqual(created[0].received.handler_count, 0)
        self.assertEqual(created[0].stop_calls, 1)
        self.assertFalse(watcher.running)

    def test_start_is_idempotent(self):
        watcher, created, _ = _make_watcher()
        watcher.start()
        watcher.start()
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].received.handler_count, 1)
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
        created[0].received.fire(_FakeArgs(RC003_NAME))  # must not raise
        self.assertEqual(watcher.notifications_fired, 1)


class EdgeTriggerTests(unittest.TestCase):
    """A waking device advertises in a burst. Only the first match may fire."""

    def test_a_burst_of_matches_fires_once(self):
        clock = _FakeClock()
        watcher, created, names = _make_watcher(clock=clock)
        watcher.start()
        for _ in range(5):
            created[0].received.fire(_FakeArgs(RC003_NAME))
            clock.advance(0.2)
        self.assertEqual(names, [RC003_NAME])
        self.assertEqual(watcher.matches_seen, 5)
        self.assertEqual(watcher.notifications_fired, 1)

    def test_a_match_after_the_quiet_window_fires_again(self):
        clock = _FakeClock()
        watcher, created, names = _make_watcher(clock=clock)
        watcher.start()
        created[0].received.fire(_FakeArgs(RC003_NAME))
        clock.advance(DEFAULT_QUIET_SECONDS + 0.1)
        created[0].received.fire(_FakeArgs(RC003_NAME))
        self.assertEqual(names, [RC003_NAME, RC003_NAME])
        self.assertEqual(watcher.notifications_fired, 2)

    def test_a_non_matching_burst_does_not_open_the_quiet_window(self):
        """Only matches may move the edge clock, or a noisy room would keep
        resetting it and the real wake would be swallowed."""
        clock = _FakeClock()
        watcher, created, names = _make_watcher(clock=clock)
        watcher.start()
        created[0].received.fire(_FakeArgs(RC003_NAME))
        for _ in range(5):
            created[0].received.fire(_FakeArgs(OTHER_NAME))
            clock.advance(0.2)
        clock.advance(DEFAULT_QUIET_SECONDS)
        created[0].received.fire(_FakeArgs(RC003_NAME))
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
        created[0].received.fire(_FakeArgs(RC003_NAME))
        created[0].received.fire(_FakeArgs(RC003_NAME))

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
    """The scan is bounded by the retry schedule, and a missing wake is never
    fatal - both are what keep this an addition to the timer rather than a
    dependency on it."""

    def test_the_scan_runs_only_while_the_loop_is_waiting(self):
        async def scenario():
            watcher, created, _ = _make_watcher()
            inner = _RecordingWake()
            scanning = ScanningWake(watcher, inner)
            await scanning.sleep(0.01)
            return created[0], inner, watcher

        fake, inner, watcher = _run(scenario())
        self.assertEqual(fake.start_calls, 1)
        self.assertEqual(fake.stop_calls, 1)
        self.assertEqual(inner.calls, 1)
        # Stopped again after the wait, so an established link is not sharing
        # the radio with an active scan.
        self.assertFalse(watcher.running)

    def test_it_degrades_to_a_plain_sleep_when_the_watcher_cannot_start(self):
        class _RefusingWatcher:
            def __init__(self):
                self.received = _FakeEvent()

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
            def __init__(self):
                self.received = _FakeEvent()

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
        accident is the shape of the real projection: winrt's generated
        projections are C extension types, so their ``__module__`` is the
        extension ``_winrt`` and not the namespace package they are bound
        into. A Python stub dropped into that namespace reports the package.

        ``received`` is deliberately not checked: it is an instance-level
        event, so it is absent from the class (measured 2026-09-27) even
        though ``Rc003AdvertisementWatcher`` subscribes to it per instance.
        """

        modules = advertisement_watcher._import_winrt()
        self.assertIsNot(modules.advertisement_watcher, _FakeWatcher)
        self.assertIsNot(modules.scanning_mode, _FakeScanningMode)
        self.assertEqual(modules.advertisement_watcher.__module__, "_winrt")
        self.assertEqual(
            modules.advertisement_watcher.__name__, "BluetoothLEAdvertisementWatcher"
        )
        for attr in ("scanning_mode", "start", "stop"):
            self.assertTrue(hasattr(modules.advertisement_watcher, attr), attr)
        self.assertTrue(hasattr(modules.scanning_mode, "ACTIVE"))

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
