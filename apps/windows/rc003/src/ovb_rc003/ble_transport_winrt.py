"""WinRT-based BLE transport: RC003 discovery and the ATVV GATT connection.

Windows-only, and NOT exercised against real hardware in this candidate (no
device pairing/control happens in this repository or its tests - see the
project's hard boundary against operating real devices). Importing this
module never fails without the optional ``winrt-Windows.*`` packages
installed; only calling its async functions does, with a clear error.

Dependency closure (XRBM-024): ``discover_candidates()``'s
``find_all_async_aqs_filter()`` call returns a
``Windows.Foundation.IAsyncOperation``, and iterating the resulting
``DeviceInformationCollection`` uses a ``Windows.Foundation.Collections``
``IIterator`` - both projections are exact ``3.2.1`` pins in
requirements.txt and PyInstaller hidden imports even though this module
never imports either module by name (see ``_import_winrt()``, which
imports both explicitly purely to turn a missing pin into this module's own
``WinRTUnavailableError`` instead of a raw ``ModuleNotFoundError`` from
inside an awaited coroutine).

WinRT call surface (fixed after XRBM-014 review RETRY P1 #1, and again after
review round 2 P1 #2 - see XRBM-014's independent review): every
call below is written to match the locked ``winrt-Windows.*==3.2.1``
Python projection's actual signatures rather than the earlier,
deterministically-wrong drafts:

- Discovery uses ``BluetoothLEDevice.get_device_selector_from_pairing_state(True)``
  (a synchronous static method on ``BluetoothLEDevice``, not
  ``GattDeviceService``) passed to
  ``DeviceInformation.find_all_async_aqs_filter(selector)`` (the locked
  3.2.1 stubs expose the AQS-filtered overload under this distinct method
  name, not as a second positional argument on the no-arg
  ``find_all_async()``). This is the fix for round 2 P1 #2: the previous
  draft got a ``DeviceInformation.id`` from
  ``GattDeviceService.get_device_selector_from_uuid()``, which enumerates
  GATT *service-instance* paths - a different WinRT ID domain from the BLE
  *device* ID ``BluetoothLEDevice.from_id_async()`` requires. Every
  ``DeviceInformation.id`` this module ever calls ``from_id_async`` with now
  comes exclusively from the paired-BLE-device selector.
- After ``from_id_async`` opens the device, ``connect()`` still calls
  ``get_gatt_services_for_uuid_async`` for the ATVV voice service UUID and
  raises if it is absent - this is the "verify the ATVV service after
  opening" half of the same fix: a device that happens to answer
  ``from_id_async`` but does not expose the ATVV service is rejected here,
  not assumed compatible just because discovery found it.
- Every GATT UUID is converted to ``uuid.UUID`` before being passed to
  ``get_gatt_services_for_uuid_async``/``get_characteristics_for_uuid_async``
  - the projection requires a real ``uuid.UUID``, not a string.
- ``write_value_with_result_async`` returns a ``GattWriteResult`` object;
  its ``.status`` attribute is compared to ``GattCommunicationStatus``, not
  the result object itself.
- Notification subscriptions are tracked by the ``EventRegistrationToken``
  that ``add_value_changed``/``add_connection_status_changed`` return, and
  cleanup calls ``remove_value_changed``/``remove_connection_status_changed``
  with that exact token - not with the original callback.
- ``close()`` writes the CCCD value back to ``NONE`` on both subscribed
  characteristics, removes both notification handlers and the connection-
  status handler by token, then closes the ``GattDeviceService`` and the
  ``BluetoothLEDevice`` (both implement ``IClosable``).
- ``BluetoothLEDevice.add_connection_status_changed`` is wired so a real
  disconnect is observed and reported via ``on_disconnected`` instead of the
  session silently waiting forever - see connection_supervisor.py for how
  app.py turns that into a reconnect.

These signatures are believed correct against the locked wheel's ``.pyi``
stubs per the review's own citation, but remain UNVERIFIED against a live
WinRT runtime and real hardware - flagged as a real 待核验 item in
this package's top-level README.md "Known gaps" section. tests/test_ble_transport_contract.py
exercises this module's call shape (method names, argument types, token
plumbing) against an in-repo fake WinRT projection that mimics the same
signatures, so at least internal consistency is covered by an automated,
cross-platform test - not a substitute for real-hardware verification, but
not nothing either.

Threading/blocking (XRBM-014 review RETRY P1 #4 / P2 audio threading): the
notification callbacks WinRT invokes (``_handle_control_notification``,
``_handle_audio_notification``) do nothing but a non-blocking, bounded,
drop-oldest-on-full queue push. A single dedicated worker thread (not the
thread WinRT invoked the callback on) pulls from that queue, decodes ATVV
audio/control frames through the (single-threaded-by-design)
``atvv_session.ATVVSession``, and forwards results to ``on_pcm_frame``/
``on_control_event``. Queued items are tagged with a per-``connect()``
generation counter; the worker drops any item whose generation doesn't
match the current one, so audio/control events queued by a previous,
already-torn-down session can never be processed after a reconnect.
"""

from __future__ import annotations

import asyncio
import logging
import os
import queue
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, List, Optional

from . import atvv_protocol as proto
from . import atvv_session
from . import identity
from .connection_supervisor import TerminalConnectionError

PcmCallback = Callable[[List[int]], None]
ControlEventCallback = Callable[[object], None]
ErrorCallback = Callable[[BaseException], None]
DisconnectedCallback = Callable[[], None]

_QUEUE_MAXSIZE = 64
_WORKER_POLL_SECONDS = 0.2
# The decode queue above is sized against the *notification* rate (~67/s ->
# 0.96 s of headroom), so the worker must stay cheap. It used to run the
# consumer callbacks inline, and one of those is a bare blocking ``WriteFile``
# on the named pipe with no timeout - measured at 1478.6 ms, which overflows
# the decode queue and drops the oldest item (see _enqueue). The dispatch queue
# therefore has to be large enough that a stalled consumer cannot make the
# *decoder* drop frames: it accumulates decoded events for as long as one
# consumer call is wedged, and 256 covers ~3.8 s of the same notification rate.
# Depth is deliberately different from the decode queue on purpose - this
# queue protects the link, that one bounds latency.
_DISPATCH_QUEUE_MAXSIZE = 256


class WinRTUnavailableError(Exception):
    """Raised when the optional winrt Bluetooth packages are not installed."""


# HRESULTs that mean "this adapter is permanently unusable for this process
# and we should not retry" - see connection_supervisor.TerminalConnectionError
# and the Mac port 0af93c3 shouldReleaseCentral decision. Anything else
# (timeout, ATT failure, the device moved out of range, transient radio
# contention) stays as a transient ConnectionError and the supervisor's
# exponential-backoff retry loop continues to handle it.
_TERMINAL_BLE_WIN32_HRESULT_CODES = frozenset(
    {
        0x80070005,  # E_ACCESSDENIED - user / policy revoked BLE permission
        0x800704CD,  # ERROR_NOT_SUPPORTED - hardware has no BLE / wrong role
    }
)


