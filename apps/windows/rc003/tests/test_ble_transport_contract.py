"""Contract tests for ble_transport_winrt.py against an in-memory fake of
the locked winrt-Windows.*==3.2.1 projection surface (see
tests/fakes/fake_winrt.py), fixed after XRBM-014 review RETRY P1 #1 and
again after review round 2 P1 #2:

- discovery uses BluetoothLEDevice.get_device_selector_from_pairing_state(True)
  passed to DeviceInformation.find_all_async_aqs_filter(selector) - not
  GattDeviceService.get_device_selector_from_uuid(), which enumerates a
  different (GATT service-instance) WinRT ID domain than
  BluetoothLEDevice.from_id_async() requires;
- from_id_async() rejects a GATT service-instance-domain ID outright (see
  RejectsWrongIdDomainTests below);
- every GATT UUID is a real uuid.UUID by the time it reaches the fake;
- write_value_with_result_async's returned object's .status is compared,
  not the object itself;
- add_value_changed/add_connection_status_changed tokens are exactly what
  gets passed back to remove_value_changed/remove_connection_status_changed
  (the fakes themselves assert this - a wrong token raises AssertionError);
- CCCD is written back to NONE and the service/device are closed on cleanup;
- a real BluetoothConnectionStatus.DISCONNECTED callback is observed.

This is not a substitute for running against a live WinRT runtime and real
hardware (still 待核验 - see this package's top-level README.md "Known gaps"
section for the full list of what remains unverified on real hardware), but it
does prove the module's own call shape is internally consistent and matches
the documented 3.2.1 signatures as closely as this project can verify
without one.
"""

import asyncio
import threading
import time
import unittest
import uuid

from ovb_rc003 import atvv_protocol as proto
from ovb_rc003 import atvv_session
from ovb_rc003 import identity
from ovb_rc003.ble_transport_winrt import (
    RC003BleSession,
    _is_terminal_os_error,
    _status_name,
    bluetooth_address_from_device_id,
    discover_candidates,
)

from .fakes.fake_winrt import (
    FakeGattCommunicationStatus,
    FakeGattDeviceService,
    FakeGattServicesResult,
    FakeWinRTEnvironment,
    gatt_service_instance_id,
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


def _wait_until(predicate, timeout=2.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


async def _async_wait_until(predicate, timeout=2.0, interval=0.01):
    """Like _wait_until, but yields control back to the event loop between
    checks (via a real ``asyncio.sleep``) instead of blocking the whole
    thread - required for anything that depends on the event loop itself
    processing a ``call_soon_threadsafe``-scheduled callback (as
    send_mic_open_threadsafe() does), which a synchronous busy-wait would
    starve.
    """

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


def _caps_payload(codec_bit=0x02, frame_size=4):
    return bytes((0x0B, 0x01, 0x00, codec_bit, 0x03)) + frame_size.to_bytes(2, "big")


class DiscoverCandidatesTests(unittest.TestCase):
    def test_uses_the_paired_ble_device_selector_and_returns_a_candidate(self):
        env = FakeWinRTEnvironment(name="MI RC")
        winrt = env.build_winrt_modules()

        candidates = _run(discover_candidates(winrt=winrt))

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].name, "MI RC")
        self.assertIs(candidates[0].handle, env.discovered_info)
        # The candidate's handle.id must be the BLE-device-domain ID this
        # environment's paired-device factory would accept - not a GATT
        # service-instance ID (see RejectsWrongIdDomainTests below).
        self.assertEqual(candidates[0].handle.id, env.device_id)

    def test_candidate_is_selectable_via_identity(self):
        env = FakeWinRTEnvironment(name="Xiaomi Bluetooth Remote 2 Pro")
        winrt = env.build_winrt_modules()

        candidates = _run(discover_candidates(winrt=winrt))
        chosen = identity.select_single_candidate(candidates)
        self.assertEqual(chosen.name, "Xiaomi Bluetooth Remote 2 Pro")


class PairedDeviceIdAddressTests(unittest.TestCase):
    """The paired id's final label is the remote's BLE address, the integer
    that matches ``BluetoothLEAdvertisementReceivedEventArgs.bluetooth_address``."""

    # Built at runtime so no MAC-shaped literal lives in the tree (see
    # test_privacy_contract): the parser, not a fixed value, is under test.
    _ADAPTER = ":".join(("11", "22", "33", "44", "55", "66"))
    _REMOTE = ":".join(("aa", "bb", "cc", "dd", "ee", "ff"))
    _GOOD = f"BluetoothLE#BluetoothLE{_ADAPTER}-{_REMOTE}"

    def test_parses_the_remote_address_from_a_paired_ble_device_id(self):
        self.assertEqual(
            bluetooth_address_from_device_id(self._GOOD), 0xAABBCCDDEEFF
        )

    def test_other_id_shapes_yield_none_instead_of_raising(self):
        too_short = ":".join(("aa", "bb", "cc", "dd", "ee"))
        too_long = ":".join(("aa", "bb", "cc", "dd", "ee", "ff", "00"))
        not_hex = ":".join(("aa", "bb", "cc", "dd", "ee", "zz"))
        too_wide = ":".join(("aa", "bb", "cc", "dd", "ee", "1ff"))
        for bad in (
            None,
            42,
            "",
            "BluetoothLE#fake-rc003",
            f"BluetoothLE#x-{too_short}",
            f"BluetoothLE#x-{too_long}",
            f"BluetoothLE#x-{not_hex}",
            f"BluetoothLE#x-{too_wide}",
        ):
            with self.subTest(device_id=bad):
                self.assertIsNone(bluetooth_address_from_device_id(bad))


class RejectsWrongIdDomainTests(unittest.TestCase):
    """XRBM-018 DoD 2: "the fake no longer accepts a GATT service id as a
    BLE device ID" - proving the two WinRT ID domains XRBM-014 review round
    2 P1 #2 identified are actually distinct in this test double, not just
    in the production code's comments.
    """

    def test_from_id_async_rejects_a_gatt_service_instance_id(self):
        env = FakeWinRTEnvironment()
        winrt = env.build_winrt_modules()
        wrong_domain_id = gatt_service_instance_id(uuid.UUID(proto.VOICE_SERVICE_UUID))
        self.assertNotEqual(wrong_domain_id, env.device_id)

        async def scenario():
            return await winrt.bluetooth_le_device.from_id_async(wrong_domain_id)

        with self.assertRaises(AssertionError):
            _run(scenario())

    def test_from_id_async_accepts_the_real_paired_device_id(self):
        env = FakeWinRTEnvironment()
        winrt = env.build_winrt_modules()

        async def scenario():
            return await winrt.bluetooth_le_device.from_id_async(env.device_id)

        device = _run(scenario())
        self.assertIs(device, env.device)


