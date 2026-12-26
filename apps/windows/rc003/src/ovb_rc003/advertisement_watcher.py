"""Notice the RC003 waking up, instead of waiting for the next timer tick.

Why this module exists
----------------------

``connection_supervisor.ConnectionSupervisor`` retries a failed connect on
``reconnect_policy``'s schedule: 3 s doubling to a 60 s cap. **Nothing in the
package observed the device between attempts.** So when the remote woke up
mid-sleep, the bridge could not know until the sleep expired.

Measured 2026-09-25, from the bridge's own log: a failed attempt costs
**15.65 s** (two GATT timeouts) and the sleep after it is **60.017 s**, which is
``max_retry_delay`` exactly. The bridge was therefore blind from
``13:29:10.366`` to ``13:30:12.940`` — **62 s** — and every press in that window
left **no trace in either log**. That is the user's report, verbatim: *"first
few button press, no response, no Voice panel."*

``BluetoothLEAdvertisementWatcher`` is the missing signal. A sleeping remote
advertises nothing; the moment it wakes it advertises again, and that event can
end the sleep early instead of waiting out the backoff.

What this module is deliberately NOT
------------------------------------

- **Not a replacement for the retry timer.** It is an *addition*. If the
  watcher never fires — a device that advertises without a name, a radio that
  drops the event, a platform where the API misbehaves — the loop behaves
  exactly as it does today. That property is what makes this shippable
  without hardware validation: the worst case is the current behaviour, not a
  bridge that never connects.
- **Not a second definition of "an RC003".** The filter calls
  ``identity.matches_rc003_name``, the same predicate the connect path uses.
  Two copies of that rule would eventually disagree, and the failure would be a
  watcher that fires for a device the connect path refuses (or the reverse).
- **Not an address store.** ``identity.py`` deliberately refuses to persist a
  Bluetooth address; this module does not either. What it *does* accept is a
  caller-supplied, in-memory lookup of the currently paired remote's address
  (derived on each discovery from the paired ``DeviceInformation.id``). It is
  never written to config, and it is refreshed from the live paired list
  rather than remembered across runs.
- **Not a "the device is advertising" level signal.** See the edge-trigger
  note below; it is a "the device just came back" signal, and the difference is
  what keeps the retry loop from spinning.

Why the paired address is needed (measured 2026-12-25)
------------------------------------------------------

The name filter alone cannot see the wake that matters. Captured during a real
press with the link down: the remote sends a burst of **connectable directed**
advertisements (``advertisement_type == 1``, ``ADV_DIRECT_IND``) from its own
address with ``local_name == ""`` and no payload; Windows' own HOGP driver
reconnects the HID collection ~70 ms later, and after that the remote stops
advertising. The bridge's watcher saw ~100 of those events and matched **0**,
because ``matches_rc003_name("")`` is False. It stayed blind for the whole
60 s backoff, then its next timer tick connected in ~1.8 s - the reported
30-40 s cold-start wait.

So a match is now either of:

* the advertised name satisfies ``identity.matches_rc003_name`` (the original
  signal, still the only one available before discovery has run), or
* the advertisement's ``bluetooth_address`` equals the paired remote's address
  supplied by the caller.

The second rule intentionally does not inspect the advertisement type: on a
link that is down, *any* advertisement from that address means the remote is
awake. It also recovers the name-less advertisements that a passive name filter
misses. A missing/unknown address simply falls back to the name rule.

The edge trigger, and why it is not optional
--------------------------------------------

A device that has just woken does not send one advertisement — it sends a
**burst**, typically several per second for a while. If every matching
advertisement were forwarded, and each one shortened a sleep, the loop would
retry continuously through the burst: the exponential backoff would be defeated
exactly when the radio is least able to connect, which is the churn
``reconnect_policy`` exists to prevent.

So a match is forwarded only when it is the **first** match after
``quiet_seconds`` of silence. A waking remote therefore produces *one*
notification, and one notification can shorten at most one sleep. The
anti-spin property is the conjunction of that edge trigger and
``AdvertisementWake``'s consume-on-sleep; neither half is sufficient alone, and
there is a test for each.

How the event is subscribed, and why the shape is written down here
------------------------------------------------------------------

winrt projects a WinRT event as **two methods**, not an attribute::

    token = watcher.add_received(handler)   # -> EventRegistrationToken
    watcher.remove_received(token)          # the TOKEN, never the handler

There is no ``watcher.received`` and no ``+=``. That older surface belongs to
the abandoned ``winrt`` 1.x package; the ``winrt-Windows.*`` 3.x projections
this package depends on use the ``add_*``/``remove_*(token)`` convention.

Measured 2026-09-27 against the real projection, and the numbers are the
reason this paragraph exists rather than a one-line comment:

- ``hasattr(BluetoothLEAdvertisementWatcher, "received")`` is ``False``.
- ``remove_received(handler)`` raises ``TypeError: must be
  EventRegistrationToken, not function``.
- ``remove_received(token)`` is idempotent — a second call with the same
  token does not raise.

``start()`` therefore keeps the returned token, because the handler cannot be
used to unsubscribe. Getting this wrong is **silent**: ``stop()`` catches
``Exception`` to keep teardown from raising, so a ``TypeError`` there becomes
one ``info`` line and a subscription that outlives the sleep.

A known limitation that is now covered by the address rule: if the remote
advertises *without* a local name, the name rule alone cannot match it. Active
scanning (``BluetoothLEScanningMode.ACTIVE``) requests the scan response, which
is where the name normally lives, but the RC003's wake burst is directed and
carries no name at all. That is why :class:`Rc003AdvertisementWatcher` also
accepts the paired address (see "Why the paired address is needed" above).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from . import identity

#: A match is forwarded only after this many seconds with no match. See the
#: edge-trigger note in the module docstring: without it a waking device's
#: advertisement burst becomes a hot retry loop.
DEFAULT_QUIET_SECONDS: float = 5.0


class AdvertisementWatcherUnavailableError(Exception):
    """The winrt advertisement packages are not installed.

    Raised only from :meth:`Rc003AdvertisementWatcher.start`, and only when the
    caller did not inject fake modules. Callers must treat this as "no wake
    signal available" and carry on with the timer — never as a fatal error.
    """


@dataclass(frozen=True)
class WatcherModules:
    """Everything this module needs from the winrt packages, grouped so tests
    can inject an in-memory fake with the same call shape.

    Mirrors ``ble_transport_winrt.WinRTModules`` deliberately: the transport
    already established this pattern, and a second, differently-shaped seam
    would be a second thing to keep in step.
    """

    advertisement_watcher: Any
    scanning_mode: Any


def _import_winrt() -> WatcherModules:
    try:
        from winrt.windows.devices.bluetooth.advertisement import (
            BluetoothLEAdvertisementWatcher,
            BluetoothLEScanningMode,
        )
    except ImportError as exc:  # pragma: no cover - exercised only on Windows
        raise AdvertisementWatcherUnavailableError(
            "winrt advertisement packages are not installed; the wake signal "
            "is unavailable and the reconnect timer stays in charge"
        ) from exc
    return WatcherModules(
        advertisement_watcher=BluetoothLEAdvertisementWatcher,
        scanning_mode=BluetoothLEScanningMode,
    )


def advertised_name(args: Any) -> str:
    """The local name carried by one ``received`` event, or ``""``.

    Tolerant by construction: this runs on a WinRT callback thread where an
    ``AttributeError`` would be swallowed by the projection, so a missing or
    oddly-shaped field must read as "no name" rather than raise.
    """

    advertisement = getattr(args, "advertisement", None)
    name = getattr(advertisement, "local_name", None)
    return name or ""


def advertised_address(args: Any) -> Optional[int]:
    """The advertiser's 48-bit Bluetooth address, or ``None``.

    Tolerant for the same reason as :func:`advertised_name`: this runs on a
    WinRT callback thread, so a missing or malformed field must read as "no
    address" rather than raise. Zero and booleans are not addresses.
    """

    address = getattr(args, "bluetooth_address", None)
    if isinstance(address, int) and not isinstance(address, bool) and address > 0:
        return address
    return None


class Rc003AdvertisementWatcher:
    """Fires ``on_advertisement`` once when the RC003 comes back into range.

    ``on_advertisement`` is called **on a WinRT thread**, not the asyncio loop's
    thread. It must therefore be thread-safe and must not raise; the callback
    here catches and logs rather than letting an exception escape into the
    WinRT event dispatcher.

    ``remote_address`` is an optional callable returning the paired remote's
    BLE address (or ``None`` while unknown). It is read on each advertisement
    rather than captured at construction because the watcher is built before
    the first discovery has supplied the address.
    """

    def __init__(
        self,
        on_advertisement: Callable[[str], None],
        winrt: Optional[WatcherModules] = None,
        logger: Optional[logging.Logger] = None,
        quiet_seconds: float = DEFAULT_QUIET_SECONDS,
        clock: Optional[Callable[[], float]] = None,
        remote_address: Optional[Callable[[], Optional[int]]] = None,
    ) -> None:
        self._on_advertisement = on_advertisement
        self._winrt = winrt
        self._logger = logger
        self._quiet_seconds = quiet_seconds
        self._clock = clock or time.monotonic
        self._remote_address = remote_address
        self._watcher: Any = None
        self._handler: Any = None
        #: The EventRegistrationToken ``add_received`` returned. Kept because
        #: ``remove_received`` takes the token, not the handler — see the
        #: subscription note in the module docstring.
        self._token: Any = None
        self._running = False
        self._last_match_at: Optional[float] = None
        # Telemetry, so a log can answer "did we ever see it" without the
        # caller having to count.
        self.advertisements_seen = 0
        self.matches_seen = 0
        self.notifications_fired = 0

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        """Begin scanning. Safe to call twice; the second call is a no-op."""

        if self._running:
            return
        winrt = self._winrt or _import_winrt()

        watcher = winrt.advertisement_watcher()
        # ACTIVE, not PASSIVE: the local name usually arrives in the scan
        # response, and a passive scan does not request one. With PASSIVE the
        # name filter would silently match nothing, which looks identical to
        # "the device is asleep" — the failure mode this module exists to fix.
        watcher.scanning_mode = winrt.scanning_mode.ACTIVE

        handler = self._make_handler()
        # ``add_received``, not ``received +=``. The token it returns is the
        # only thing ``remove_received`` accepts; keep it. See the module
        # docstring for the measured shape of the real projection.
        token = watcher.add_received(handler)

        self._watcher = watcher
        self._handler = handler
        self._token = token
        watcher.start()
        self._running = True
        if self._logger is not None:
            self._logger.info(
                "advertisement watcher started (ACTIVE scan, edge-triggered at "
                "%.1fs) — a waking RC003 now ends the reconnect sleep early",
                self._quiet_seconds,
            )

    def stop(self) -> None:
        """Stop scanning. Safe to call when not running."""

        if not self._running or self._watcher is None:
            return
        try:
            self._watcher.stop()
            if self._token is not None:
                # The token, not self._handler. Passing the handler raises
                # TypeError, and the ``except`` below would turn that into one
                # info line — leaving the subscription alive past the sleep.
                self._watcher.remove_received(self._token)
        except Exception as exc:  # noqa: BLE001 - teardown must not raise
            if self._logger is not None:
                self._logger.info("advertisement watcher stop failed: %s", exc)
        finally:
            self._watcher = None
            self._handler = None
            self._token = None
            self._running = False

    def _make_handler(self) -> Callable[[Any, Any], None]:
        def _on_received(_sender: Any, args: Any) -> None:
            try:
                self._handle(args)
            except Exception as exc:  # noqa: BLE001 - never escape into WinRT
                if self._logger is not None:
                    self._logger.info(
                        "advertisement handler failed (ignored): %s", exc
                    )

        return _on_received

    def _handle(self, args: Any) -> None:
        self.advertisements_seen += 1
        name = advertised_name(args)
        address = advertised_address(args)
        expected = None
        if self._remote_address is not None:
            try:
                expected = self._remote_address()
            except Exception as exc:  # noqa: BLE001 - never escape into WinRT
                if self._logger is not None:
                    self._logger.info(
                        "advertisement remote-address lookup failed (ignored): %s",
                        exc,
                    )
        matched_by_address = expected is not None and address == expected
        if not matched_by_address and not identity.matches_rc003_name(name):
            return
        self.matches_seen += 1

        now = self._clock()
        previous = self._last_match_at
        self._last_match_at = now
        if previous is not None and (now - previous) < self._quiet_seconds:
            # Still inside the burst that follows a wake. Counting it is
            # enough; forwarding it would let the loop retry continuously.
            return

        self.notifications_fired += 1
        if self._logger is not None:
            # Once per wake, which is the signal this module exists for. It
            # should be visible at the moment it arrives, not inferred later
            # from a timestamp gap in the retry log. The address itself is not
            # logged: the match reason is enough.
            self._logger.info(
                "advertisement: RC003 is awake (name=%r, matched_by=%s) — ending "
                "the reconnect sleep early",
                name,
                "paired_address" if matched_by_address else "name",
            )
        self._on_advertisement(name)


class AdvertisementWake:
    """A sleep that returns early when notified — the supervisor's wake signal.

    Deliberately a *callable object with a ``sleep`` method* rather than a
    subclass of anything: ``ConnectionSupervisor`` takes an optional ``wake``
    callable, so this only has to match ``(delay) -> Awaitable[None]``.

    The latch is **consumed by the sleep**, not cleared before it. The
    difference is the case that matters: the device advertises while a connect
    attempt is still running, so by the time the attempt fails and the loop
    reaches this sleep the signal has already arrived. Clearing first would
    discard exactly the notification the module exists to deliver.
    """

    def __init__(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        self._loop = loop
        self._event = asyncio.Event()
        self.early_returns = 0

    def notify(self) -> None:
        """Wake the pending sleep. Safe from any thread.

        ``asyncio.Event`` is not thread-safe — the watcher's callback runs on a
        WinRT thread — so this hops onto the owning loop, exactly as
        ``ConnectionSupervisor.request_reconnect`` does for the same reason.
        """

        loop = self._loop
        if loop is None:
            loop = asyncio.get_event_loop()
        loop.call_soon_threadsafe(self._event.set)

    def __call__(self, delay: float) -> "Awaitable[None]":
        """Satisfy the supervisor's ``WakeFn``: ``(delay) -> Awaitable[None]``.

        This class's own docstring calls itself "a *callable object with a
        ``sleep`` method*", and ``ConnectionSupervisor`` calls
        ``await self._wake(delay)``. The method was there and the ``__call__``
        was not, so the two halves of that contract did not meet - see the
        matching note on ``ScanningWake.__call__`` for what it cost.
        """

        return self.sleep(delay)

    async def sleep(self, delay: float) -> None:
        # A signal that arrived while the previous attempt was running: the
        # device came back, so a retry now is worth more than waiting out the
        # backoff.
        if self._event.is_set():
            self._event.clear()
            self.early_returns += 1
            return

        try:
            await asyncio.wait_for(self._event.wait(), timeout=max(0.0, delay))
        except asyncio.TimeoutError:
            return
        # Consumed exactly once, and the watcher is edge-triggered, so a waking
        # device shortens at most one sleep. The loop cannot spin.
        self._event.clear()
        self.early_returns += 1


class ScanningWake:
    """A wake that scans for the **whole disconnected period**.

    Scanning is not free. An active BLE scan while the link is up competes with
    the ATVV audio stream for the same radio, and it burns power either way. So
    the scan is bounded by the **link**, not by the sleep: ``link_state(False)``
    starts it before every connect attempt, ``link_state(True)`` stops it the
    moment one succeeds. While connected, the watcher is not running at all.

    MEASURED DEFECT, 2026-09-27 - the scan used to be bounded by the *sleep*
    instead (``start()`` before ``await self._wake.sleep(delay)``, ``stop()`` in
    the ``finally``), which left the whole connect attempt unscanned. That is
    15.6 s of every 75.6 s cycle - 20.6 % - and it is precisely the window
    ``AdvertisementWake``'s consume-on-sleep latch was written for:

        "the device advertises while a connect attempt is still running, so by
         the time the attempt fails and the loop reaches this sleep the signal
         has already arrived."

    Nothing could ever set that latch, because this wrapper stopped the radio
    for the attempt. The two halves of the design contradicted each other, and
    the contradiction is the reported symptom: a press that wakes the remote
    during an attempt opens an advertisement burst nobody is listening for, so
    the latch stays unset and the loop waits out the full 60 s backoff.

    Evidence: the 25 reconnect cycles in which this module was actually loaded
    (bridge log, the ``2026-09-27 15:48`` and ``20:42`` sessions) ran at a 75.6 s
    cadence and fired the wake signal in 2 of 25 cycles - both times because the
    press happened to land inside the sleep, i.e. inside the 79.4 % of the cycle
    that was scanned. Measured by ``_live/analyze_wake_latency.py``.

    Two follow-ups, both measured on 2026-09-27 after the first version of this
    fix was live:

    * The scan is **restarted** every cycle (see ``sleep``), not merely started.
      ``start()`` is idempotent and nothing subscribes to the watcher's
      ``stopped`` event, so a scan the radio aborted would stay dead for the life
      of the process, silently. The pre-fix per-sleep stop/start was
      *accidentally* self-healing; dropping it made an abort permanent.
    * That first version produced **no match at all** over 5 minutes / 7 cycles /
      one 30 s button press, where the per-cycle restart had matched 2 of 25.
      Whether the scan had died or the device never advertised could not be told
      from either log, so ``sleep`` now logs the watcher's counters every cycle.

    This is also where the "never a replacement" property is enforced. If the
    watcher cannot start — no winrt packages, a radio that refuses, an adapter
    that is off — this degrades to a plain sleep instead of failing the loop.
    The bridge must still connect on the timer; the watcher only ever makes it
    faster.
    """

    def __init__(
        self,
        watcher: Rc003AdvertisementWatcher,
        wake: AdvertisementWake,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self._watcher = watcher
        self._wake = wake
        self._logger = logger
        self._unavailable_logged = False

    def __call__(self, delay: float) -> "Awaitable[None]":
        """Satisfy the supervisor's ``WakeFn``: ``(delay) -> Awaitable[None]``.

        MEASURED DEFECT, 2026-09-26 - this method did not exist, and its absence
        killed the bridge on its first failed connect.

        ``ConnectionSupervisor.run_forever`` ends with::

            if self._wake is not None:
                await self._wake(delay)      # connection_supervisor.py:207

        ``WakeFn`` is declared ``Callable[[float], Awaitable[None]]`` and this
        object was passed straight in as ``wake`` (app.py:193), but neither this
        class nor ``AdvertisementWake`` defined ``__call__``. So the first retry
        after a failed connect raised ``TypeError: 'ScanningWake' object is not
        callable``. Line 207 sits *outside* ``run_forever``'s try/except - that
        only wraps ``_connect()`` - so the exception left ``run_forever()``,
        left ``app.main()``'s bare ``asyncio.run(_run())``, and ended the
        process.

        Nothing was logged, because the settings window launches the bridge with
        ``CREATE_NO_WINDOW`` and no bound std handles, so ``pythonw``'s stderr is
        NULL and the traceback was discarded. The only trace was the shape of the
        session: one connect attempt, one failure, the ``finally`` cleanup line,
        and then silence - which is exactly what session 12 in the bridge log
        looks like (``2026-09-26 09:20:08``: 1 try, 1 fail, never ready).

        The unit tests did not catch it because ``WakeSeamTests`` injects a plain
        ``async def fake_wake(seconds)`` - callable by construction - so the test
        exercised a stand-in that satisfied a contract the real implementation
        did not. ``WakeContractTests`` in the same module now drives the real
        classes, and ``_live/verify_wake_fix_sensitivity.py`` proves those tests
        go red when ``__call__`` is removed.
        """

        return self.sleep(delay)

    def link_state(self, up: bool) -> None:
        """Stop scanning while the link is up; resume it while it is down.

        ``ConnectionSupervisor`` calls this with ``False`` immediately before
        every connect attempt and ``True`` the moment one succeeds, so the scan
        spans attempt + sleep - the whole disconnected period - and is off
        before the ATVV stream has to share the radio.

        Optional: a caller that never calls it still gets a working wake, but
        the scan then runs from the first sleep onward without ever stopping.
        The supervisor is the only production caller and always reports both
        edges.
        """

        if up:
            # ``Rc003AdvertisementWatcher.stop`` is itself total - it swallows
            # its own teardown failures - so this cannot raise.
            self._watcher.stop()
        else:
            self._start()

    def _start(self) -> None:
        try:
            self._watcher.start()
        except Exception as exc:  # noqa: BLE001 - a missing wake is not fatal
            if self._logger is not None and not self._unavailable_logged:
                # Once, not once per retry: a 60 s cadence would otherwise turn
                # one unavailable adapter into a log flood.
                self._unavailable_logged = True
                self._logger.warning(
                    "advertisement watcher unavailable (%s); falling back to the "
                    "reconnect timer alone",
                    exc,
                )

    def _counters(self) -> Optional[tuple[int, int, int]]:
        """The watcher's cumulative counters, or ``None`` if it has none.

        ``None`` for a bare ``start``/``stop`` double: this class accepts
        anything with those two methods, and the contract tests inject exactly
        such a double. Returning ``None`` rather than raising keeps that seam.
        """

        seen = getattr(self._watcher, "advertisements_seen", None)
        matched = getattr(self._watcher, "matches_seen", None)
        fired = getattr(self._watcher, "notifications_fired", None)
        if seen is None or matched is None or fired is None:
            return None
        return (seen, matched, fired)

    async def sleep(self, delay: float) -> None:
        # Stop, then start: a **fresh** scan every cycle.
        #
        # ``Rc003AdvertisementWatcher.start()`` is idempotent and this module
        # subscribes to no ``stopped`` event, so if the radio aborts the scan
        # underneath it the wrapper keeps believing it is running and every
        # later ``start()`` is a no-op -- one abort would kill the wake signal
        # for the life of the process, silently. The pre-fix code restarted the
        # scan every cycle and was *accidentally* self-healing; dropping that
        # restart (2026-09-27) made an abort permanent. Measured: the scan
        # started once at 21:35:13.275 and matched nothing over the following 5
        # minutes / 7 cycles / one 30 s button press, where the per-cycle
        # restart had matched 2 of 25 cycles. Keep the restart.
        self._watcher.stop()
        self._start()
        before = self._counters()
        await self._wake.sleep(delay)
        after = self._counters()
        if self._logger is not None and before is not None and after is not None:
            # The measurement that was missing. On 2026-09-27 the scan produced
            # no match for five minutes and *neither log could say whether it had
            # seen a single advertisement*. These are different bugs and this
            # line tells them apart:
            #   advertisements flat   -> the scan is dead (radio aborted it)
            #   advertisements growing, matches flat -> the filter/name is wrong
            #   matches growing, notifications flat  -> the edge trigger is stuck
            self._logger.info(
                "advertisement scan this wait: advertisements=%+d matches=%+d "
                "notifications=%+d (cumulative seen=%d matched=%d)",
                after[0] - before[0],
                after[1] - before[1],
                after[2] - before[2],
                after[0],
                after[1],
            )


__all__ = [
    "AdvertisementWake",
    "AdvertisementWatcherUnavailableError",
    "DEFAULT_QUIET_SECONDS",
    "Rc003AdvertisementWatcher",
    "ScanningWake",
    "WatcherModules",
    "advertised_address",
    "advertised_name",
]