def _is_terminal_os_error(exc: BaseException) -> bool:
    """True iff ``exc`` is a ``PermissionError`` or ``OSError`` whose
    underlying Win32 code means the adapter is permanently unusable.

    ``OSError`` on Windows is sometimes constructed with no ``winerror``
    (pure-Python ``OSError(...)`` from inside the WinRT projection), in
    which case ``winerror`` is ``None`` and we treat the error as transient
    so the supervisor keeps retrying rather than locking up against an
    unrelated filesystem/network error path that happened to surface as
    ``OSError``.
    """

    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        code = getattr(exc, "winerror", None)
        if code is None:
            code = getattr(exc, "errno", None)
        if code in _TERMINAL_BLE_WIN32_HRESULT_CODES:
            return True
    return False


@dataclass(frozen=True)
class WinRTModules:
    """Everything ble_transport_winrt.py needs from the winrt packages,
    grouped so tests can inject an in-memory fake implementing the same
    call shape instead of requiring the real packages to be installed.
    """

    bluetooth_le_device: Any
    bluetooth_connection_status: Any
    gatt_communication_status: Any
    cccd_value: Any
    device_information: Any
    data_writer_factory: Callable[[], Any]
    bluetooth_cache_mode: Any


def _import_winrt() -> WinRTModules:
    try:
        from winrt.windows.devices.bluetooth import (
            BluetoothCacheMode,
            BluetoothConnectionStatus,
            BluetoothLEDevice,
        )
        from winrt.windows.devices.bluetooth.genericattributeprofile import (
            GattClientCharacteristicConfigurationDescriptorValue,
            GattCommunicationStatus,
        )
        from winrt.windows.devices.enumeration import DeviceInformation
        from winrt.windows.storage.streams import DataWriter

        # XRBM-024: not referenced by name anywhere below - discovered only
        # when a real WinRT call is awaited (DeviceInformation.find_all_
        # async_aqs_filter() returns a Windows.Foundation.IAsyncOperation;
        # iterating its result uses a Windows.Foundation.Collections
        # IIterator) - so importing them here, up front, turns a missing
        # projection into this function's clean WinRTUnavailableError
        # instead of a raw ModuleNotFoundError surfacing deep inside an
        # awaited coroutine (see requirements.txt's XRBM-024 comment for the
        # exact red evidence this closes).
        import winrt.windows.foundation  # noqa: F401
        import winrt.windows.foundation.collections  # noqa: F401
    except ImportError as exc:  # pragma: no cover - exercised only on Windows
        raise WinRTUnavailableError(
            "winrt Bluetooth packages are not installed; install "
            "requirements.txt inside a Windows virtual environment"
        ) from exc
    return WinRTModules(
        bluetooth_le_device=BluetoothLEDevice,
        bluetooth_connection_status=BluetoothConnectionStatus,
        gatt_communication_status=GattCommunicationStatus,
        cccd_value=GattClientCharacteristicConfigurationDescriptorValue,
        device_information=DeviceInformation,
        data_writer_factory=DataWriter,
        bluetooth_cache_mode=BluetoothCacheMode,
    )


def _status_name(winrt: WinRTModules, status: Any) -> str:
    """Resolve a ``GattCommunicationStatus`` value to its symbolic name.

    winrt enums do NOT expose a ``_VALUES_TO_NAMES`` dict; they expose the
    enum members directly, so ``GattCommunicationStatus(value).name`` is the
    way to recover ``SUCCESS`` / ``UNREACHABLE`` / ``PROTOCOL_ERROR`` /
    ``ACCESS_DENIED``. On the in-repo test fake the enum is a plain
    int-constant class, so the lookup raises and falls back to
    ``UNKNOWN(<int>)`` - the integer is always preserved so a production
    line can still be mapped back to the canonical enum value.
    """

    try:
        return winrt.gatt_communication_status(int(status)).name
    except (ValueError, AttributeError, TypeError):
        return f"UNKNOWN({int(status)})"


def _service_from_enumeration(
    populate_result: Any, service_uuid: uuid.UUID, log: logging.Logger
) -> Any:
    """Recover the ATVV service from the full enumeration we already made.

    ``connect()`` makes two service calls, and only the second one fails:

    * ``populate step`` - ``get_gatt_services_async()``, a full-table
      enumeration. The production log shows 824/824 of these returning
      SUCCESS (0) with ``services_count=9``, in ~0.2 s. Fast and
      unconditional: Windows answers this from its persisted per-device
      GATT cache, without touching the radio.
    * ``service step`` - ``get_gatt_services_for_uuid_with_cache_mode_async``
      with UNCACHED. This one goes to the wire. It is the call 812 connect
      attempts died on, and its failures are bimodal in a way that names the
      cause: the 703 "ATVV voice service not found" failures all ended
      2.76-7.70 s after populate (median 7.687 s, and *zero* of them under
      1 s) while the 98 attempts that succeeded finished in 0.49-6.87 s.
      Every failure lands just past the slowest success - that is a timeout
      ceiling, not a permission or protocol error, and it is reached while
      the radio is still bringing the link up. Re-trying is what eventually
      works: each attempt nudges the link further along, which is why the
      app "takes a few goes to connect".

    So when the wire query comes back without a usable service, fall back to
    the enumeration we were already handed for free instead of throwing the
    attempt away. This is strictly a repair of a failed attempt: it is only
    reached on the branch that would otherwise raise, so no currently
    successful connect can change behaviour, and if the UUID is missing from
    the enumeration too the caller raises exactly as before.

    Returns the matching service, or ``None`` when the enumeration does not
    contain it either.
    """
    wanted = str(service_uuid).casefold()
    enumerated = list(getattr(populate_result, "services", None) or [])
    uuids = [str(getattr(service, "uuid", "")).casefold() for service in enumerated]
    log.info(
        "service step fallback: uuid-filtered query yielded no service, "
        "searching the full enumeration count=%d wanted=%s uuids=%s",
        len(uuids),
        wanted,
        uuids,
    )
    for service, enumerated_uuid in zip(enumerated, uuids):
        if enumerated_uuid == wanted:
            log.info(
                "service step fallback: recovered %s from the full enumeration",
                wanted,
            )
            return service
    log.info(
        "service step fallback: %s absent from the full enumeration too",
        wanted,
    )
    return None


def bluetooth_address_from_device_id(device_id: Any) -> Optional[int]:
    """The remote 48-bit BLE address encoded in a paired device id, or ``None``.

    The paired-BLE-device selector used by :func:`discover_candidates` returns
    ids shaped like ``BluetoothLE#BluetoothLE<adapter>-<remote>``, where both
    addresses are colon-separated hex octets and the remote is the final label.
    The result is the integer form carried by
    ``BluetoothLEAdvertisementReceivedEventArgs.bluetooth_address`` (the six
    octets of the remote label packed big-endian; no literal example is kept
    here on purpose - see ``test_privacy_contract``).

    Pure and tolerant: any other shape - a GATT-service id, a test handle, a
    non-string - yields ``None`` so the caller can fall back to name matching
    instead of raising. Nothing is stored by this function.
    """

    if not isinstance(device_id, str):
        return None
    tail = device_id.rsplit("-", 1)[-1].strip()
    octets = tail.split(":")
    if len(octets) != 6:
        return None
    value = 0
    for text in octets:
        if not 1 <= len(text) <= 2:
            return None
        try:
            octet = int(text, 16)
        except ValueError:
            return None
        if not 0 <= octet <= 0xFF:
            return None
        value = (value << 8) | octet
    return value