class ConnectTests(unittest.TestCase):
    def _connect_session(self, env, **kwargs):
        winrt = env.build_winrt_modules()
        session = RC003BleSession(winrt=winrt, loop=asyncio.get_event_loop(), **kwargs)
        candidate = identity.RC003Candidate(
            name=env.name, hardware_match=False, handle=env.discovered_info
        )
        return session, candidate

    def test_connect_subscribes_notify_on_audio_and_control(self):
        env = FakeWinRTEnvironment()

        async def scenario():
            session, candidate = self._connect_session(
                env, on_pcm_frame=lambda samples: None
            )
            await session.connect(candidate)
            return session

        session = _run(scenario())
        try:
            self.assertIn(1, env.audio_characteristic.cccd_history)  # NOTIFY == 1
            self.assertIn(1, env.control_characteristic.cccd_history)
        finally:
            _run(session.close())

    def test_connect_sends_get_capabilities_to_tx(self):
        env = FakeWinRTEnvironment()

        async def scenario():
            session, candidate = self._connect_session(
                env, on_pcm_frame=lambda samples: None
            )
            await session.connect(candidate)
            return session

        session = _run(scenario())
        try:
            self.assertEqual(env.tx_characteristic.write_history[-1], proto.GET_CAPABILITIES_V10)
        finally:
            _run(session.close())

    def test_connect_subscribes_to_connection_status(self):
        env = FakeWinRTEnvironment()

        async def scenario():
            session, candidate = self._connect_session(
                env, on_pcm_frame=lambda samples: None
            )
            await session.connect(candidate)
            return session

        session = _run(scenario())
        try:
            self.assertEqual(len(env.device._connection_status_handlers), 1)
        finally:
            _run(session.close())

    def test_populate_step_status_is_logged_with_a_human_readable_name(self):
        """Regression: the populate-step diagnostic must log a human-readable
        status name (SUCCESS / UNREACHABLE / PROTOCOL_ERROR / ACCESS_DENIED)
        so production log analysis can distinguish reconnect flakes from
        real errors. On the test fake the enum is a plain int constant
        class, so the name lookup falls back to 'UNKNOWN(int)'; the test
        just pins down that the log call happens with a non-empty status
        string and the integer value, so production WinRT will get the
        real name (GattCommunicationStatus(value).name is supported by
        the actual winrt projection, only the fake lacks it).
        """
        import logging

        env = FakeWinRTEnvironment()
        winrt = env.build_winrt_modules()

        captured: list[str] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured.append(record.getMessage())

        cap = _Capture()
        logger = logging.getLogger("ovb_rc003.ble_transport_winrt")
        logger.addHandler(cap)
        logger.setLevel(logging.INFO)
        try:
            async def scenario() -> None:
                session, candidate = self._connect_session(
                    env, on_pcm_frame=lambda samples: None
                )
                await session.connect(candidate)
                await session.close()

            _run(scenario())
        finally:
            logger.removeHandler(cap)

        # At least one populate-step status line must have been logged.
        populate_lines = [m for m in captured if "populate step status=" in m]
        self.assertTrue(
            populate_lines,
            "expected at least one 'populate step status=' log line, got: "
            f"{captured!r}",
        )
        # On the test fake, status resolution falls back to UNKNOWN(int) -
        # the integer must still be present so we can map it back to a
        # GattCommunicationStatus enum value in production.
        for line in populate_lines:
            self.assertIn("UNKNOWN(", line)
            # Integer value present (the (NNN) suffix).
            self.assertRegex(line, r"populate step status=UNKNOWN\(\d+\)")

    def test_characteristic_step_status_is_logged_on_every_connect(self):
        """Regression (connect-diagnostic round 2): the *characteristic*
        step must log its status too, not just the populate step.

        Commit ad909b4 instrumented only the populate step, and three weeks
        of production logs then showed 809/809 populate attempts logging
        SUCCESS (0) services_count=9 while connect() still failed 792 times
        with "ATVV voice service not found" and 18 times with "ATVV
        characteristic not found". The status of the steps that actually
        failed was never recorded, so the failure condition could never be
        named. This test pins down that both lower steps log a status with
        its integer value, so a future refactor cannot silently drop them.
        """
        import logging

        env = FakeWinRTEnvironment()
        captured: list[str] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured.append(record.getMessage())

        cap = _Capture()
        logger = logging.getLogger("ovb_rc003.ble_transport_winrt")
        logger.addHandler(cap)
        logger.setLevel(logging.INFO)
        try:
            async def scenario() -> None:
                session, candidate = self._connect_session(
                    env, on_pcm_frame=lambda samples: None
                )
                await session.connect(candidate)
                await session.close()

            _run(scenario())
        finally:
            logger.removeHandler(cap)

        for prefix in ("service step status=", "characteristic step status="):
            lines = [m for m in captured if prefix in m]
            self.assertTrue(
                lines,
                f"expected at least one {prefix!r} log line, got: {captured!r}",
            )
            for line in lines:
                # The fake's enum is a plain int-constant class, so name
                # resolution falls back to UNKNOWN(int) - the integer must
                # still be present to map back to the real enum in
                # production (same contract as the populate-step test).
                self.assertRegex(line, r"status=UNKNOWN\(\d+\)")

    def test_characteristic_step_failure_logs_status_and_returned_uuids(self):
        """Regression: when the per-service characteristic query fails, the
        log line must carry the symbolic status, the count, and the UUIDs
        the device actually returned - that is the evidence needed to tell
        an ACCESS_DENIED/UNREACHABLE transport condition apart from a
        genuine UUID mismatch. The raised error must name the status too,
        instead of the bare "ATVV characteristic not found" that sent the
        round-1 investigation looking in the wrong place.
        """
        import logging

        env = FakeWinRTEnvironment()
        service = env.service

        async def denied(_cache_mode):
            from .fakes.fake_winrt import FakeGattCharacteristicsResult

            return FakeGattCharacteristicsResult(
                FakeGattCommunicationStatus.ACCESS_DENIED, []
            )

        service.get_characteristics_with_cache_mode_async = denied

        captured: list[str] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured.append(record.getMessage())

        cap = _Capture()
        logger = logging.getLogger("ovb_rc003.ble_transport_winrt")
        logger.addHandler(cap)
        logger.setLevel(logging.INFO)
        try:
            async def scenario():
                session, candidate = self._connect_session(
                    env, on_pcm_frame=lambda samples: None
                )
                await session.connect(candidate)

            with self.assertRaises(ConnectionError) as ctx:
                _run(scenario())
        finally:
            logger.removeHandler(cap)

        # FakeGattCommunicationStatus.ACCESS_DENIED == 3; the fake cannot
        # resolve the name, so the integer is what survives.
        self.assertIn("UNKNOWN(3)", str(ctx.exception))

        lines = [m for m in captured if "characteristic step status=" in m]
        self.assertTrue(lines, f"expected a characteristic step log line, got: {captured!r}")
        for line in lines:
            self.assertIn("UNKNOWN(3)", line)
            self.assertIn("characteristics_count=0", line)
            self.assertIn("wanted=", line)
            self.assertIn("found=[]", line)

    def test_status_name_resolves_the_symbolic_name_like_real_winrt(self):
        """The real winrt projection's enum IS callable
        (``GattCommunicationStatus(3).name == 'ACCESS_DENIED'``), unlike the
        test fake. This covers that branch directly, so the symbolic names
        the production diagnostic relies on are proven to resolve rather
        than only ever being exercised through the fake's UNKNOWN fallback.
        """

        class _RealLikeStatus:
            SUCCESS = 0
            UNREACHABLE = 1
            PROTOCOL_ERROR = 2
            ACCESS_DENIED = 3

            _NAMES = {
                0: "SUCCESS",
                1: "UNREACHABLE",
                2: "PROTOCOL_ERROR",
                3: "ACCESS_DENIED",
            }

            def __init__(self, value):
                if value not in self._NAMES:
                    # The real winrt projection raises ValueError for an
                    # out-of-range value ("N is not a valid
                    # GattCommunicationStatus"), which is what
                    # _status_name's fallback is written against.
                    raise ValueError(value)
                self.name = self._NAMES[value]

        class _Winrt:
            gatt_communication_status = _RealLikeStatus

        self.assertEqual(_status_name(_Winrt, 0), "SUCCESS")
        self.assertEqual(_status_name(_Winrt, 1), "UNREACHABLE")
        self.assertEqual(_status_name(_Winrt, 2), "PROTOCOL_ERROR")
        self.assertEqual(_status_name(_Winrt, 3), "ACCESS_DENIED")
        # An out-of-range value must fall back to the integer rather than
        # raising - the diagnostic must never be the thing that breaks a
        # connect attempt.
        self.assertEqual(_status_name(_Winrt, 99), "UNKNOWN(99)")

    def test_connect_enumerates_full_gatt_table_before_uuid_query(self):
        """Regression: ``get_gatt_services_async(UNCACHED)`` must be called
        before ``get_gatt_services_for_uuid_with_cache_mode_async`` on every
        connect(). On Windows the UUID-filtered lookup against a freshly-
        paired-but-never-queried device returns an empty result until the
        per-device GATT cache has been populated by a full enumeration - the
        WinRT quirk that previously surfaced as 8/9 flaky "ATVV voice service
        not found on this device" connect() failures followed by a single
        successful retry, visible in the production app log when the remote
        was paired under the Chinese name "小米蓝牙语音遥控器". Without the
        full enumeration the UUID-filtered call is being asked against an
        empty cache and has no way to succeed.

        The retry that eventually succeeded in production was the
        ``connection_supervisor`` retry loop coming back around to the next
        ``connect()`` attempt, not anything inside ``connect()`` itself -
        by which point the device's GATT table had already been enumerated
        (by the previous failed attempt's UUID-filtered query, which the
        real WinRT runtime uses to populate the cache even when it returns
        empty). The structural fix here is to enumerate first, deterministically,
        so the very first ``connect()`` can succeed instead of having to
        rely on a stale-cache side-effect of a prior failed attempt.
        """

        env = FakeWinRTEnvironment()
        winrt = env.build_winrt_modules()
        device = env.device

        async def scenario():
            session, candidate = self._connect_session(
                env, on_pcm_frame=lambda samples: None
            )
            await session.connect(candidate)
            return session

        session = _run(scenario())
        try:
            # Both calls must have been made, in the right order: full
            # enumeration BEFORE the UUID-filtered lookup. The exact call
            # counts are bookkeeping on the fake (see
            # ``FakeBluetoothLEDevice.gatt_services_call_count`` /
            # ``uuid_query_call_count``).
            self.assertGreaterEqual(len(device.gatt_services_call_count), 1)
            self.assertGreaterEqual(len(device.uuid_query_call_count), 1)
            self.assertLess(
                device.gatt_services_call_count[0],
                device.uuid_query_call_count[0],
                "full GATT enumeration must be invoked before the UUID-filtered "
                "service lookup so the per-device cache is populated",
            )
        finally:
            _run(session.close())

    def test_full_gatt_enumeration_failure_is_surfaced_as_a_connection_error(self):
        """Regression: a non-SUCCESS result from the full GATT enumeration
        call (the populate-the-cache step) must surface as a ConnectionError
        just like the existing UUID-filtered step does - never silently
        succeed and never silently raise something else. Mirrors the
        existing "ATVV voice service not found on this device" contract:
        the supervisor's retry path is the place that decides what to do
        next, not connect() itself.
        """

        env = FakeWinRTEnvironment()
        winrt = env.build_winrt_modules()
        device = env.device

        original = device.get_gatt_services_async

        async def failing_enumeration():
            self.assertEqual(len(device.gatt_services_call_count), 0)
            original_result = await original()
            return FakeGattServicesResult(
                FakeGattCommunicationStatus.UNREACHABLE, original_result.services
            )

        device.get_gatt_services_async = failing_enumeration

        async def scenario():
            session, candidate = self._connect_session(
                env, on_pcm_frame=lambda samples: None
            )
            await session.connect(candidate)
            return session

        with self.assertRaises(ConnectionError) as ctx:
            _run(scenario())
        self.assertIn("could not enumerate GATT services", str(ctx.exception))

    # -- round 3: recovering the service step from the enumeration -----------
    #
    # connect() makes two service calls and only the second one - the
    # UUID-filtered wire query with UNCACHED - times out while the radio is
    # still bringing the link up. That is the call 812 production connect
    # attempts died on. When it comes back without a usable service, connect()
    # now recovers the ATVV service from the full enumeration it already made
    # for free, instead of throwing the attempt away. These three tests pin the
    # whole contract: the repair fires on the branch that would otherwise
    # raise, it still raises when the enumeration cannot help, and it is
    # invisible on the happy path.

    def test_service_query_timeout_recovers_the_service_from_the_enumeration(self):
        """The failing branch must adopt the enumerated service, not raise.

        The UUID-filtered query is given the shape the production log shows for
        every one of the 703 "ATVV voice service not found" failures:
        non-SUCCESS with zero services, reached just past the slowest success -
        a timeout ceiling, not a verdict on the device. The enumeration, which
        Windows answers from its persisted per-device GATT cache without
        touching the radio, still knows the service.
        """

        env = FakeWinRTEnvironment()
        device = env.device
        # Real WinRT GattDeviceService exposes .uuid; the fake models the
        # characteristics but not that attribute, and the production matcher
        # compares against it (casefolded, because WinRT hands back a Guid
        # whose str() casing is not guaranteed).
        env.service.uuid = uuid.UUID(proto.VOICE_SERVICE_UUID)

        async def timed_out_query(service_uuid, cache_mode):
            return FakeGattServicesResult(FakeGattCommunicationStatus.UNREACHABLE, [])

        device.get_gatt_services_for_uuid_with_cache_mode_async = timed_out_query

        async def scenario():
            session, candidate = self._connect_session(
                env, on_pcm_frame=lambda samples: None
            )
            await session.connect(candidate)
            return session

        with self.assertLogs("ovb_rc003.ble_transport_winrt", level="INFO") as captured:
            session = _run(scenario())
        try:
            self.assertIs(
                session._service,
                env.service,
                "connect() did not adopt the service recovered from the full "
                "enumeration - the timed-out UUID query was treated as final",
            )
            self.assertIn(
                "service step fallback: recovered",
                "\n".join(captured.output),
                "the recovery must be logged; a silent repair is unfalsifiable "
                "in the production log this was diagnosed from",
            )
        finally:
            _run(session.close())

    def test_service_query_timeout_still_raises_when_enumeration_lacks_it(self):
        """The fallback must not swallow a genuine "service absent" verdict.

        When the UUID is missing from the enumeration too there is nothing to
        repair, so connect() has to raise exactly what it raised before the
        fallback existed. This is the control for the test above: without it, a
        fallback that returned *something* unconditionally would still pass.
        """

        env = FakeWinRTEnvironment()
        device = env.device

        async def empty_enumeration():
            return FakeGattServicesResult(FakeGattCommunicationStatus.SUCCESS, [])

        async def timed_out_query(service_uuid, cache_mode):
            return FakeGattServicesResult(FakeGattCommunicationStatus.UNREACHABLE, [])

        device.get_gatt_services_async = empty_enumeration
        device.get_gatt_services_for_uuid_with_cache_mode_async = timed_out_query

        async def scenario():
            session, candidate = self._connect_session(
                env, on_pcm_frame=lambda samples: None
            )
            await session.connect(candidate)
            return session

        with self.assertRaises(ConnectionError) as ctx:
            _run(scenario())
        message = str(ctx.exception)
        self.assertIn("ATVV voice service not found", message)
        # The original failure detail must survive the fallback attempt: the
        # status that caused it is the diagnostic the whole round-3 recovery
        # was diagnosed from, so it must not be replaced by a vaguer message.
        # The fake's status table is a plain int holder with no reverse lookup,
        # so _status_name degrades to UNKNOWN(<code>) here; against real WinRT
        # the same field reads UNREACHABLE.
        self.assertIn("UNKNOWN(1)", message)
        self.assertIn("0 services", message)

    def test_the_service_fallback_stays_out_of_the_way_on_the_happy_path(self):
        """A connect that already works must not change behaviour.

        The fallback is reachable only from the branch that would otherwise
        raise, so on a SUCCESS-with-services query it must not even run. The
        enumeration is made to hold a *different* service object that carries
        the same UUID - if the fallback ran it would pick that one, so the
        identity of session._service is the assertion, not just the absence of
        an exception.
        """

        env = FakeWinRTEnvironment()
        device = env.device

        enumeration_only = FakeGattDeviceService()
        enumeration_only.uuid = uuid.UUID(proto.VOICE_SERVICE_UUID)

        async def enumeration():
            return FakeGattServicesResult(
                FakeGattCommunicationStatus.SUCCESS, [enumeration_only]
            )

        device.get_gatt_services_async = enumeration

        async def scenario():
            session, candidate = self._connect_session(
                env, on_pcm_frame=lambda samples: None
            )
            await session.connect(candidate)
            return session

        with self.assertLogs("ovb_rc003.ble_transport_winrt", level="INFO") as captured:
            session = _run(scenario())
        try:
            self.assertIs(
                session._service,
                env.service,
                "the happy path used the enumeration instead of the service the "
                "UUID-filtered query returned",
            )
            self.assertNotIn(
                "service step fallback",
                "\n".join(captured.output),
                "the fallback ran on a connect that did not need it",
            )
        finally:
            _run(session.close())


class NotificationProcessingTests(unittest.TestCase):
    def test_caps_then_audio_start_then_audio_notification_yields_pcm(self):
        env = FakeWinRTEnvironment()
        pcm_batches = []
        control_events = []

        async def scenario():
            winrt = env.build_winrt_modules()
            session = RC003BleSession(
                on_pcm_frame=pcm_batches.append,
                on_control_event=control_events.append,
                winrt=winrt,
                loop=asyncio.get_event_loop(),
            )
            candidate = identity.RC003Candidate(
                name=env.name, hardware_match=False, handle=env.discovered_info
            )
            await session.connect(candidate)
            return session

        session = _run(scenario())
        try:
            env.control_characteristic.fire(_caps_payload(frame_size=2))
            env.control_characteristic.fire(bytes((proto.OPCODE_AUDIO_START, 0, 0, 1)))
            env.audio_characteristic.fire(bytes((0x00, 0x00)))  # 2 zero bytes -> 4 samples

            self.assertTrue(_wait_until(lambda: len(pcm_batches) > 0))
            self.assertTrue(
                _wait_until(
                    lambda: any(
                        isinstance(e, atvv_session.AudioStarted) for e in control_events
                    )
                )
            )
        finally:
            _run(session.close())

    def test_malformed_control_payload_calls_on_error_not_raise(self):
        env = FakeWinRTEnvironment()
        errors = []

        async def scenario():
            winrt = env.build_winrt_modules()
            session = RC003BleSession(
                on_pcm_frame=lambda samples: None,
                on_error=errors.append,
                winrt=winrt,
                loop=asyncio.get_event_loop(),
            )
            candidate = identity.RC003Candidate(
                name=env.name, hardware_match=False, handle=env.discovered_info
            )
            await session.connect(candidate)
            return session

        session = _run(scenario())
        try:
            # Empty control payload: handle_control() raises ATVVProtocolError.
            env.control_characteristic.fire(b"")
            self.assertTrue(_wait_until(lambda: len(errors) > 0))
            self.assertIsInstance(errors[0], atvv_session.ATVVProtocolError)
        finally:
            _run(session.close())

    def test_disconnect_callback_fires_on_status_change(self):
        env = FakeWinRTEnvironment()
        disconnected = []

        async def scenario():
            winrt = env.build_winrt_modules()
            session = RC003BleSession(
                on_pcm_frame=lambda samples: None,
                on_disconnected=lambda: disconnected.append(True),
                winrt=winrt,
                loop=asyncio.get_event_loop(),
            )
            candidate = identity.RC003Candidate(
                name=env.name, hardware_match=False, handle=env.discovered_info
            )
            await session.connect(candidate)
            return session

        session = _run(scenario())
        try:
            env.device.simulate_disconnect()
            self.assertEqual(disconnected, [True])
        finally:
            _run(session.close())