async def discover_candidates(
    winrt: Optional[WinRTModules] = None,
) -> List[identity.RC003Candidate]:
    """Enumerate currently-paired BLE devices.

    Each returned candidate's ``handle`` is the WinRT ``DeviceInformation``
    object needed to connect; nothing about the device is persisted here.

    Uses ``BluetoothLEDevice.get_device_selector_from_pairing_state(True)``
    (XRBM-018, fixing XRBM-014 review round 2 P1 #2) so every
    ``DeviceInformation.id`` returned here is a genuine BLE-device-domain ID
    - the only kind ``BluetoothLEDevice.from_id_async()`` in ``connect()``
    below is ever called with. Identity here is otherwise by exact
    advertised/paired name only (see identity.py); there is no HID VID/PID
    signal available at the BLE layer (unlike raw_input_windows.py, which
    filters by a real VID/PID-bearing device path).
    """

    winrt = winrt or _import_winrt()

    selector = winrt.bluetooth_le_device.get_device_selector_from_pairing_state(True)
    devices = await winrt.device_information.find_all_async_aqs_filter(selector)

    candidates: List[identity.RC003Candidate] = []
    for info in devices:
        name = getattr(info, "name", "") or ""
        candidates.append(
            identity.RC003Candidate(name=name, hardware_match=False, handle=info)
        )
    return candidates