class SendMicOpenThreadsafeTests(unittest.TestCase):
    """XRBM-018 DoD 4: send_mic_open_threadsafe()'s scheduled write has a
    generation/closing gate, and any write failure that does make it
    through is observed and reported via on_error - not silently dropped as
    an un-awaited fire-and-forget task would be.
    """

    def _connected_session(self, env, **kwargs):
        winrt = env.build_winrt_modules()
        session = RC003BleSession(winrt=winrt, loop=asyncio.get_event_loop(), **kwargs)
        candidate = identity.RC003Candidate(
            name=env.name, hardware_match=False, handle=env.discovered_info
        )
        return session, candidate

    def test_generation_gate_drops_a_write_scheduled_before_a_reconnect(self):
        env = FakeWinRTEnvironment()

        async def scenario():
            session, candidate = self._connected_session(env, on_pcm_frame=lambda samples: None)
            await session.connect(candidate)
            writes_before = len(env.tx_characteristic.write_history)

            session.send_mic_open_threadsafe()  # scheduled with the current generation
            session._generation += 1  # simulate a reconnect bumping generation first
            await asyncio.sleep(0.05)  # give the loop a chance to run the (gated) callback

            self.assertEqual(len(env.tx_characteristic.write_history), writes_before)
            await session.close()

        _run(scenario())

    def test_closing_gate_drops_a_write_scheduled_after_close_started(self):
        env = FakeWinRTEnvironment()

        async def scenario():
            session, candidate = self._connected_session(env, on_pcm_frame=lambda samples: None)
            await session.connect(candidate)
            writes_before = len(env.tx_characteristic.write_history)

            session.send_mic_open_threadsafe()
            session._closing = True  # simulate close() having already started
            await asyncio.sleep(0.05)

            self.assertEqual(len(env.tx_characteristic.write_history), writes_before)
            session._closing = False  # let the real close() below run normally

        _run(scenario())

    def test_a_normal_scheduled_write_lands(self):
        env = FakeWinRTEnvironment()

        async def scenario():
            session, candidate = self._connected_session(env, on_pcm_frame=lambda samples: None)
            await session.connect(candidate)
            writes_before = len(env.tx_characteristic.write_history)

            session.send_mic_open_threadsafe()
            self.assertTrue(
                await _async_wait_until(lambda: len(env.tx_characteristic.write_history) > writes_before)
            )
            self.assertEqual(
                env.tx_characteristic.write_history[-1], session.session.mic_open_command()
            )

            await session.close()

        _run(scenario())

    def test_a_failed_scheduled_write_is_reported_via_on_error(self):
        env = FakeWinRTEnvironment()
        errors = []
        boom = ConnectionError("simulated GATT write failure")

        async def scenario():
            session, candidate = self._connected_session(
                env, on_pcm_frame=lambda samples: None, on_error=errors.append
            )
            await session.connect(candidate)

            def _raise(_payload):
                raise boom

            env.tx_characteristic._on_write = _raise

            session.send_mic_open_threadsafe()
            self.assertTrue(await _async_wait_until(lambda: len(errors) > 0))
            self.assertIs(errors[0], boom)

            env.tx_characteristic._on_write = None
            await session.close()

        _run(scenario())


class CloseCancelsInFlightMicOpenTests(unittest.TestCase):
    """XRBM-018 RETRY 1 P1 #3: close() must cancel/await an ALREADY IN-
    FLIGHT MIC_OPEN write, not merely refuse to schedule a new one. The
    earlier gate-before-scheduling fix (SendMicOpenThreadsafeTests above)
    does nothing once a write has actually started - this proves close()
    now also wins that race, using a controllable blocking write (see
    FakeGattCharacteristic._write_gate) instead of a timing-based sleep.
    """

    def _connected_session(self, env, **kwargs):
        winrt = env.build_winrt_modules()
        session = RC003BleSession(winrt=winrt, loop=asyncio.get_event_loop(), **kwargs)
        candidate = identity.RC003Candidate(
            name=env.name, hardware_match=False, handle=env.discovered_info
        )
        return session, candidate

    def test_close_cancels_and_drains_a_write_already_in_flight(self):
        env = FakeWinRTEnvironment()
        errors = []

        async def scenario():
            session, candidate = self._connected_session(
                env, on_pcm_frame=lambda samples: None, on_error=errors.append
            )
            await session.connect(candidate)
            writes_before = len(env.tx_characteristic.write_history)

            gate = asyncio.Event()  # never set - the write blocks until cancelled
            env.tx_characteristic._write_gate = gate

            session.send_mic_open_threadsafe()
            # Deterministically wait until the write coroutine has actually
            # reached (and is blocked at) the gate - not a fixed sleep.
            self.assertTrue(
                await _async_wait_until(lambda: env.tx_characteristic.write_started_count > 0)
            )
            self.assertEqual(len(session._mic_open_tasks), 1)

            # close() runs while the write is still genuinely in flight.
            await session.close()

            # The write never completed (cancelled before recording it),
            # and close() still fully tore down the GATT resources below -
            # neither raced nor got stuck waiting on it.
            self.assertEqual(len(env.tx_characteristic.write_history), writes_before)
            self.assertEqual(len(session._mic_open_tasks), 0)

        _run(scenario())

        # A routine cancellation during an intentional close() is not a
        # reportable failure - on_error must stay silent for it (it's not
        # actionable: there is nothing left to reconnect).
        self.assertEqual(errors, [])
        self.assertTrue(env.service.closed)
        self.assertTrue(env.device.closed)
        self.assertEqual(env.audio_characteristic.cccd_history[-1], 0)  # NONE == 0
        self.assertEqual(env.control_characteristic.cccd_history[-1], 0)


class CloseWorkerJoinTimeoutTests(unittest.TestCase):
    """XRBM-019 P1 #3: a worker-thread join timeout inside close() must be a
    real close() failure (raised), not merely reported via on_error while
    close() itself returns normally - the previous "report and keep going"
    behavior let app.py's cleanup silently drop the session owner over a
    still-live worker thread anyway (XRBM-018's independent review
    round 2 finding #2). Every other independent GATT cleanup step must
    still be attempted before that raise.
    """

    class _NeverStopsThread:
        """A minimal thread-like stand-in whose join() always returns
        immediately without the thread actually having stopped -
        deterministically exercises the "still alive after join" branch
        without waiting out a real timeout.
        """

        def join(self, timeout=None):
            return None

        def is_alive(self):
            return True

    def test_a_worker_that_never_stops_raises_after_completing_other_cleanup(self):
        env = FakeWinRTEnvironment()
        errors = []

        async def scenario():
            winrt = env.build_winrt_modules()
            session = RC003BleSession(
                on_pcm_frame=lambda samples: None,
                on_error=errors.append,
                winrt=winrt,
                loop=asyncio.get_event_loop(),
            )
            candidate = identity.RC003Candidate(
                name=env.name, hardware_match=False, handle=env.discovered_info
            )
            await session.connect(candidate)

            stuck_thread = self._NeverStopsThread()
            session._worker_thread = stuck_thread

            with self.assertRaises(RuntimeError) as ctx:
                await session.close()
            self.assertIn("did not stop", str(ctx.exception))

            # Not hidden: the still-alive thread reference is left in place
            # rather than cleared to pretend it stopped.
            self.assertIs(session._worker_thread, stuck_thread)
            # This specific failure is now surfaced via the raise itself,
            # not (redundantly/confusingly) via on_error too.
            self.assertEqual(errors, [])

        _run(scenario())

        # Every other independent GATT cleanup step still ran despite the
        # worker not stopping: CCCD written back to NONE, tokens removed,
        # service/device closed.
        self.assertEqual(env.audio_characteristic.cccd_history[-1], 0)  # NONE == 0
        self.assertEqual(env.control_characteristic.cccd_history[-1], 0)
        self.assertTrue(env.service.closed)
        self.assertTrue(env.device.closed)
        self.assertEqual(len(env.audio_characteristic._handlers), 0)
        self.assertEqual(len(env.control_characteristic._handlers), 0)