class RC003BleSession:
    """One BLE GATT connection to a chosen RC003 candidate."""

    def __init__(
        self,
        on_pcm_frame: PcmCallback,
        on_control_event: Optional[ControlEventCallback] = None,
        on_error: Optional[ErrorCallback] = None,
        on_disconnected: Optional[DisconnectedCallback] = None,
        gain_db: float = 10.0,
        winrt: Optional[WinRTModules] = None,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        post_filter: str = proto.POST_FILTER_THREE_TAP,
    ) -> None:
        self._on_pcm_frame = on_pcm_frame
        self._on_control_event = on_control_event
        self._on_error = on_error
        self._on_disconnected = on_disconnected
        self._session = atvv_session.ATVVSession(gain_db=gain_db, post_filter=post_filter)
        self._winrt = winrt
        self._device = None
        self._service = None
        self._tx_characteristic = None
        self._audio_characteristic = None
        self._control_characteristic = None
        self._audio_token = None
        self._control_token = None
        self._connection_status_token = None
        # WinRT notification callbacks are not guaranteed to run on the
        # asyncio thread that owns connect()/close(); this loop reference
        # lets send_mic_open_threadsafe() hop back onto it safely.
        self._loop = loop or asyncio.get_event_loop()

        self._generation = 0
        self._event_queue: "queue.Queue[tuple]" = queue.Queue(maxsize=_QUEUE_MAXSIZE)
        self._worker_thread: Optional[threading.Thread] = None
        self._worker_stop = threading.Event()
        #: Decoded events waiting for the dispatch thread. Separate from the
        #: decode queue so a consumer callback that blocks (the ipc transport's
        #: un-timed pipe write, measured at 1478.6 ms) stalls *this* queue
        #: rather than the decoder - see _DISPATCH_QUEUE_MAXSIZE.
        self._dispatch_queue: "queue.Queue[tuple]" = queue.Queue(
            maxsize=_DISPATCH_QUEUE_MAXSIZE
        )
        self._dispatch_thread: Optional[threading.Thread] = None
        self._dispatch_stop = threading.Event()
        self.dropped_event_count = 0
        self.dropped_dispatch_count = 0
        # Gates send_mic_open_threadsafe()'s scheduled write - see that
        # method's docstring.
        self._closing = False
        #: True once a wire query in the CURRENT attempt has answered
        #: UNREACHABLE. Read by _require_characteristic, reset at the top of
        #: connect(). Declared here so the attribute exists for callers that
        #: reach _require_characteristic without a connect (tests do).
        self._wire_is_cold = False
        #: perf_counter() of the last call that proved the LINK works (not the
        #: cache, not the enumeration). _check_attempt_budget measures from here
        #: rather than from the attempt's start, so a cold-but-present device
        #: that is slowly making progress is not abandoned mid-recovery.
        #: Declared here for the same reason as _wire_is_cold above.
        self._last_wire_progress = time.perf_counter()
        # Every MIC_OPEN write task send_mic_open_threadsafe() schedules,
        # tracked so close() can cancel/await any still in-flight one before
        # touching GATT resources (XRBM-018 RETRY 1 P1 #3) - see
        # _cancel_pending_mic_open_writes().
        self._mic_open_tasks: "set[asyncio.Task]" = set()

    @property
    def session(self) -> atvv_session.ATVVSession:
        return self._session

    async def connect(self, candidate: identity.RC003Candidate) -> None:
        winrt = self._winrt or _import_winrt()
        self._winrt = winrt

        self._generation += 1
        my_generation = self._generation

        # Adapter-level permanent failures (revoked permission, hardware
        # that has no BLE, etc.) surface as PermissionError or as an
        # OSError carrying one of _TERMINAL_BLE_WIN32_HRESULT_CODES - see
        # _is_terminal_os_error. We re-raise those as
        # TerminalConnectionError so connection_supervisor.run_forever
        # exits the retry loop after one cleanup, instead of hammering the
        # adapter through the full exponential-backoff window. Port of
        # Mac 0af93c3's `shouldReleaseCentral` decision.
        #
        # Any other exception (including the existing ConnectionError
        # raises below for "ATVV voice service not found", "characteristic
        # not found", "subscribing to notifications failed", and any
        # write-with-result failure) stays as a transient error: the
        # supervisor's existing retry path handles it.
        try:
            self._device = await winrt.bluetooth_le_device.from_id_async(
                candidate.handle.id
            )
            if self._device is None:
                raise ConnectionError("could not open the selected RC003 candidate")

            self._connection_status_token = self._device.add_connection_status_changed(
                self._handle_connection_status_changed
            )

            service_uuid = uuid.UUID(proto.VOICE_SERVICE_UUID)
            # Windows caches the GATT table per device; a stale or incomplete
            # cache can hide the ATVV characteristics that this app must read
            # (observed as "ATVV characteristic not found"). Query the service
            # and characteristics with UNCACHED so the device is re-read on the
            # wire instead of trusting the local cache, matching the upstream
            # remote-bridge-hub transport.
            #
            # UNCACHED on a freshly-paired-but-never-queried device is not
            # enough on its own: WinRT returns an empty result until the GATT
            # table has been enumerated at least once. Force a full enumeration
            # first so the subsequent UUID-filtered query can succeed reliably.
            # Observed flakiness before this call was added: 8/9 connection
            # attempts returned an empty services list and raised "ATVV voice
            # service not found on this device" before a single retry
            # succeeded - visible in the production app log on a device paired
            # under the Chinese name "小米蓝牙语音遥控器".
            #
            # ``BluetoothLEDevice.get_gatt_services_async()`` takes no
            # arguments on real WinRT (the cache mode belongs only on the
            # ``*_with_cache_mode_async`` overloads); an earlier revision
            # passed UNCACHED here, which the live WinRT projection rejects
            # with "Invalid parameter count" on every connect attempt.
            #
            # RECONNECT DIAGNOSTIC: log every populate step's outcome so
            # when the link drops and the supervisor reconnects, we can
            # see exactly what GattCommunicationStatus WinRT actually
            # returns (the candidate states are SUCCESS, UNREACHABLE,
            # PROTOCOL_ERROR, ACCESS_DENIED). This grounds a real fix -
            # the production log already shows N consecutive 'ATVV voice
            # service not found' failures during reconnect storms but
            # without seeing the populate step's status, we cannot tell
            # whether the flake is UNREACHABLE (transport cold) or
            # something else. Look for the
            # 'ble_transport_winrt: populate step status=' lines.
            _log = logging.getLogger(__name__)
            _attempt_started = time.perf_counter()
            # Per-attempt, and reset here rather than in __init__: a session
            # outlives a failed connect, so a cold radio must not poison the
            # next attempt. Set when a wire query answers UNREACHABLE - see the
            # service step below and _require_characteristic.
            self._wire_is_cold = False
            self._last_wire_progress = _attempt_started
            # Diagnostic gate, same shape as OVB_DISABLE_FRIDA_TAP. A cold radio
            # cannot be summoned on demand - it needs the device to have slept -
            # so the only way to exercise the cache-first path against real
            # WinRT on demand is to declare the wire cold and see whether the
            # cached characteristic objects are actually usable for CCCD writes
            # and notifications. That is the exact risk the 2026-09-29 revert
            # named, and it cannot be answered by a fake.
            if os.environ.get("OVB_FORCE_COLD_WIRE") == "1":
                self._wire_is_cold = True
                _log.warning(
                    "OVB_FORCE_COLD_WIRE=1: treating the wire as cold for this "
                    "attempt; every characteristic lookup will read the CACHED "
                    "table first"
                )
            _started = time.perf_counter()
            populate_result = await self._device.get_gatt_services_async()
            _populate_status = populate_result.status
            _populate_status_name = _status_name(winrt, _populate_status)
            _populate_count = len(getattr(populate_result, "services", []) or [])
            _log.info(
                "populate step status=%s (%s) services_count=%d elapsed_ms=%.1f",
                _populate_status_name, int(_populate_status), _populate_count,
                (time.perf_counter() - _started) * 1000.0,
            )
            if _populate_status != winrt.gatt_communication_status.SUCCESS:
                raise ConnectionError(
                    f"could not enumerate GATT services: "
                    f"{_populate_status_name} ({int(_populate_status)})"
                )

            _started = time.perf_counter()
            service_result = await self._device.get_gatt_services_for_uuid_with_cache_mode_async(
                service_uuid, winrt.bluetooth_cache_mode.UNCACHED
            )
            _service_status = service_result.status
            _service_status_name = _status_name(winrt, _service_status)
            _service_candidates = list(getattr(service_result, "services", None) or [])
            _log.info(
                "service step status=%s (%s) services_count=%d wanted=%s "
                "elapsed_ms=%.1f",
                _service_status_name, int(_service_status),
                len(_service_candidates), service_uuid,
                (time.perf_counter() - _started) * 1000.0,
            )

            # The wire query is the call that times out while the radio is
            # still coming up (see _service_from_enumeration), so a failure
            # here is not yet a verdict on the device. Only the branch that
            # would otherwise raise falls back, so a connect that already
            # works cannot change behaviour.
            if _service_status == winrt.gatt_communication_status.SUCCESS and (
                _service_candidates
            ):
                self._service = _service_candidates[0]
                # The service query answered over the wire: the link is up.
                self._note_wire_progress()
            else:
                self._service = _service_from_enumeration(
                    populate_result, service_uuid, _log
                )
                # MEASURED 2026-10-29, from the 4,714 failed attempts: the wire
                # does not come back inside one attempt. The service query times
                # out at 7.7 s and the next characteristic query times out at
                # another 7.7 s, so the three lookups below would cost ~23 s on
                # their own and blow the 20 s budget at line 523 - with the
                # cache recovery in place and still no connection. Once the wire
                # has answered UNREACHABLE, stop asking it for the rest of this
                # attempt: ``get_gatt_services_async()`` above already refreshed
                # the local table on this very attempt, so the cache is the
                # better source, not the staler one.
                if _service_status == winrt.gatt_communication_status.UNREACHABLE:
                    self._wire_is_cold = True
                    _log.info(
                        "service step status=UNREACHABLE: the wire is cold for "
                        "this attempt; the characteristic lookups will read the "
                        "CACHED table first"
                    )
            if self._service is None:
                raise ConnectionError(
                    f"ATVV voice service not found on this device ("
                    f"{_service_status_name} ({int(_service_status)}), "
                    f"{len(_service_candidates)} services)"
                )

            self._check_attempt_budget(_attempt_started, "before-characteristics")

            self._tx_characteristic = await self._require_characteristic(
                self._service, proto.VOICE_TX_UUID, winrt
            )
            self._audio_characteristic = await self._require_characteristic(
                self._service, proto.VOICE_AUDIO_UUID, winrt
            )
            self._control_characteristic = await self._require_characteristic(
                self._service, proto.VOICE_CONTROL_UUID, winrt
            )
            # Three characteristics at ~7.7 s each is 23 s on a silent device -
            # more than the whole budget. Checked after each one so the attempt
            # stops at the budget rather than three calls past it.
            self._check_attempt_budget(_attempt_started, "characteristics")

            self._audio_token = self._audio_characteristic.add_value_changed(
                self._handle_audio_notification
            )
            self._control_token = self._control_characteristic.add_value_changed(
                self._handle_control_notification
            )

            self._check_attempt_budget(_attempt_started, "before-cccd")

            for characteristic in (self._audio_characteristic, self._control_characteristic):
                await self._subscribe_notifications(characteristic, winrt)
                # Checked per write: the CCCD retry can spend ~24 s on its own
                # (3 x ~7.7 s) and must not push a doomed attempt past the
                # budget by a whole multiple.
                self._check_attempt_budget(_attempt_started, "cccd")

            self._start_worker(my_generation)
            await self._write_tx(proto.GET_CAPABILITIES_V10)
        except (PermissionError, OSError) as exc:
            if _is_terminal_os_error(exc):
                raise TerminalConnectionError(
                    f"BLE adapter is permanently unavailable: {exc!r}"
                ) from exc
            raise

    #: How many times a CCCD write is retried inside ONE connect attempt, and
    #: how long to wait between them. See _subscribe_notifications.
    _SUBSCRIBE_ATTEMPTS = 3
    _SUBSCRIBE_RETRY_DELAY = 0.4

    #: How long ONE connect attempt may go WITHOUT PROVING THE LINK WORKS.
    #:
    #: MEASURED 2026-09-29. Every UNCACHED GATT call against a device that is
    #: not answering costs ~7.7 s before reporting UNREACHABLE, and one attempt
    #: makes seven of them (service, three characteristics, three CCCD writes).
    #: The fallbacks added in 5ec443c and e6ef4ba make each of those calls
    #: survivable, which has the perverse effect of making a doomed attempt
    #: survive all seven: measured at ~55 s per attempt, and ten consecutive
    #: attempts spanning 17 minutes on a device that was not advertising at
    #: all (`matches=+0` ten times, `matches=+1` zero times).
    #:
    #: A healthy connect is ~4-5 s end to end (08:08:14.417 -> 08:08:18.566),
    #: so 20 s is ~4x headroom on a working device while capping a doomed one at
    #: roughly a third of what it was. When the budget trips the supervisor
    #: backs off and retries, which is the useful behaviour when the device is
    #: not there; grinding out the remaining calls is not.
    #:
    #: CHANGED 2026-10-29: the ceiling is measured from the last call that
    #: proved the LINK works, not from the start of the attempt. The old
    #: wall-clock reading killed an attempt that was demonstrably recovering:
    #:
    #:   16:22:02  service step UNREACHABLE (7693.7 ms) -> recovered from the
    #:             enumeration; the wire is cold for this attempt
    #:   16:22:02  characteristics served from the CACHED table, 23.6/6.4/4.0 ms
    #:   16:22:10  subscribe retry: CCCD write failed (1), retrying 1/3
    #:   16:22:18  subscribe retry: CCCD write failed (1), retrying 2/3
    #:   16:22:22  subscribe retry: CCCD write succeeded on attempt 3/3
    #:   16:22:22  budget exhausted after 27.7s at stage=cccd -> abandoned
    #:
    #: The subscribe SUCCEEDED 23 ms before the attempt was thrown away, so the
    #: remaining work (the control CCCD, GET_CAPABILITIES_V10) never ran and the
    #: next attempt started from scratch - 6 s of backoff later it connected in
    #: 1.5 s because the retries had warmed the link. That is ~35 s of waiting
    #: for a device that was present the whole time.
    #:
    #: The structure of the flake is a series of INDEPENDENT 7.7 s timeouts, so
    #: "20 s since the start" and "20 s with nothing working" are very different
    #: rules: the first punishes an attempt for having more steps than the
    #: budget, the second punishes only an attempt that is actually getting
    #: nowhere. A doomed attempt still trips it - no wire call ever succeeds, so
    #: the clock never resets - and is capped at ~23 s (the three CCCD retries).
    _CONNECT_ATTEMPT_BUDGET = 20.0

    def _note_wire_progress(self) -> None:
        """Record that a call just proved the LINK works.

        Only a SUCCESS from the wire counts. The CACHED fallbacks and the
        service enumeration deliberately do not: they answer while the link is
        dead (that is the whole point of them), so treating them as progress
        would let a doomed attempt reset its own budget forever.
        """
        self._last_wire_progress = time.perf_counter()

    def _check_attempt_budget(self, started: float, stage: str) -> float:
        """Abort an attempt that has made no link progress within the budget."""
        now = time.perf_counter()
        elapsed = now - started
        stalled = now - self._last_wire_progress
        if stalled > self._CONNECT_ATTEMPT_BUDGET:
            logging.getLogger(__name__).info(
                "connect attempt budget exhausted after %.1fs at stage=%s "
                "(budget=%.1fs, %.1fs since the last wire success) - abandoning "
                "rather than making the remaining UNCACHED calls against a "
                "device that is not answering",
                elapsed, stage, self._CONNECT_ATTEMPT_BUDGET, stalled,
            )
            raise ConnectionError(
                f"connect attempt exceeded its {self._CONNECT_ATTEMPT_BUDGET:.0f}s "
                f"budget at stage={stage} (elapsed {elapsed:.1f}s, "
                f"{stalled:.1f}s since the last wire success)"
            )
        return elapsed

    async def _subscribe_notifications(self, characteristic, winrt: WinRTModules) -> None:
        """Write the CCCD, retrying a cold-transport failure in place.

        MEASURED 2026-09-29. This was the last step in the connect chain with
        no fallback, and it was killing attempts that the service and
        characteristic fallbacks had already rescued:

            13:51:45  characteristic fallback: recovered   (48 ms)
            13:51:53  characteristic fallback: recovered   (32 ms)
            13:52:00  characteristic fallback: recovered    (4 ms)
            13:52:08  connection attempt failed: subscribing to notifications failed

        Every GATT call this path makes to the wire hits the same cold-radio
        UNREACHABLE flake: service (fixed, uuid-filtered fallback), then
        characteristics (fixed, cached-GATT fallback), then this one.

        A CCCD write has no free cached alternative to consult - it is a write,
        and the point of it is to change the device's state. So the repair is a
        bounded in-attempt retry, which is the same remedy the service-step
        docstring already prescribes: "Re-trying is what eventually works: each
        attempt nudges the link further along, which is why the app takes a few
        goes to connect." Those few goes were costing whole attempts, backoff
        included; here they cost milliseconds.

        Only the non-SUCCESS branch is new, so no connect that already worked
        changes behaviour, and exhausting the retries raises exactly the
        ConnectionError that was raised before.
        """
        last_status = None
        for attempt in range(1, self._SUBSCRIBE_ATTEMPTS + 1):
            status = await characteristic.write_client_characteristic_configuration_descriptor_async(  # noqa: E501
                winrt.cccd_value.NOTIFY
            )
            if status == winrt.gatt_communication_status.SUCCESS:
                # A CCCD write is a write: it only succeeds when the link is
                # actually up, so it is the strongest progress signal there is.
                # Measured 2026-10-29: this succeeding 23 ms before the budget
                # threw the attempt away is what made the cold connect take 35 s
                # instead of ~28 s.
                self._note_wire_progress()
                if attempt > 1:
                    logging.getLogger(__name__).info(
                        "subscribe retry: CCCD write succeeded on attempt %d/%d",
                        attempt,
                        self._SUBSCRIBE_ATTEMPTS,
                    )
                return
            last_status = status
            if attempt < self._SUBSCRIBE_ATTEMPTS:
                logging.getLogger(__name__).info(
                    "subscribe retry: CCCD write failed (%s), retrying %d/%d",
                    status,
                    attempt,
                    self._SUBSCRIBE_ATTEMPTS,
                )
                await asyncio.sleep(self._SUBSCRIBE_RETRY_DELAY)
        raise ConnectionError(f"subscribing to notifications failed: {last_status}")

    @staticmethod
    async def _query_characteristic(
        service, parsed_uuid: uuid.UUID, cache_mode, winrt: WinRTModules, mode_label: str
    ):
        """One characteristic-table query.

        Returns ``(match-or-None, status, status-label, found-uuids)``. A query
        that reports SUCCESS but does not contain the wanted UUID returns
        ``None`` too - that is the "incomplete cache" case, and it is a
        different fact from a transport failure, so both are reported rather
        than conflated. The raw status is returned as well as its label
        because the caller branches on the *enum*: ``_status_name`` degrades to
        ``UNKNOWN(n)`` whenever the projection cannot resolve a name, and a
        decision made by string-matching that would silently stop working.
        """
        _started = time.perf_counter()
        result = await service.get_characteristics_with_cache_mode_async(cache_mode)
        # RECONNECT DIAGNOSTIC: the same reason as the populate/service step
        # lines in connect(), applied to the third GATT call. When a connect
        # attempt dies on "ATVV characteristic not found", the status alone
        # cannot distinguish the two very different causes: a transport that
        # is not up yet (UNREACHABLE) versus a device whose characteristic
        # table genuinely does not contain the UUID we asked for (SUCCESS
        # with a short list). Log the status, the count, what we wanted and
        # what came back, so a production line answers that question without
        # a rebuild. The elapsed_ms field also shows whether this call is
        # subject to the same cold-radio delay as the service query above.
        #
        # ``mode`` was added 2026-10-29: this function is now called twice on
        # a cold connect, and two identical lines with different elapsed times
        # cannot be told apart without it.
        _status = result.status
        _status_label = _status_name(winrt, _status)
        _found = [
            str(getattr(c, "uuid", "")).casefold()
            for c in list(getattr(result, "characteristics", None) or [])
        ]
        logging.getLogger(__name__).info(
            "characteristic step status=%s (%s) mode=%s characteristics_count=%d "
            "wanted=%s found=%s elapsed_ms=%.1f",
            _status_label, int(_status), mode_label, len(_found),
            str(parsed_uuid).casefold(), _found,
            (time.perf_counter() - _started) * 1000.0,
        )
        if _status != winrt.gatt_communication_status.SUCCESS:
            return None, _status, _status_label, _found
        for characteristic in result.characteristics:
            if str(characteristic.uuid).casefold() == str(parsed_uuid).casefold():
                return characteristic, _status, _status_label, _found
        return None, _status, _status_label, _found

    async def _require_characteristic(
        self, service, characteristic_uuid: str, winrt: WinRTModules
    ):
        parsed_uuid = uuid.UUID(characteristic_uuid)
        modes = winrt.bluetooth_cache_mode
        statuses = winrt.gatt_communication_status

        # ── the wire is known cold for this attempt ────────────────────────
        #
        # Read the cache first and do not spend another 7.7 s on a query that
        # has just failed once. This is the difference between a connection and
        # no connection: three lookups at 7.7 s each is ~23 s against a 20 s
        # attempt budget, so a fallback that only runs *after* each timeout
        # rescues every call and still loses the attempt. The cache is fresh
        # here - connect() enumerated the whole table on this attempt - so
        # preferring it is not a compromise, it is the cheaper correct answer.
        if self._wire_is_cold:
            cached, _cached_status, cached_label, cached_found = (
                await RC003BleSession._query_characteristic(
                    service, parsed_uuid, modes.CACHED, winrt, "CACHED"
                )
            )
            if cached is not None:
                logging.getLogger(__name__).info(
                    "characteristic step served from the CACHED table (the wire "
                    "is cold for this attempt): wanted=%s cached=%s",
                    str(parsed_uuid).casefold(), cached_label,
                )
                return cached
            # The cache does not have it either; fall through to the wire so the
            # error names what the device actually returns.
            logging.getLogger(__name__).warning(
                "characteristic step: the wire is cold and the CACHED table has "
                "no %s (cached=%s, cached_found=%s); asking the wire anyway",
                str(parsed_uuid).casefold(), cached_label, cached_found,
            )

        # The wire query is the call that times out while the radio is still
        # coming up (see _service_from_enumeration), so a failure here is not
        # yet a verdict on the device.
        match, _status, _status_label, _found = (
            await RC003BleSession._query_characteristic(
                service, parsed_uuid, modes.UNCACHED, winrt, "UNCACHED"
            )
        )
        if match is not None:
            # A characteristic that came back over the wire is proof the link is
            # up, so it resets the no-progress budget. The CACHED answer above
            # deliberately does not: it returns while the link is dead.
            self._note_wire_progress()
            return match
        if _status == statuses.UNREACHABLE:
            self._wire_is_cold = True

        # ── the wire query failed; consult the cached table ────────────────
        #
        # RESTORED 2026-10-29, having been reverted on 2026-09-29 (5ec443c ->
        # 383f75b). The revert's reason was that a stale-cache fallback "can
        # hand back an outdated characteristic table and mis-subscribe,
        # silently, which is a worse failure than the slow one it removes".
        # Three things answer that, and only the third is new:
        #
        # 1. The cache is not days old here. ``connect()`` calls
        #    ``get_gatt_services_async()`` (a full, uncached enumeration)
        #    immediately before this, and on every failing attempt in the
        #    2026-10-29 logs it returned SUCCESS with 9 services in ~110 ms.
        #    The local GATT database was refreshed seconds ago, on this
        #    attempt, by a call that worked.
        # 2. A mis-subscribe cannot be silent. ``atvv_session.handle_control``
        #    raises UnsupportedSampleRateError unless the device reports
        #    16 kHz, and ``GET_CAPABILITIES_V10`` is written at the end of
        #    connect(), so a table that hands back the wrong characteristic
        #    fails the connect loudly rather than subscribing to nothing.
        # 3. The cost of not having it is measured. Six rotated bridge logs,
        #    2026-09-27 -> 10-29: **4,714** `ATVV characteristic not found ...
        #    (UNREACHABLE (1))` failures against **45** successful connects,
        #    three days with zero connects, and ~7.7 s burned per failed
        #    call - three characteristics plus two CCCD retries, so ~38 s of
        #    timeouts against a 20 s attempt budget. The revert's own note
        #    recorded the fallback recovering 12-14 s failures in 4-48 ms,
        #    3 for 3 on hardware.
        #
        # Narrower than 5ec443c was: it falls back only where a cache read can
        # actually help - UNREACHABLE (transport not up) or SUCCESS with the
        # UUID missing (incomplete cache). ACCESS_DENIED and PROTOCOL_ERROR
        # are verdicts about permission and protocol; a cached table cannot
        # cure either, and answering them from the cache would turn a clear
        # failure into a confusing one later.
        _cache_can_help = _status in (statuses.UNREACHABLE, statuses.SUCCESS)
        if _cache_can_help:
            cached, _cached_status, _cached_label, _cached_found = (
                await RC003BleSession._query_characteristic(
                    service, parsed_uuid, modes.CACHED, winrt, "CACHED"
                )
            )  # the cached *status* is not used: only the match or its absence
            if cached is not None:
                logging.getLogger(__name__).warning(
                    "characteristic step recovered from the CACHED GATT table: "
                    "wanted=%s uncached=%s cached=%s",
                    str(parsed_uuid).casefold(), _status_label, _cached_label,
                )
                return cached
        else:
            _cached_label, _cached_found = "not attempted", []

        raise ConnectionError(
            f"ATVV characteristic not found: {characteristic_uuid} "
            f"(uncached {_status_label}, cached {_cached_label}; "
            f"uncached returned {_found}, cached returned {_cached_found})"
        )

    async def _write_tx(self, data: bytes) -> None:
        winrt = self._winrt or _import_winrt()
        writer = winrt.data_writer_factory()
        writer.write_bytes(bytes(data))
        result = await self._tx_characteristic.write_value_with_result_async(
            writer.detach_buffer()
        )
        if result.status != winrt.gatt_communication_status.SUCCESS:
            raise ConnectionError(
                f"writing to ATVV TX characteristic failed: {result.status}"
            )

    def send_mic_open_threadsafe(self) -> None:
        """Schedule the mic-open write from any thread (see __init__ note).

        Generation/closing gate (XRBM-018 DoD 4): the write is scheduled
        with the generation current *at call time*; by the time it actually
        runs on the loop thread, close() may already have started tearing
        this session down (or a reconnect may already have started a fresh
        one) - the scheduled callback re-checks both ``self._closing`` and
        that the generation has not moved on before ever touching
        ``self._tx_characteristic``, so a stale write can never land on an
        already-closing/superseded session.

        Task tracking (XRBM-018 RETRY 1 P1 #3): the write task is stored in
        ``self._mic_open_tasks`` for as long as it is pending, so
        ``close()`` can cancel and await any write that is already in
        flight - not merely one that hasn't started yet - before it ever
        touches GATT resources (MIC_CLOSE, CCCD, characteristic/service/
        device disposal). The earlier version only checked the gate
        *before* scheduling; once a write had actually started, nothing
        stopped it from completing concurrently with (or after) teardown.

        Any write failure that does make it through is observed via
        ``add_done_callback`` and reported through ``on_error`` (never
        silently dropped as an un-awaited, fire-and-forget task would),
        which is what lets app.py's reconnect-on-error path actually see
        it.
        """

        generation = self._generation

        def _schedule() -> None:
            if self._closing or generation != self._generation:
                return
            task = asyncio.ensure_future(self._write_tx(self._session.mic_open_command()))
            self._mic_open_tasks.add(task)
            task.add_done_callback(lambda t: self._on_mic_open_task_done(t, generation))

        self._loop.call_soon_threadsafe(_schedule)

    def _on_mic_open_task_done(self, task: "asyncio.Task", generation: int) -> None:
        self._mic_open_tasks.discard(task)
        self._observe_mic_open_result(task, generation)

    def _observe_mic_open_result(self, future: "asyncio.Future", generation: int) -> None:
        if future.cancelled():
            return
        exc = future.exception()
        if exc is None:
            return
        if self._closing or generation != self._generation:
            return  # a torn-down/superseded session's error is not actionable
        if self._on_error is not None:
            self._on_error(exc)

    async def _cancel_pending_mic_open_writes(self) -> None:
        """Cancels and awaits every MIC_OPEN write task
        send_mic_open_threadsafe() scheduled that has not finished yet, so
        an already-in-flight WinRT write can never complete concurrently
        with (or after) the GATT teardown close() performs next (XRBM-018
        RETRY 1 P1 #3).

        Every outcome (result, exception, or cancellation) is awaited here,
        so no "Task exception was never retrieved" warning can ever surface
        for a write this raced with - each task's own done-callback
        (``_on_mic_open_task_done``/``_observe_mic_open_result``) already
        independently observes/reports genuine failures; this method's own
        ``try/except`` around each ``await`` exists only so a cancellation
        (or a failure that races the same task) can never propagate out of
        close() itself.
        """

        tasks = list(self._mic_open_tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._mic_open_tasks.clear()

    # -- notification callbacks: non-blocking enqueue only -----------------

    def _handle_control_notification(self, _sender, args) -> None:
        self._enqueue("control", bytes(args.characteristic_value))

    def _handle_audio_notification(self, _sender, args) -> None:
        self._enqueue("audio", bytes(args.characteristic_value))

    def _handle_connection_status_changed(self, sender, _args) -> None:
        winrt = self._winrt
        try:
            disconnected = (
                sender.connection_status == winrt.bluetooth_connection_status.DISCONNECTED
            )
        except Exception:  # noqa: BLE001 - treat any read failure as "assume disconnected"
            disconnected = True
        if disconnected and self._on_disconnected is not None:
            self._on_disconnected()

    def _enqueue(self, kind: str, payload: bytes) -> None:
        item = (self._generation, kind, payload)
        try:
            self._event_queue.put_nowait(item)
        except queue.Full:
            try:
                self._event_queue.get_nowait()  # drop oldest
            except queue.Empty:
                pass
            self.dropped_event_count += 1
            try:
                self._event_queue.put_nowait(item)
            except queue.Full:
                pass

    # -- dedicated worker thread: decode + dispatch, never on a WinRT thread

    def _start_worker(self, generation: int) -> None:
        self._worker_stop.clear()
        self._worker_thread = threading.Thread(
            target=self._worker_loop, args=(generation,), daemon=True
        )
        self._worker_thread.start()
        self._dispatch_stop.clear()
        self._dispatch_thread = threading.Thread(
            target=self._dispatch_loop, args=(generation,), daemon=True
        )
        self._dispatch_thread.start()

    def _worker_loop(self, generation: int) -> None:
        while not self._worker_stop.is_set():
            try:
                item_generation, kind, payload = self._event_queue.get(
                    timeout=_WORKER_POLL_SECONDS
                )
            except queue.Empty:
                continue
            if item_generation != generation:
                continue  # stale event from a previous/torn-down session
            self._enqueue_dispatch(item_generation, kind, payload)

    def _enqueue_dispatch(self, generation: int, kind: str, payload: bytes) -> None:
        """Hand one decoded event to the dispatch thread.

        The decode worker must never run a consumer callback, because one of
        them blocks on an un-timed pipe write: a 1478.6 ms stall on this thread
        overflows the 64-slot decode queue (0.96 s of headroom at ~67
        notifications/s) and the drop-oldest policy discards a frame the link
        actually needed. Handing off keeps this thread at decode cost only.

        This queue is sized generously (see _DISPATCH_QUEUE_MAXSIZE) because its
        overflow is a *drop*, and a dropped MIC_BUTTON is a press that silently
        never opens the mic. It should not fill in practice: it only grows while
        one consumer call is wedged, and it drains as soon as that returns.
        """

        item = (generation, kind, payload)
        try:
            self._dispatch_queue.put_nowait(item)
        except queue.Full:
            # Deliberately drop the *newest* rather than the oldest. On the
            # decode queue drop-oldest is right (the newest frame is the stale
            # one relative to a fresh connect); here the queue is only full
            # because the consumer is wedged, and the item most likely to be
            # redundant is the one arriving on top of an already-backlogged
            # stream. Never blocking is the invariant that matters - a blocking
            # put would put the stall right back on the decode thread.
            self.dropped_dispatch_count += 1

    def _dispatch_loop(self, generation: int) -> None:
        while not self._dispatch_stop.is_set():
            try:
                item_generation, kind, payload = self._dispatch_queue.get(
                    timeout=_WORKER_POLL_SECONDS
                )
            except queue.Empty:
                continue
            if item_generation != generation:
                continue  # stale event from a previous/torn-down session
            self._worker_dispatch(kind, payload)

    def _worker_dispatch(self, kind: str, payload: bytes) -> None:
        """Run one handler on the worker thread, surviving any exception it raises.

        This is the outermost frame of the worker thread, so an exception that
        escapes it ends the thread - permanently, and silently. Both arms call
        consumer callbacks that are not ours: ``_on_control_event`` reaches
        ``app.py``'s ``_on_control_event``, which takes ``_voice_trigger_lock``
        and can call ``request_reconnect()`` -> ``call_soon_threadsafe``, which
        raises ``RuntimeError: Event loop is closed`` if the loop has already
        gone away. The frame then dies with the thread.

        What made that failure invisible, rather than loud, is the pair with
        ``close()``: its ``self._worker_thread.is_alive()`` check reads ``False``
        for a thread that died from an exception exactly as it does for one that
        returned cleanly, so ``close()`` reported success and no reconnect was
        ever requested. Audio and control then stop for the rest of the session
        while every layer reports health.

        The exception is routed to ``on_error`` for the same reason every other
        failure here is: one channel, so a consumer cannot receive a reconnect
        request from one path and silence from another. ``_on_error`` is called
        defensively because a consumer-supplied callback that raises must not be
        able to end the loop either - that would reintroduce this bug through the
        reporting path.
        """

        try:
            if kind == "control":
                self._process_control(payload)
            else:
                self._process_audio(payload)
        except Exception as exc:  # noqa: BLE001 - see the docstring
            if self._on_error is not None:
                try:
                    self._on_error(exc)
                except Exception:  # noqa: BLE001 - the reporter must not kill the loop
                    pass

    def _process_control(self, payload: bytes) -> None:
        try:
            event = self._session.handle_control(payload)
        except atvv_session.ATVVProtocolError as exc:
            if self._on_error is not None:
                self._on_error(exc)
            return
        if self._on_control_event is not None:
            self._on_control_event(event)

    def _process_audio(self, payload: bytes) -> None:
        samples = self._session.handle_audio(payload)
        if samples:
            self._on_pcm_frame(samples)

    async def close(self) -> None:
        """Closes the BLE session, always attempting every independent
        cleanup step regardless of any single step's outcome, then raises
        if the worker thread never actually stopped (XRBM-019 P1 #3 - see
        XRBM-018's independent review round 2 finding #2, which
        found the prior "report a join timeout via on_error and keep
        going" behavior let ``app.py``'s cleanup silently drop the session
        owner over a still-live worker thread anyway).

        A worker-thread join timeout is now a real ``close()`` failure: it
        is tracked but does NOT short-circuit the method - every other
        independent GATT cleanup step below (MIC_CLOSE write, CCCD
        removal, event-token cleanup, service/device close) still runs -
        and only once all of them have been attempted does this raise,
        with ``self._worker_thread`` deliberately left set (never cleared
        to ``None``) so a caller can observe the still-live thread instead
        of it being silently forgotten.
        """

        # Set before anything else (and synchronously, on the loop thread
        # this coroutine runs on) so any send_mic_open_threadsafe() callback
        # already queued via call_soon_threadsafe sees it the moment it runs.
        self._closing = True
        # Then, before anything else touches GATT resources: cancel/await
        # any MIC_OPEN write that is already in flight (XRBM-018 RETRY 1 P1
        # #3) - closing the gate above only stops *new* writes from being
        # scheduled, it does nothing about one that had already started.
        await self._cancel_pending_mic_open_writes()

        worker_join_failed = False
        # Stop the decoder first, then the dispatcher. Once _worker_stop is set
        # the decoder can add at most one more item (it may already be past its
        # loop guard with an item in hand), so the dispatch queue stops growing
        # and can be drained by the join below. Joining in this order means a
        # consumer call still running at close time is waited on *here* rather
        # than outliving this method - otherwise close() would report a clean
        # teardown while a wedged pipe write (up to 1478.6 ms measured) was
        # still in flight on the dispatch thread, which is exactly the "reports
        # success over a live worker" failure this class was already bitten by
        # (see _worker_dispatch).
        self._worker_stop.set()
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=2.0)
            if self._worker_thread.is_alive():
                worker_join_failed = True
            else:
                self._worker_thread = None
        while True:  # drain so a future restart never replays stale events
            try:
                self._event_queue.get_nowait()
            except queue.Empty:
                break

        # Give an in-flight consumer call the join budget again here rather
        # than sharing one deadline with the decoder join above: the two
        # threads stall for unrelated reasons, and a single budget would let
        # a slow decoder eat the dispatcher's time and report a false failure.
        self._dispatch_stop.set()
        if self._dispatch_thread is not None:
            self._dispatch_thread.join(timeout=2.0)
            if self._dispatch_thread.is_alive():
                worker_join_failed = True
            else:
                self._dispatch_thread = None
        while True:
            try:
                self._dispatch_queue.get_nowait()
            except queue.Empty:
                break

        if self._session.mic_open:
            try:
                await self._write_tx(self._session.mic_close_command())
            except Exception:
                # A MIC_CLOSE write failure must never abort the rest of
                # this method (XRBM-018 RETRY 1 item 6): unsubscribe/
                # service/device cleanup below still has to run regardless
                # of what kind of exception this raised (not only
                # ConnectionError - the underlying WinRT call itself could
                # raise something else entirely).
                pass

        winrt = self._winrt
        if winrt is not None:
            if self._audio_characteristic is not None:
                try:
                    await self._audio_characteristic.write_client_characteristic_configuration_descriptor_async(  # noqa: E501
                        winrt.cccd_value.NONE
                    )
                except Exception:
                    pass
                if self._audio_token is not None:
                    try:
                        self._audio_characteristic.remove_value_changed(self._audio_token)
                    except Exception:
                        pass
            if self._control_characteristic is not None:
                try:
                    await self._control_characteristic.write_client_characteristic_configuration_descriptor_async(  # noqa: E501
                        winrt.cccd_value.NONE
                    )
                except Exception:
                    pass
                if self._control_token is not None:
                    try:
                        self._control_characteristic.remove_value_changed(self._control_token)
                    except Exception:
                        pass
            if self._device is not None and self._connection_status_token is not None:
                try:
                    self._device.remove_connection_status_changed(
                        self._connection_status_token
                    )
                except Exception:
                    pass

        if self._service is not None:
            try:
                self._service.close()
            except Exception:
                pass
            self._service = None
        if self._device is not None:
            try:
                self._device.close()
            except Exception:
                pass
            self._device = None

        self._tx_characteristic = None
        self._audio_characteristic = None
        self._control_characteristic = None
        self._audio_token = None
        self._control_token = None
        self._connection_status_token = None

        if worker_join_failed:
            # Raised only now, after every independent GATT cleanup step
            # above has already been attempted - see the method docstring.
            # Named for both threads because either one still running means
            # the same thing to the caller: this session owner must be
            # retained, not replaced.
            raise RuntimeError(
                "ATVV worker/dispatch thread did not stop within close()'s "
                "join timeout; the BLE session owner must be retained, not "
                "dropped, and no reconnect may start a replacement "
                "generation over it"
            )