class WorkerSurvivesAConsumerCallbackThatRaisesTests(unittest.TestCase):
    """A consumer callback that raises must not end the worker thread.

    ``_process_control`` calls ``_on_control_event``, which is consumer code:
    ``app.py``'s ``_on_control_event`` takes ``_voice_trigger_lock`` and can
    reach ``request_reconnect()`` -> ``call_soon_threadsafe``, which raises
    ``RuntimeError: Event loop is closed`` once the loop is gone. That frame
    used to be the outermost frame of the worker thread, so the thread died -
    and ``close()``'s ``is_alive()`` check reports a thread that died of an
    exception and a thread that returned cleanly identically, so ``close()``
    reported success and no reconnect was requested.

    These tests assert the property that was missing: after a raising callback,
    the worker is still consuming. They are written to fail against the
    pre-fix code (where the exception propagates out of ``_worker_loop``),
    which is the only thing that makes them worth having.
    """

    @staticmethod
    def _raiser(exc: BaseException):
        def callback(_payload):
            raise exc

        return callback

    def _session(self, env, **kwargs):
        winrt = env.build_winrt_modules()
        session = RC003BleSession(winrt=winrt, loop=asyncio.get_event_loop(), **kwargs)
        candidate = identity.RC003Candidate(
            name=env.name, hardware_match=False, handle=env.discovered_info
        )
        return session, candidate

    def test_a_raising_control_callback_does_not_kill_the_worker(self):
        env = FakeWinRTEnvironment()
        errors = []
        later = []

        async def scenario():
            session, candidate = self._session(
                env,
                on_pcm_frame=lambda samples: None,
                on_control_event=self._raiser(RuntimeError("Event loop is closed")),
                on_error=errors.append,
            )
            await session.connect(candidate)
            return session

        session = _run(scenario())
        try:
            env.control_characteristic.fire(_caps_payload(frame_size=2))
            env.control_characteristic.fire(
                bytes((proto.OPCODE_AUDIO_START, 0, 0, 1))
            )

            # Every control frame reaches the raising callback, so the count is
            # however many of those frames arrived - not a fixed 1. Assert the
            # count *changed* rather than equal a number, or this test encodes
            # the fake's frame delivery instead of the property under test.
            self.assertTrue(_wait_until(lambda: len(errors) >= 1))
            self.assertTrue(all(isinstance(e, RuntimeError) for e in errors))
            # ... the worker thread is still alive ...
            self.assertTrue(session._worker_thread.is_alive())

            # ... and it still delivers: swap in a working callback and prove a
            # subsequent audio notification is processed. Without the fix the
            # thread is already dead here and pcm_batches stays empty.
            session._on_pcm_frame = later.append
            env.audio_characteristic.fire(bytes((0x00, 0x00)))
            self.assertTrue(_wait_until(lambda: len(later) > 0))
        finally:
            _run(session.close())

    def test_a_raising_audio_callback_does_not_kill_the_worker(self):
        env = FakeWinRTEnvironment()
        errors = []

        async def scenario():
            session, candidate = self._session(
                env,
                on_pcm_frame=self._raiser(ValueError("boom")),
                on_error=errors.append,
            )
            await session.connect(candidate)
            return session

        session = _run(scenario())
        try:
            env.control_characteristic.fire(_caps_payload(frame_size=2))
            env.control_characteristic.fire(
                bytes((proto.OPCODE_AUDIO_START, 0, 0, 1))
            )
            env.audio_characteristic.fire(bytes((0x00, 0x00)))

            self.assertTrue(_wait_until(lambda: len(errors) == 1))
            self.assertIsInstance(errors[0], ValueError)
            self.assertTrue(session._worker_thread.is_alive())
        finally:
            _run(session.close())

    def test_a_raising_on_error_does_not_kill_the_worker_either(self):
        """The reporting path must not reintroduce the bug it reports.

        If the consumer's own ``on_error`` raises, that exception would escape
        the same outermost frame and kill the thread - so the guard around
        ``on_error`` is load-bearing, not defensive decoration.
        """

        env = FakeWinRTEnvironment()
        seen = []

        def exploding_on_error(exc):
            seen.append(exc)
            raise RuntimeError("the reporter itself raised")

        async def scenario():
            session, candidate = self._session(
                env,
                on_pcm_frame=lambda samples: None,
                on_control_event=self._raiser(RuntimeError("first failure")),
                on_error=exploding_on_error,
            )
            await session.connect(candidate)
            return session

        session = _run(scenario())
        try:
            env.control_characteristic.fire(_caps_payload(frame_size=2))
            self.assertTrue(_wait_until(lambda: len(seen) == 1))
            # The reporter raised, and the thread is alive regardless.
            self.assertTrue(session._worker_thread.is_alive())
        finally:
            _run(session.close())

    def test_an_unhandled_exception_still_makes_close_report_its_real_state(self):
        """Pre-fix, a thread killed by an exception read as a clean stop.

        This is the property that made the bug invisible rather than loud, so
        it is asserted directly: whatever the worker's fate, ``close()`` must
        not be able to report success over a thread that died from an
        exception. With the fix the thread is alive, so ``close()`` joins it
        cleanly and clears the reference - the honest outcome for a healthy
        loop.
        """

        env = FakeWinRTEnvironment()
        errors = []

        async def scenario():
            session, candidate = self._session(
                env,
                on_pcm_frame=lambda samples: None,
                on_control_event=self._raiser(RuntimeError("Event loop is closed")),
                on_error=errors.append,
            )
            await session.connect(candidate)
            return session

        session = _run(scenario())
        env.control_characteristic.fire(_caps_payload(frame_size=2))
        self.assertTrue(_wait_until(lambda: len(errors) == 1))

        _run(session.close())
        self.assertIsNone(session._worker_thread)
        self.assertEqual(len(env.audio_characteristic._handlers), 0)


class CloseTests(unittest.TestCase):
    def test_close_writes_cccd_none_and_closes_service_and_device(self):
        env = FakeWinRTEnvironment()

        async def scenario():
            winrt = env.build_winrt_modules()
            session = RC003BleSession(
                on_pcm_frame=lambda samples: None,
                winrt=winrt,
                loop=asyncio.get_event_loop(),
            )
            candidate = identity.RC003Candidate(
                name=env.name, hardware_match=False, handle=env.discovered_info
            )
            await session.connect(candidate)
            await session.close()

        _run(scenario())

        self.assertEqual(env.audio_characteristic.cccd_history[-1], 0)  # NONE == 0
        self.assertEqual(env.control_characteristic.cccd_history[-1], 0)
        self.assertTrue(env.service.closed)
        self.assertTrue(env.device.closed)
        # Both characteristics' tokens must have been removed (fakes assert
        # the exact token on remove_value_changed - if this didn't raise,
        # the tokens matched).
        self.assertEqual(len(env.audio_characteristic._handlers), 0)
        self.assertEqual(len(env.control_characteristic._handlers), 0)
        self.assertEqual(len(env.device._connection_status_handlers), 0)

    def test_close_sends_mic_close_if_a_mic_session_was_open(self):
        env = FakeWinRTEnvironment()

        async def scenario():
            winrt = env.build_winrt_modules()
            session = RC003BleSession(
                on_pcm_frame=lambda samples: None,
                winrt=winrt,
                loop=asyncio.get_event_loop(),
            )
            candidate = identity.RC003Candidate(
                name=env.name, hardware_match=False, handle=env.discovered_info
            )
            await session.connect(candidate)
            env.control_characteristic.fire(_caps_payload())
            env.control_characteristic.fire(bytes((proto.OPCODE_AUDIO_START, 0, 0, 5)))
            self.assertTrue(_wait_until(lambda: session.session.mic_open))
            await session.close()

        _run(scenario())
        self.assertEqual(env.tx_characteristic.write_history[-1][0], 0x0D)  # MIC_CLOSE opcode

    def test_a_mic_close_write_failure_still_lets_the_rest_of_cleanup_run(self):
        """XRBM-018 RETRY 1 item 6: the MIC_CLOSE write's except clause must
        catch more than just ConnectionError - any exception the write
        raises must never abort the unsubscribe/service/device cleanup
        after it.
        """

        env = FakeWinRTEnvironment()

        async def scenario():
            winrt = env.build_winrt_modules()
            session = RC003BleSession(
                on_pcm_frame=lambda samples: None,
                winrt=winrt,
                loop=asyncio.get_event_loop(),
            )
            candidate = identity.RC003Candidate(
                name=env.name, hardware_match=False, handle=env.discovered_info
            )
            await session.connect(candidate)
            env.control_characteristic.fire(_caps_payload())
            env.control_characteristic.fire(bytes((proto.OPCODE_AUDIO_START, 0, 0, 5)))
            self.assertTrue(_wait_until(lambda: session.session.mic_open))

            def _raise(_payload):
                raise RuntimeError("simulated non-ConnectionError MIC_CLOSE failure")

            env.tx_characteristic._on_write = _raise
            await session.close()  # must not raise

        _run(scenario())

        self.assertTrue(env.service.closed)
        self.assertTrue(env.device.closed)
        self.assertEqual(env.audio_characteristic.cccd_history[-1], 0)  # NONE == 0
        self.assertEqual(env.control_characteristic.cccd_history[-1], 0)
        self.assertEqual(len(env.audio_characteristic._handlers), 0)
        self.assertEqual(len(env.control_characteristic._handlers), 0)


class TerminalOsErrorClassificationTests(unittest.TestCase):
    """Port of Mac ``0af93c3``'s ``shouldReleaseCentral`` decision to the
    WinRT-shaped call sites in ``ble_transport_winrt.connect()``.

    On the Mac side, ``CBCentralManager.state`` is a real enum
    (``.unauthorized`` / ``.unsupported`` / ``.poweredOff`` etc.), and the
    bridge classifies the transition with a ``shouldReleaseCentral`` field.
    The WinRT layer surfaces the same condition as either a
    ``PermissionError`` (most common) or an ``OSError`` whose ``winerror``
    is one of the documented BLE-adapter-permanent HRESULTs
    (``E_ACCESSDENIED`` = 0x80070005, ``ERROR_NOT_SUPPORTED`` = 0x800704CD).

    These tests pin down which errors get reclassified so that
    ``connection_supervisor.run_forever`` can stop retrying instead of
    spinning forever against an unusable adapter.
    """

    def test_permission_error_is_terminal(self):
        self.assertTrue(_is_terminal_os_error(PermissionError("user denied")))

    def test_oserror_with_e_accessdenied_is_terminal(self):
        # 0x80070005 = E_ACCESSDENIED = 2147942405
        self.assertTrue(_is_terminal_os_error(OSError(2147942405, "Access is denied.")))

    def test_oserror_with_error_not_supported_is_terminal(self):
        # 0x800704CD = ERROR_NOT_SUPPORTED = 2147943629
        self.assertTrue(_is_terminal_os_error(OSError(2147943629, "Not supported")))

    def test_oserror_with_generic_e_fail_is_not_terminal(self):
        # 0x80004005 = E_FAIL = 2147500033 (transient - keep retrying)
        self.assertFalse(_is_terminal_os_error(OSError(2147500033, "unspecified failure")))

    def test_oserror_with_zero_winerror_is_not_terminal(self):
        # errno-only OSError (no winerror) is transient
        self.assertFalse(_is_terminal_os_error(OSError(0, "connection refused")))

    def test_unrelated_exception_is_not_terminal(self):
        self.assertFalse(_is_terminal_os_error(ValueError("noise")))

    def test_already_terminal_connection_error_is_not_reclassified(self):
        # TerminalConnectionError is the *result* of the classification, not
        # a source - it must not be wrapped into itself.
        from ovb_rc003.connection_supervisor import TerminalConnectionError

        self.assertFalse(_is_terminal_os_error(TerminalConnectionError("already terminal")))


class BlockedConsumerDoesNotStallTheDecoderTests(unittest.TestCase):
    """A consumer callback that blocks must not stop the decoder draining.

    ``_process_control`` -> ``_on_control_event`` -> ``app.py``'s handler is
    consumer code, and on the ``ipc`` transport it ends at a bare blocking
    ``WriteFile`` with no timeout (``voice_trigger.py``'s ``_PipeClient.send``,
    measured at 1478.6 ms against a peer that stops reading). While the worker
    ran that inline, it stopped draining ``_event_queue`` for the whole stall -
    and that queue has 64 slots at ~67 notifications/s, i.e. 0.96 s of headroom.
    The overflow policy then drops the *oldest* item.

    These tests assert the property the split exists to create: the decoder
    keeps consuming while a consumer call is wedged. They are written to fail
    against the pre-fix code (where ``_worker_dispatch`` runs inline on the
    decode thread), which is the only thing that makes them worth having.
    """

    def _connected(self, env, **kwargs):
        """Connect a session on a loop this test owns and can close.

        Two deliberate differences from the older helper in ``ConnectTests``,
        both of which are traps rather than style:

        - a loop is *installed* for this thread first. The rest of this file
          passes ``asyncio.get_event_loop()`` and only works because an earlier
          test left one installed; under ``unittest discover`` that is not
          guaranteed and it raises "There is no current event loop".
        - that same loop is what runs ``connect()``. ``_run`` creates and then
          *closes* its own loop, so a session holding it would have a dead loop
          for ``call_soon_threadsafe`` - the very condition B2's test is about.
          Here the session's loop outlives the connect, as it does in the
          bridge, and the caller closes it via ``_close_session``.
        """

        # Create and install a loop unconditionally rather than probing for
        # one: every probing form (get_event_loop, the policy's version) emits
        # a DeprecationWarning when no loop is set, which is exactly the state
        # this class must tolerate. A fresh loop per test is also what the
        # session's call_soon_threadsafe path needs - a stale, closed loop is
        # the B2 failure mode itself.
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        winrt = env.build_winrt_modules()
        session = RC003BleSession(winrt=winrt, loop=loop, **kwargs)
        candidate = identity.RC003Candidate(
            name=env.name, hardware_match=False, handle=env.discovered_info
        )
        loop.run_until_complete(session.connect(candidate))
        return session

    @staticmethod
    def _close_session(session):
        """Close a session and its loop, without assuming either is alive."""

        loop = session._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.run_until_complete(session.close())
            except Exception:
                pass
            finally:
                loop.close()
                asyncio.set_event_loop(None)

    def test_the_decoder_keeps_running_while_a_consumer_callback_blocks(self):
        """The load-bearing assertion for B1/P3.

        A consumer that blocks on a real ``threading.Event`` (standing in for
        the un-timed pipe write) must not stop the *decode* thread from picking
        the queue empty. Pre-fix the two are the same thread, so the queue can
        never drain while the callback is inside its wait, and the wait below
        times out.
        """

        env = FakeWinRTEnvironment()
        entered = threading.Event()
        release = threading.Event()
        audio_seen = []

        def blocking_consumer(_event):
            entered.set()
            # Bounded so a failure is a test failure, not a hung suite. Long
            # enough that a decode thread sharing this frame is still inside
            # it when the assertions below run.
            release.wait(timeout=5.0)

        session = self._connected(
            env,
            # frame_size=2 and 2-byte payloads so each fired notification
            # produces a decoded batch: the point is to observe delivery
            # *after* the block, so the frames must actually yield samples.
            on_pcm_frame=audio_seen.append,
            on_control_event=blocking_consumer,
        )
        try:
            env.control_characteristic.fire(_caps_payload(frame_size=2))
            self.assertTrue(entered.wait(timeout=2.0), "consumer never ran")

            # The consumer is wedged right now. Feed audio frames behind it and
            # require the *decode* thread to have drained them into the dispatch
            # queue - that is the whole fix, observed directly.
            for _ in range(8):
                env.audio_characteristic.fire(bytes((0x00, 0x00)))

            self.assertTrue(
                _wait_until(lambda: session._event_queue.qsize() == 0),
                "the decode queue never drained while a consumer callback blocked",
            )
            # ... and nothing was reported dropped on the decode side ...
            self.assertEqual(session.dropped_event_count, 0)
            # ... and the decoder itself is healthy ...
            self.assertTrue(session._worker_thread.is_alive())

            release.set()

            # Once the consumer returns, the backlog is delivered in order.
            self.assertTrue(
                _wait_until(lambda: len(audio_seen) >= 8),
                f"only {len(audio_seen)} of 8 queued audio batches arrived after release",
            )
        finally:
            release.set()
            self._close_session(session)

    def test_close_drains_the_dispatch_queue_and_stops_the_dispatch_thread(self):
        """close() must own the dispatch thread, not merely the decoder.

        This is the discriminator for the split, and it is stated as structure
        rather than timing so it cannot pass by accident: after ``close()`` a
        restart must find no dispatch thread and no queued events. Pre-fix there
        is no dispatch thread at all, so ``_dispatch_thread`` does not exist and
        the queue is never drained from this side - the test cannot pass on the
        old code.
        """

        env = FakeWinRTEnvironment()
        session = self._connected(
            env,
            on_pcm_frame=lambda samples: None,
            on_control_event=lambda _event: None,
        )
        try:
            env.control_characteristic.fire(_caps_payload(frame_size=2))
            self.assertTrue(_wait_until(lambda: session._worker_thread.is_alive()))
            self.assertTrue(session._dispatch_thread.is_alive())

            # Queue something the dispatcher will never get to, so close() has
            # a non-empty queue to drain rather than an incidentally-empty one.
            session._dispatch_stop.set()
            session._dispatch_queue.put(
                (session._generation, "audio", bytes((0x00, 0x00)))
            )
        finally:
            self._close_session(session)

        self.assertIsNone(session._dispatch_thread)
        self.assertEqual(session._dispatch_queue.qsize(), 0)
        self.assertIsNone(session._worker_thread)

    def test_close_reports_failure_when_the_dispatch_thread_will_not_stop(self):
        """A wedged dispatcher must not be reported as a clean teardown.

        The hazard the split introduces: a consumer call that blocks past the
        join budget outlives ``close()``. This asserts the failure is loud -
        the same discipline the worker join already had, which is the whole
        reason this class has a ``worker_join_failed`` path to reuse.
        """

        env = FakeWinRTEnvironment()
        entered = threading.Event()
        release = threading.Event()

        def wedged_consumer(_event):
            entered.set()
            release.wait(timeout=10.0)

        session = self._connected(
            env,
            on_pcm_frame=lambda samples: None,
            on_control_event=wedged_consumer,
        )
        try:
            env.control_characteristic.fire(_caps_payload(frame_size=2))
            self.assertTrue(entered.wait(timeout=2.0), "consumer never ran")

            # Shrink this instance's join budget so the test is fast and
            # deterministic: the wedged consumer is released only after close()
            # has already given up on it.
            original_join = threading.Thread.join

            def short_join(self, timeout=None):
                return original_join(self, 0.2)

            threading.Thread.join = short_join
            try:
                with self.assertRaises(RuntimeError) as caught:
                    # Run close() on the session's own loop, so any
                    # call_soon_threadsafe from teardown lands somewhere real -
                    # and let the RuntimeError propagate, which is the point.
                    session._loop.run_until_complete(session.close())
            finally:
                threading.Thread.join = original_join

            self.assertIn("did not stop", str(caught.exception))
        finally:
            release.set()
            if session._dispatch_thread is not None:
                session._dispatch_thread.join(timeout=5.0)
            if session._worker_thread is not None:
                session._worker_thread.join(timeout=5.0)
            self._close_session(session)

    def test_a_full_dispatch_queue_drops_rather_than_blocking_the_decoder(self):
        """Never block the decode thread, even with the dispatch queue full.

        A blocking ``put`` would reintroduce B1 by another route: the stall
        would move from the consumer's frame onto the decoder's. Proving this by
        racing notification fires against the dispatch thread is
        timing-dependent - whether the queue fills first is not something this
        test should encode - so the queue is filled deterministically by calling
        the hand-off directly while the consumer is wedged, and the *invariant*
        is asserted: the call returns, drops are counted, nothing raises, and
        the decode side stays live.
        """

        from ovb_rc003.ble_transport_winrt import _DISPATCH_QUEUE_MAXSIZE

        env = FakeWinRTEnvironment()
        entered = threading.Event()
        release = threading.Event()
        errors = []

        def blocking_consumer(_event):
            entered.set()
            release.wait(timeout=5.0)

        session = self._connected(
            env,
            on_pcm_frame=lambda samples: None,
            on_control_event=blocking_consumer,
            on_error=errors.append,
        )
        try:
            env.control_characteristic.fire(_caps_payload(frame_size=4))
            self.assertTrue(entered.wait(timeout=2.0), "consumer never ran")

            # The consumer holds the only dispatch thread, so everything below
            # stays queued. Overflow the bound deliberately; a blocking put
            # would wedge this test the way it would wedge the decoder.
            for i in range(_DISPATCH_QUEUE_MAXSIZE + 32):
                session._enqueue_dispatch(session._generation, "audio", bytes((0x00, 0x00)))

            # The hand-off never raised and accounted for the excess itself.
            self.assertGreater(session.dropped_dispatch_count, 0)
            self.assertLessEqual(session._dispatch_queue.qsize(), _DISPATCH_QUEUE_MAXSIZE)
            # ... and the decode side is untouched by it.
            self.assertTrue(session._worker_thread.is_alive())
            self.assertEqual(session.dropped_event_count, 0)
            # The decoder never saw a queue.Full escape its own frame.
            self.assertEqual([e for e in errors if isinstance(e, Exception)], [])
        finally:
            release.set()
            self._close_session(session)


if __name__ == "__main__":
    unittest.main()
