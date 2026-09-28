"""Tests for voice_trigger.py - the transport that carries the mic decision.

The seam exists because the old transport was invisible: the bridge
synthesized a ``ralt+space`` chord and the host installed a low-level
keyboard hook to recognise it, with neither side able to observe the other.
Measured 2026-09-18: 205 bridge sessions emitted the chord, the host admitted
70 presses.

What these tests are actually protecting, in order of how much it would hurt
to get wrong:

1. **The default did not change.** ``voice_trigger`` defaults to
   ``keyboard``, and the keyboard transport must emit the *same* chord, on the
   *same* action, through the *same* ``win32_input`` functions as before this
   module existed. If any of that drifts, an existing install silently
   changes behaviour on upgrade.
2. **An unknown transport value never disables the mic key.** A typo in
   ``config.json`` must degrade to the behaviour that shipped, not to an
   inert key.
3. **The ipc transport never falls back to injecting the chord.** A silent
   fallback would recreate the exact defect the seam removes - a keystroke
   fired into the void with nothing in the log to say so.
4. **The ipc transport never claims delivery it did not perform.** Until the
   host-side listener exists, ``ipc`` must report failure, not success.

Note the failure handling is deliberately *not* improved for the keyboard
transport: only ``Win32InputUnavailableError`` is absorbed. Any other
exception must still propagate to app.py's existing handler, which is what
these tests pin.
"""

import dataclasses
import json
import multiprocessing.connection as mpc
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional
from unittest import mock

from ovb_rc003 import config, voice_controller, voice_trigger, win32_input

_TAP = voice_controller.VoiceHostAction.TAP
_KEY_DOWN = voice_controller.VoiceHostAction.KEY_DOWN
_KEY_UP = voice_controller.VoiceHostAction.KEY_UP
_TOKENS = ("ralt", "space")


class _RecordingSender:
    """Records every call, whatever its signature.

    Two different shapes are needed and conflating them is a real bug source:
    ``win32_input``'s chord functions take only ``tokens``, while an injected
    sender takes ``(action, tokens)``. Accepting ``*args`` lets one recorder
    serve both, and :meth:`token_lists` gives the win32-shaped view.
    """

    def __init__(self, raises=None):
        self.calls = []
        self._raises = raises

    def __call__(self, *args):
        self.calls.append(args)
        if self._raises is not None:
            raise self._raises

    @property
    def token_lists(self):
        return [call[0] for call in self.calls]


class _SentinelError(Exception):
    """Deliberately NOT Win32InputUnavailableError or OSError."""


class _PatchVoiceFns:
    """Replace win32_input's three chord functions for the duration of a test.

    The keyboard transport looks these up as module attributes at call time,
    so patching the module is what intercepts it - and patching all three
    (rather than only the one expected to fire) is what makes the "did not
    call the others" assertions meaningful.
    """

    def __init__(self, raises=None):
        self.tap = _RecordingSender(raises)
        self.down = _RecordingSender(raises)
        self.up = _RecordingSender(raises)
        self._originals = None

    def __enter__(self):
        self._originals = (
            win32_input.send_voice_key_combo_tap,
            win32_input.send_voice_key_combo_down,
            win32_input.send_voice_key_combo_up,
        )
        win32_input.send_voice_key_combo_tap = self.tap
        win32_input.send_voice_key_combo_down = self.down
        win32_input.send_voice_key_combo_up = self.up
        return self

    def __exit__(self, *exc):
        (
            win32_input.send_voice_key_combo_tap,
            win32_input.send_voice_key_combo_down,
            win32_input.send_voice_key_combo_up,
        ) = self._originals
        return False

    def assert_nothing_was_emitted(self, test_case):
        """The negative control every "did not fall back" test needs."""

        test_case.assertEqual(self.tap.calls, [])
        test_case.assertEqual(self.down.calls, [])
        test_case.assertEqual(self.up.calls, [])


class BuildTriggerTests(unittest.TestCase):
    def test_keyboard_kind_builds_the_keyboard_transport(self):
        self.assertIsInstance(
            voice_trigger.build_trigger("keyboard"), voice_trigger.KeyboardTrigger
        )

    def test_ipc_kind_builds_the_ipc_transport(self):
        self.assertIsInstance(
            voice_trigger.build_trigger("ipc"), voice_trigger.IpcTrigger
        )

    def test_enum_value_is_accepted_as_well_as_the_string(self):
        self.assertIsInstance(
            voice_trigger.build_trigger(voice_trigger.VoiceTriggerKind.IPC),
            voice_trigger.IpcTrigger,
        )

    def test_each_built_transport_declares_the_kind_it_implements(self):
        """The app logs ``trigger.kind``, so the declaration has to be true.

        ``build_trigger`` is the only place that maps a config value to a
        class, and the startup line names both the configured value and the
        kind the transport declares. Pinning the round trip here is what makes
        that line a check rather than a restatement: if the two ever disagree,
        the disagreement is in every start's log instead of being invisible.
        """

        for kind in voice_trigger.VoiceTriggerKind:
            with self.subTest(kind=kind.value):
                self.assertIs(voice_trigger.build_trigger(kind).kind, kind)
                self.assertIs(voice_trigger.build_trigger(kind.value).kind, kind)

    def test_unknown_kind_falls_back_to_keyboard_never_to_ipc(self):
        # The asymmetry is the point: a typo must degrade to the shipped
        # behaviour, not to a transport whose server does not exist yet.
        for junk in ("", "nonsense", "IPC", " ipc", None, 123, ["ipc"], {"a": 1}):
            with self.subTest(junk=junk):
                self.assertIsInstance(
                    voice_trigger.build_trigger(junk), voice_trigger.KeyboardTrigger
                )

    def test_the_shipped_default_config_selects_the_keyboard_transport(self):
        # Pins "an existing install is unaffected": the default config value
        # and the transport it resolves to must agree.
        self.assertEqual(config.default_config()["voice_trigger"], "keyboard")
        self.assertIsInstance(
            voice_trigger.build_trigger(config.default_config()["voice_trigger"]),
            voice_trigger.KeyboardTrigger,
        )


class KeyboardTriggerTests(unittest.TestCase):
    """The default transport, which must be byte-for-byte the old behaviour."""

    def test_tap_action_calls_only_the_tap_function(self):
        with _PatchVoiceFns() as fns:
            result = voice_trigger.KeyboardTrigger().notify(_TAP, _TOKENS)
        self.assertEqual(fns.tap.token_lists, [_TOKENS])
        self.assertEqual(fns.down.calls, [])
        self.assertEqual(fns.up.calls, [])
        self.assertTrue(result.delivered)

    def test_key_down_action_calls_only_the_down_function(self):
        with _PatchVoiceFns() as fns:
            result = voice_trigger.KeyboardTrigger().notify(_KEY_DOWN, _TOKENS)
        self.assertEqual(fns.down.token_lists, [_TOKENS])
        self.assertEqual(fns.tap.calls, [])
        self.assertEqual(fns.up.calls, [])
        self.assertTrue(result.delivered)

    def test_key_up_action_calls_only_the_up_function(self):
        with _PatchVoiceFns() as fns:
            result = voice_trigger.KeyboardTrigger().notify(_KEY_UP, _TOKENS)
        self.assertEqual(fns.up.token_lists, [_TOKENS])
        self.assertEqual(fns.tap.calls, [])
        self.assertEqual(fns.down.calls, [])
        self.assertTrue(result.delivered)

    def test_each_action_maps_to_its_own_function_and_no_other(self):
        # One loop, so a future action added to the enum without a matching
        # branch shows up as an unexpected tap rather than passing quietly.
        seen = {}
        for action, name in ((_TAP, "tap"), (_KEY_DOWN, "down"), (_KEY_UP, "up")):
            with self.subTest(action=action):
                with _PatchVoiceFns() as fns:
                    voice_trigger.KeyboardTrigger().notify(action, _TOKENS)
                fired = [
                    which
                    for which in ("tap", "down", "up")
                    if getattr(fns, which).calls
                ]
                seen[action] = fired
                self.assertEqual(fired, [name])
        self.assertEqual(len(seen), 3)

    def test_tokens_are_forwarded_unchanged_in_order(self):
        with _PatchVoiceFns() as fns:
            voice_trigger.KeyboardTrigger().notify(_TAP, ("ctrl", "alt", "f5"))
        self.assertEqual(fns.tap.token_lists, [("ctrl", "alt", "f5")])

    def test_delivered_result_reports_the_win32_backend_name(self):
        with _PatchVoiceFns():
            result = voice_trigger.KeyboardTrigger().notify(_TAP, _TOKENS)
        self.assertIs(result.outcome, voice_trigger.TriggerOutcome.DELIVERED)
        self.assertEqual(result.backend, win32_input.voice_backend_name())

    def test_win32_unavailable_is_reported_as_unavailable_not_raised(self):
        with _PatchVoiceFns(raises=win32_input.Win32InputUnavailableError("off windows")):
            result = voice_trigger.KeyboardTrigger().notify(_TAP, _TOKENS)
        self.assertIs(result.outcome, voice_trigger.TriggerOutcome.UNAVAILABLE)
        self.assertFalse(result.delivered)
        # The backend name must survive, so the log line can still name the
        # transport that was tried - "unavailable" is not a transport.
        self.assertEqual(result.backend, win32_input.voice_backend_name())
        self.assertEqual(result.detail, "no usable voice input backend")

    def test_any_other_exception_still_propagates(self):
        # The seam must not become a blanket except: app.py's existing
        # handler for these is the thing that logs them as failures.
        with _PatchVoiceFns(raises=_SentinelError("boom")):
            with self.assertRaises(_SentinelError):
                voice_trigger.KeyboardTrigger().notify(_TAP, _TOKENS)

    def test_oserror_still_propagates_too(self):
        # win32_input's real senders raise OSError on a partial delivery, and
        # app.py catches exactly that to log "failed to fully deliver".
        with _PatchVoiceFns(raises=OSError("partial")):
            with self.assertRaises(OSError):
                voice_trigger.KeyboardTrigger().notify(_TAP, _TOKENS)

    def test_injected_sender_replaces_the_win32_transport_entirely(self):
        # A negative control: if the injection were ignored and the real
        # win32 functions were called instead, this test fails loudly.
        injected = _RecordingSender()
        with _PatchVoiceFns() as fns:
            voice_trigger.KeyboardTrigger(sender=injected).notify(_KEY_DOWN, _TOKENS)
        self.assertEqual(injected.calls, [(_KEY_DOWN, _TOKENS)])
        fns.assert_nothing_was_emitted(self)

    def test_backend_name_is_read_from_win32_input(self):
        with _PatchVoiceFns():
            self.assertEqual(
                voice_trigger.KeyboardTrigger().backend_name(),
                win32_input.voice_backend_name(),
            )


#: The real probe, captured before any test patches the module attribute.
#: Without this, re-patching it inside a test would re-install whatever mock
#: `setUp` had already put there - which is a silent way to test nothing.
_REAL_WAIT_NAMED_PIPE = voice_trigger._wait_named_pipe


class _FakeClient:
    """A stand-in for the pipe client, so the transport's policy is testable.

    The real client is ctypes talking to kernel32; what these tests are about
    is the *decisions* made around it - when to connect, what to send for each
    action, what to do when a write fails, and what to report when the host is
    absent or mute. Each of those is driven by making one of the three calls
    fail.
    """

    def __init__(self, connect_error=None, ack=None, send_error=None, fail_from=1):
        self.frames = []
        self.closed = False
        self.connected = False
        self._connect_error = connect_error
        self._ack = (
            {"accepted": True, "proto": voice_trigger.PROTO_VERSION}
            if ack is None
            else ack
        )
        self._send_error = send_error
        #: Which `send` call first fails, 1-based. The default fails them all;
        #: `fail_from=2` is how a test models "the press landed and the release
        #: did not", which is the direction that leaves a mic open.
        self._fail_from = fail_from
        self._sends = 0

    def connect(self):
        if self._connect_error is not None:
            raise self._connect_error
        self.connected = True

    def handshake(self, bridge_name=voice_trigger.BRIDGE_NAME):
        # Recorded through the same shape `send` uses, because the order of
        # frames on the wire is part of what these tests assert. A fake that
        # quietly omitted the HELLO would make every "this frame came first"
        # expectation pass for the wrong reason.
        #
        # `send_error` deliberately does not apply here: it models a pipe that
        # dies *after* the session is up, which is the case that has to leave
        # the transport's session state recoverable.
        self.frames.append(
            (
                voice_trigger.T_HELLO,
                json.dumps(
                    {"bridge": bridge_name, "proto": voice_trigger.PROTO_VERSION}
                ).encode("utf-8"),
            )
        )
        if isinstance(self._ack, Exception):
            raise self._ack
        return self._ack

    def send(self, kind, payload=b""):
        self._sends += 1
        if self._send_error is not None and self._sends >= self._fail_from:
            raise self._send_error
        self.frames.append((kind, payload))

    def close(self):
        self.closed = True
        self.connected = False

    @property
    def kinds(self):
        return [kind for kind, _ in self.frames]

    @property
    def seqs(self):
        """The ``seq`` of each mic frame, in order. ``HELLO`` carries none."""

        return [
            json.loads(payload.decode("utf-8")).get("seq")
            for kind, payload in self.frames
            if kind in (voice_trigger.T_MIC_DOWN, voice_trigger.T_MIC_UP)
        ]


class _ClientFactory:
    """Hands out the fakes in order, then keeps handing out the last one."""

    def __init__(self, *clients):
        self._queue = list(clients)
        self.calls = []

    def __call__(self, pipe_name, timeout):
        self.calls.append((pipe_name, timeout))
        if len(self._queue) > 1:
            return self._queue.pop(0)
        return self._queue[0]


class IpcTriggerTests(unittest.TestCase):
    """The replacement transport. It speaks the protocol now."""

    #: A pipe name that cannot exist, so "absent" is guaranteed rather than
    #: dependent on whether the real host happens to be running.
    _NO_SUCH_HOST = r"\\.\pipe\voicetyper-rc003-no-such-host-for-this-test"

    def setUp(self):
        # The presence probe is a module-level OS call. Patch it so these tests
        # are about the transport's policy rather than about whether a real
        # VoiceTyper happens to be running here - the OS call itself has its
        # own real-server tests below.
        patcher = mock.patch.object(
            voice_trigger, "_wait_named_pipe", return_value=True
        )
        self.probe = patcher.start()
        self.addCleanup(patcher.stop)

    def _trigger(self, *clients, **kwargs):
        factory = _ClientFactory(*(clients or (_FakeClient(),)))
        return voice_trigger.IpcTrigger(client_factory=factory, **kwargs), factory

    # ── What the transport is for ───────────────────────────────────────────

    def test_pipe_name_matches_the_documented_protocol(self):
        self.assertEqual(voice_trigger.PIPE_NAME, r"\\.\pipe\voicetyper-rc003")
        self.assertEqual(self._trigger()[0]._pipe_name, voice_trigger.PIPE_NAME)

    def test_backend_name_is_ipc(self):
        self.assertEqual(self._trigger()[0].backend_name(), "ipc")

    def test_absent_host_is_reported_as_host_absent(self):
        self.probe.return_value = False
        trigger, factory = self._trigger()
        self.assertFalse(trigger.host_present())
        result = trigger.notify(_TAP, _TOKENS)
        self.assertIs(result.outcome, voice_trigger.TriggerOutcome.HOST_ABSENT)
        self.assertFalse(result.delivered)
        self.assertEqual(result.backend, "ipc")
        self.assertIn("no listener", result.detail)
        # An absent host must not even be dialled: CreateFileW on a pipe with
        # no server blocks until one appears, and this runs on a button press.
        self.assertEqual(factory.calls, [])

    def test_absent_host_never_falls_back_to_injecting_the_chord(self):
        # The load-bearing negative test of the whole seam. If the ipc
        # transport ever "helpfully" injected the chord when the host was
        # missing, the bridge would go back to firing keystrokes into the void
        # - the exact defect that took three sessions to diagnose.
        self.probe.return_value = False
        trigger, _ = self._trigger()
        with _PatchVoiceFns() as fns:
            for action in (_TAP, _KEY_DOWN, _KEY_UP):
                trigger.notify(action, _TOKENS)
        fns.assert_nothing_was_emitted(self)

    def test_a_present_host_also_never_injects_the_chord(self):
        trigger, _ = self._trigger()
        with _PatchVoiceFns() as fns:
            trigger.notify(_TAP, _TOKENS)
        fns.assert_nothing_was_emitted(self)

    def test_a_dead_connection_never_injects_the_chord_either(self):
        trigger, _ = self._trigger(_FakeClient(send_error=OSError("broken pipe")))
        with _PatchVoiceFns() as fns:
            trigger.notify(_TAP, _TOKENS)
        fns.assert_nothing_was_emitted(self)

    # ── The handshake ───────────────────────────────────────────────────────

    def test_a_failed_handshake_is_reported_as_failed_not_delivered(self):
        trigger, _ = self._trigger(_FakeClient(ack=voice_trigger.FrameError("junk")))
        result = trigger.notify(_TAP, _TOKENS)
        self.assertIs(result.outcome, voice_trigger.TriggerOutcome.FAILED)
        self.assertFalse(result.delivered)
        self.assertIn("handshake", result.detail)

    def test_a_host_that_will_not_connect_is_reported_as_failed(self):
        trigger, _ = self._trigger(
            _FakeClient(connect_error=OSError("all instances busy"))
        )
        result = trigger.notify(_TAP, _TOKENS)
        self.assertIs(result.outcome, voice_trigger.TriggerOutcome.FAILED)
        self.assertFalse(result.delivered)

    def test_a_rejected_handshake_reports_the_hosts_reason(self):
        # The host answers a version it does not speak with
        # `accepted:false, reason:"protocol"` rather than with silence. That
        # reason is the entire point of answering instead of hanging up, so it
        # has to reach the log.
        trigger, _ = self._trigger(
            _FakeClient(ack={"accepted": False, "reason": "protocol"})
        )
        result = trigger.notify(_TAP, _TOKENS)
        self.assertIs(result.outcome, voice_trigger.TriggerOutcome.FAILED)
        self.assertIn("rejected", result.detail)
        self.assertIn("protocol", result.detail)

    def test_a_rejected_handshake_sends_nothing_down_the_pipe(self):
        client = _FakeClient(ack={"accepted": False, "reason": "protocol"})
        trigger, _ = self._trigger(client)
        trigger.notify(_TAP, _TOKENS)
        self.assertEqual(
            client.kinds,
            [voice_trigger.T_HELLO],
            "nothing beyond the handshake may be sent to a host that said no",
        )
        self.assertTrue(client.closed)

    def test_the_handshake_offers_this_build_and_this_protocol(self):
        client = _FakeClient()
        trigger, _ = self._trigger(client)
        trigger.notify(_TAP, _TOKENS)
        kind, payload = client.frames[0]
        self.assertEqual(kind, voice_trigger.T_HELLO)
        hello = json.loads(payload.decode("utf-8"))
        self.assertEqual(hello["proto"], voice_trigger.PROTO_VERSION)
        self.assertTrue(hello["bridge"], "the host's log should name who connected")

    # ── Action to frame ─────────────────────────────────────────────────────

    def test_a_tap_on_an_idle_session_opens_it_with_mic_down(self):
        client = _FakeClient()
        trigger, _ = self._trigger(client)
        self.assertTrue(trigger.notify(_TAP, _TOKENS).delivered)
        self.assertEqual(
            client.kinds, [voice_trigger.T_HELLO, voice_trigger.T_MIC_DOWN]
        )

    def test_a_second_tap_closes_the_session_with_mic_up(self):
        # TOGGLE mode emits the same action at both ends of a session. The host
        # has no toggle to flip - it is press-and-hold - so the pair has to
        # become a down/up edge pair, and only this transport's own state can
        # tell the two taps apart.
        client = _FakeClient()
        trigger, _ = self._trigger(client)
        trigger.notify(_TAP, _TOKENS)
        trigger.notify(_TAP, _TOKENS)
        self.assertEqual(
            client.kinds,
            [voice_trigger.T_HELLO, voice_trigger.T_MIC_DOWN, voice_trigger.T_MIC_UP],
        )

    def test_hold_mode_maps_key_down_and_key_up_straight_through(self):
        client = _FakeClient()
        trigger, _ = self._trigger(client)
        trigger.notify(_KEY_DOWN, _TOKENS)
        trigger.notify(_KEY_UP, _TOKENS)
        self.assertEqual(
            client.kinds,
            [voice_trigger.T_HELLO, voice_trigger.T_MIC_DOWN, voice_trigger.T_MIC_UP],
        )

    def test_a_key_up_always_closes_even_without_a_key_down(self):
        # A release is the dangerous direction - it is what stops the recorder
        # - so it is never withheld on the grounds that this side disagrees
        # about the state.
        client = _FakeClient()
        trigger, _ = self._trigger(client)
        trigger.notify(_KEY_UP, _TOKENS)
        self.assertEqual(client.kinds, [voice_trigger.T_HELLO, voice_trigger.T_MIC_UP])

    def test_every_mic_frame_carries_an_increasing_sequence(self):
        client = _FakeClient()
        trigger, _ = self._trigger(client)
        for action in (_KEY_DOWN, _KEY_UP, _KEY_DOWN, _KEY_UP):
            trigger.notify(action, _TOKENS)
        self.assertEqual(client.seqs, [1, 2, 3, 4])

    # ── The connection lifecycle ────────────────────────────────────────────

    def test_the_connection_is_reused_across_presses(self):
        trigger, factory = self._trigger()
        for _ in range(4):
            trigger.notify(_TAP, _TOKENS)
        self.assertEqual(len(factory.calls), 1, "one connect, not one per press")

    def test_a_failed_write_is_reported_and_drops_the_connection(self):
        client = _FakeClient(send_error=OSError("broken pipe"))
        trigger, _ = self._trigger(client)
        result = trigger.notify(_TAP, _TOKENS)
        self.assertIs(result.outcome, voice_trigger.TriggerOutcome.FAILED)
        self.assertIn("write failed", result.detail)
        self.assertTrue(client.closed)
        # `host_present` must go back to asking the probe, which is what proves
        # the dead client was forgotten rather than merely reported on.
        self.probe.return_value = False
        self.assertFalse(trigger.host_present())

    def test_the_next_press_reconnects_after_a_write_failure(self):
        dead = _FakeClient(send_error=OSError("broken pipe"))
        fresh = _FakeClient()
        trigger, factory = self._trigger(dead, fresh)
        trigger.notify(_TAP, _TOKENS)
        self.assertTrue(trigger.notify(_TAP, _TOKENS).delivered)
        self.assertEqual(len(factory.calls), 2)
        self.assertEqual(
            fresh.kinds, [voice_trigger.T_HELLO, voice_trigger.T_MIC_DOWN]
        )

    def test_a_reconnect_settles_a_session_whose_release_was_lost(self):
        # The dangerous direction, and the reason the reconnect has recovery at
        # all: the press landed and the release did not, so the host is still
        # recording. The new connection has to settle that.
        #
        # The second MIC_UP is not a duplicate bug - the frame for the press
        # that triggered the reconnect was decided before the connection was
        # repaired, and a release is the direction that is safe to repeat. What
        # must never happen is a *press* being swallowed by the recovery.
        dead = _FakeClient(send_error=OSError("broken pipe"), fail_from=2)
        fresh = _FakeClient()
        trigger, factory = self._trigger(dead, fresh)
        trigger.notify(_KEY_DOWN, _TOKENS)  # lands
        trigger.notify(_KEY_UP, _TOKENS)    # the release fails; still recording
        trigger.notify(_KEY_UP, _TOKENS)    # reconnects, settles, releases again
        self.assertEqual(len(factory.calls), 2)
        self.assertEqual(
            fresh.kinds,
            [voice_trigger.T_HELLO, voice_trigger.T_MIC_UP, voice_trigger.T_MIC_UP],
            "the lost release must be settled on the new connection",
        )

    def test_a_failed_press_does_not_mark_the_session_open(self):
        # The other direction, and it matters just as much: a write that failed
        # means the host never saw the MIC_DOWN, so there is nothing to settle
        # and the reconnect must not send a release for a session that never
        # started.
        dead = _FakeClient(send_error=OSError("broken pipe"))
        fresh = _FakeClient()
        trigger, _ = self._trigger(dead, fresh)
        trigger.notify(_KEY_DOWN, _TOKENS)  # fails
        trigger.notify(_KEY_DOWN, _TOKENS)  # reconnects and presses
        self.assertEqual(
            fresh.kinds, [voice_trigger.T_HELLO, voice_trigger.T_MIC_DOWN]
        )

    def test_a_reconnect_does_not_release_a_session_that_never_opened(self):
        dead = _FakeClient(connect_error=OSError("no server"))
        fresh = _FakeClient()
        trigger, _ = self._trigger(dead, fresh)
        trigger.notify(_KEY_DOWN, _TOKENS)  # never connected; nothing is recording
        trigger.notify(_KEY_DOWN, _TOKENS)
        self.assertEqual(
            fresh.kinds, [voice_trigger.T_HELLO, voice_trigger.T_MIC_DOWN]
        )

    def test_close_says_bye_and_hangs_up(self):
        client = _FakeClient()
        trigger, _ = self._trigger(client)
        trigger.notify(_TAP, _TOKENS)
        trigger.close()
        self.assertEqual(client.kinds[-1], voice_trigger.T_BYE)
        self.assertTrue(client.closed)
        self.probe.return_value = False
        self.assertFalse(trigger.host_present(), "the closed client must be forgotten")

    def test_close_is_safe_with_no_connection_and_twice_over(self):
        client = _FakeClient()
        trigger, _ = self._trigger(client)
        trigger.close()
        trigger.close()
        self.assertEqual(
            client.frames, [], "no connection means nothing to say BYE to"
        )

    def test_close_after_a_failed_write_does_not_raise(self):
        trigger, _ = self._trigger(_FakeClient(send_error=OSError("broken pipe")))
        trigger.notify(_TAP, _TOKENS)
        trigger.close()

    def test_the_probe_is_not_consulted_while_connected(self):
        # WaitNamedPipeW answers "absent" for the instance *we* are holding, so
        # asking it while connected would report the host gone at the exact
        # moment we are talking to it.
        trigger, _ = self._trigger()
        trigger.notify(_TAP, _TOKENS)
        self.probe.reset_mock()
        self.assertTrue(trigger.host_present())
        self.assertEqual(self.probe.call_count, 0)

    def test_the_probe_is_asked_about_this_triggers_own_pipe_name(self):
        trigger, _ = self._trigger(pipe_name=r"\\.\pipe\some-other-name")
        trigger.host_present()
        self.probe.assert_called_once_with(r"\\.\pipe\some-other-name")

    def test_host_present_does_not_raise_on_a_name_the_os_rejects(self):
        # A malformed name must read as "absent", not blow up inside a button
        # callback. The old implementation opened the pipe, so "\0" raised
        # ValueError ("embedded null character") - not an OSError - and
        # escaped. WaitNamedPipeW answers FALSE (ERROR_BAD_PATHNAME) instead.
        #
        # `_REAL_WAIT_NAMED_PIPE`, not `voice_trigger._wait_named_pipe`: the
        # latter is the mock `setUp` installed, so re-patching with it would
        # re-install the mock and this test would assert nothing.
        with mock.patch.object(
            voice_trigger, "_wait_named_pipe", _REAL_WAIT_NAMED_PIPE
        ):
            for junk in ("", "\0", "not a pipe at all"):
                with self.subTest(junk=junk):
                    self.assertFalse(
                        voice_trigger.IpcTrigger(pipe_name=junk).host_present()
                    )

    @unittest.skipIf(sys.platform == "win32", "asserts the non-Windows branch")
    def test_off_windows_the_probe_reports_absent_rather_than_raising(self):
        with mock.patch.object(
            voice_trigger, "_wait_named_pipe", _REAL_WAIT_NAMED_PIPE
        ):
            self.assertFalse(voice_trigger.IpcTrigger().host_present())


class FrameCodecTests(unittest.TestCase):
    """The wire format, pinned byte-for-byte.

    A frame layout that is only *self*-consistent is worth very little here:
    the two ends are written in different languages, so what has to hold is
    that a frame is exactly the bytes the other side's parser expects.
    """

    def test_the_header_is_twelve_little_endian_bytes(self):
        frame = voice_trigger.encode_frame(voice_trigger.T_MIC_DOWN, b"{}")
        self.assertEqual(frame[:4], b"\x43\x31\x4d\x56")  # 0x564D3143, LE
        self.assertEqual(int.from_bytes(frame[4:6], "little"), voice_trigger.PROTO_VERSION)
        self.assertEqual(int.from_bytes(frame[6:8], "little"), voice_trigger.T_MIC_DOWN)
        self.assertEqual(int.from_bytes(frame[8:12], "little"), 2)
        self.assertEqual(len(frame), voice_trigger.HEADER_LEN + 2)

    def test_the_magic_is_the_hex_value_not_an_ascii_annotation(self):
        # 0x564D3143 spells "VM1C" read big-endian, which is *not* what the
        # design doc's table used to annotate it as ("VC1\0" would be
        # 0x56433100). The hex is the contract; this pins which of the two was
        # implemented, so the choice cannot drift on this side of the seam
        # either. Both renderings are asserted, because conflating them is
        # exactly how the annotation went wrong in the first place.
        self.assertEqual(voice_trigger.FRAME_MAGIC, 0x564D3143)
        self.assertEqual(voice_trigger.FRAME_MAGIC.to_bytes(4, "big"), b"VM1C")
        self.assertEqual(voice_trigger.FRAME_MAGIC.to_bytes(4, "little"), b"C1MV")

    def test_every_payload_size_round_trips(self):
        for size in (0, 1, 2, 11, 12, 13, 255, 4096, voice_trigger.MAX_PAYLOAD):
            with self.subTest(size=size):
                payload = bytes((i % 251) + 1 for i in range(size))
                frame = voice_trigger.encode_frame(voice_trigger.T_MIC_UP, payload)
                kind, decoded, consumed = voice_trigger.decode_frame(frame)
                self.assertEqual(kind, voice_trigger.T_MIC_UP)
                self.assertEqual(decoded, payload)
                self.assertEqual(consumed, len(frame))

    def test_a_short_buffer_is_incomplete_not_an_error(self):
        # A pipe read can return part of a frame. Incomplete is a "read more",
        # not a "give up" - conflating the two turns a normal partial read into
        # a dropped session.
        frame = voice_trigger.encode_frame(voice_trigger.T_PING, b"abc")
        for cut in range(voice_trigger.HEADER_LEN):
            with self.subTest(cut=cut):
                self.assertIsNone(voice_trigger.decode_frame(frame[:cut]))

    def test_a_partial_payload_is_incomplete_not_an_error(self):
        frame = voice_trigger.encode_frame(voice_trigger.T_PING, b"abcdef")
        for cut in range(voice_trigger.HEADER_LEN, len(frame)):
            with self.subTest(cut=cut):
                self.assertIsNone(voice_trigger.decode_frame(frame[:cut]))

    def test_decode_consumes_exactly_one_frame_and_says_how_many_bytes(self):
        one = voice_trigger.encode_frame(voice_trigger.T_MIC_DOWN, b"{}")
        two = voice_trigger.encode_frame(voice_trigger.T_MIC_UP, b"{}")
        kind, payload, consumed = voice_trigger.decode_frame(one + two)
        self.assertEqual(kind, voice_trigger.T_MIC_DOWN)
        self.assertEqual(payload, b"{}")
        self.assertEqual(consumed, len(one))

    def test_a_bad_magic_is_an_error_and_reports_what_it_saw(self):
        frame = bytearray(voice_trigger.encode_frame(voice_trigger.T_PING))
        frame[0] = 0xFF
        with self.assertRaises(voice_trigger.FrameError) as caught:
            voice_trigger.decode_frame(bytes(frame))
        self.assertIn("magic", str(caught.exception).lower())

    def test_an_unknown_version_is_an_error_not_a_desync(self):
        frame = bytearray(voice_trigger.encode_frame(voice_trigger.T_PING))
        frame[4:6] = (voice_trigger.PROTO_VERSION + 1).to_bytes(2, "little")
        with self.assertRaises(voice_trigger.FrameError) as caught:
            voice_trigger.decode_frame(bytes(frame))
        self.assertIn("version", str(caught.exception).lower())

    def test_an_oversized_payload_is_refused_before_reading_it(self):
        frame = bytearray(voice_trigger.encode_frame(voice_trigger.T_PING))
        frame[8:12] = (voice_trigger.MAX_PAYLOAD + 1).to_bytes(4, "little")
        with self.assertRaises(voice_trigger.FrameError) as caught:
            voice_trigger.decode_frame(bytes(frame))
        self.assertIn("ceiling", str(caught.exception))

    def test_encoding_an_oversized_payload_is_refused(self):
        with self.assertRaises(voice_trigger.FrameError):
            voice_trigger.encode_frame(
                voice_trigger.T_MIC_DOWN, b"x" * (voice_trigger.MAX_PAYLOAD + 1)
            )


def _host_source() -> Optional[Path]:
    """The host's listener source, if this checkout holds both sides.

    The bridge repo is standalone; the seam folder is what carries both. When
    only the bridge is present there is nothing to compare against, so the
    contract tests below skip rather than pass vacuously.
    """

    for parent in Path(__file__).resolve().parents:
        candidate = parent / "voicetyper" / "src" / "ipc.rs"
        if candidate.is_file():
            return candidate
    return None


@unittest.skipIf(
    _host_source() is None, "the host's source is not in this checkout"
)
class HostContractTests(unittest.TestCase):
    """The constants that have to agree across the two languages.

    Two implementations of one wire format, in two languages, with no shared
    header: they cannot be trusted to stay in step by inspection. These read
    the host's source and compare, so a change on either side that is not
    mirrored fails here rather than at a live session.
    """

    @classmethod
    def setUpClass(cls):
        cls.text = _host_source().read_text(encoding="utf-8")

    def _rust_int(self, name):
        # The host declares these as `u16`/`u32`/`usize`, so the type is
        # matched loosely on purpose - pinning it here would make this test
        # fail on a change that does not affect the wire format.
        match = re.search(
            rf"const\s+{name}\s*:\s*\w+\s*=\s*(0x[0-9A-Fa-f_]+|\d+)\s*;", self.text
        )
        self.assertIsNotNone(match, f"{name} not found in the host's source")
        raw = match.group(1)
        return int(raw.replace("_", ""), 16 if raw.startswith("0x") else 10)

    def test_the_protocol_version_matches(self):
        self.assertEqual(
            voice_trigger.PROTO_VERSION, self._rust_int("PROTO_VERSION")
        )

    def test_the_magic_matches(self):
        self.assertEqual(voice_trigger.FRAME_MAGIC, self._rust_int("MAGIC"))

    def test_the_header_length_matches(self):
        self.assertEqual(voice_trigger.HEADER_LEN, self._rust_int("HEADER_LEN"))

    def test_the_payload_ceiling_matches(self):
        match = re.search(r"const\s+MAX_PAYLOAD\s*:\s*u\d+\s*=\s*1\s*<<\s*(\d+)\s*;", self.text)
        self.assertIsNotNone(match, "MAX_PAYLOAD not found in the host's source")
        self.assertEqual(voice_trigger.MAX_PAYLOAD, 1 << int(match.group(1)))

    def test_every_message_type_matches(self):
        for ours, theirs in (
            (voice_trigger.T_HELLO, "T_HELLO"),
            (voice_trigger.T_HELLO_ACK, "T_HELLO_ACK"),
            (voice_trigger.T_MIC_DOWN, "T_MIC_DOWN"),
            (voice_trigger.T_MIC_UP, "T_MIC_UP"),
            (voice_trigger.T_PING, "T_PING"),
            (voice_trigger.T_PONG, "T_PONG"),
            (voice_trigger.T_BYE, "T_BYE"),
        ):
            with self.subTest(constant=theirs):
                self.assertEqual(ours, self._rust_int(theirs))

    def test_the_pipe_name_matches(self):
        match = re.search(r'const\s+PIPE_NAME\s*:\s*&str\s*=\s*r"([^"]+)"\s*;', self.text)
        self.assertIsNotNone(match, "PIPE_NAME not found in the host's source")
        self.assertEqual(voice_trigger.PIPE_NAME, match.group(1))


@unittest.skipUnless(
    sys.platform == "win32",
    "the real named-pipe probe needs kernel32; off Windows _wait_named_pipe "
    "correctly reports absent without asking anyone",
)
class RealNamedPipeProbeTests(unittest.TestCase):
    """The OS calls themselves, against a genuine Windows named-pipe server.

    This is the test that would have caught the original probe. That version
    used ``open(pipe_name, "r+b")``, which *connects* rather than queries: it
    answered True once and then False on every later call, because the first
    probe consumed the server's only available instance. A fake probe cannot
    reproduce that - only a real server can, which is why these tests stand one
    up with ``multiprocessing.connection.Listener`` (a genuine
    ``CreateNamedPipe`` server).

    **Every test here binds a scratch name, never the production one.** The
    subject is the probe and the handshake, and neither depends on the name;
    the host's name does. The host creates it with ``nMaxInstances = 1``
    (``voicetyper/src/ipc.rs:675``), so while the seam is running *every* later
    ``CreateNamedPipe`` on that name is refused with ``ERROR_PIPE_BUSY`` (231),
    whatever flags the caller asks for. Binding the production name made these
    five tests fail at the exact moment the feature they cover started working
    - and only then, which is the worst way for a test to be wrong.
    ``test_a_name_with_one_instance_refuses_a_second_server`` below is that
    measurement, kept executable rather than asserted here.
    """

    #: Distinguishes this class's pipes from each other and from other runs.
    _scratch = 0

    def _pipe_name(self) -> str:
        """A pipe name this test owns outright.

        Per-test rather than per-class: ``mpc.Listener`` sets
        ``FILE_FLAG_FIRST_PIPE_INSTANCE`` on its first handle, so a name shared
        with a listener an earlier test failed to close would come back as
        ``ERROR_ACCESS_DENIED`` instead of the error under test.
        """

        type(self)._scratch += 1
        return (
            rf"\\.\pipe\ovb-rc003-probe-test-{os.getpid()}-{type(self)._scratch}"
        )

    def _listener(self, name):
        return mpc.Listener(name, family="AF_PIPE")

    def _host_shaped_pipe(self, name):
        """Create ``name`` the way the host does: one instance, first-instance flag.

        ``ctypes.wintypes`` does not exist off Windows, so the import is local
        even though the class is already Windows-only - a module-level one
        would break collection on the machines where these tests self-skip.
        """

        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateNamedPipeW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
        ]
        k32.CreateNamedPipeW.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]

        handle = k32.CreateNamedPipeW(
            name,
            0x00000003 | 0x40000000 | 0x00080000,  # DUPLEX | OVERLAPPED | FIRST_INSTANCE
            0x00000000 | 0x00000000 | 0x00000000,  # TYPE_BYTE | READMODE_BYTE | WAIT
            1,  # nMaxInstances - the number this whole class turns on
            65536,
            65536,
            0,
            None,
        )
        self.assertNotEqual(
            handle,
            ctypes.c_void_p(-1).value,
            "could not create the first instance",
        )
        self.addCleanup(k32.CloseHandle, handle)

    def _raw_pipe_server(self, name, captured):
        """Serve ``name`` for real, and read one frame's bytes verbatim.

        The other tests in this class never read the pipe, so
        ``multiprocessing.connection.Listener`` is enough for them. Here it is
        not, and the way it fails is worth writing down because it reads as a
        fault in the *client*: an ``mpc.Connection`` frames every message with a
        4-byte **big-endian** length prefix, while a VC1 frame opens with the
        little-endian magic ``0x564D3143``. Read as an mpc length those four
        bytes are ``0x43314D56`` = 1127308630, so ``recv_bytes(64)`` raised
        ``OSError: bad message length`` inside the reader thread, the capture
        stayed empty, and the test reported "no HELLO reached the pipe" -
        evidence about the sender, for a fault in the reader. It could not ever
        have passed; it was not flaky, and re-running it never helped.

        So this reads raw bytes off a genuine ``CreateNamedPipeW`` server - the
        same OS call the host makes - and hands them back through ``captured``.
        Deliberately *no* ``FILE_FLAG_OVERLAPPED``, unlike
        ``_host_shaped_pipe``: an overlapped handle refuses a synchronous
        ``ReadFile``, and this reader blocks.

        Exceptions go into ``captured["error"]`` instead of being raised: a
        failure raised in a thread does not fail the test, it only prints. That
        is the second half of how the bug above stayed hidden, so the caller
        checks for it and fails with the real cause.
        """

        import ctypes
        import threading
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateNamedPipeW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
        ]
        k32.CreateNamedPipeW.restype = wintypes.HANDLE
        k32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        k32.ConnectNamedPipe.restype = wintypes.BOOL
        k32.ReadFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        k32.ReadFile.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]

        handle = k32.CreateNamedPipeW(
            name,
            0x00000003,  # PIPE_ACCESS_DUPLEX, blocking
            0x00000000 | 0x00000000 | 0x00000000,  # TYPE_BYTE | READMODE_BYTE | WAIT
            1,  # nMaxInstances
            65536,
            65536,
            0,
            None,
        )
        self.assertNotEqual(
            handle,
            ctypes.c_void_p(-1).value,
            "could not create the server's instance",
        )
        self.addCleanup(k32.CloseHandle, handle)

        def read_exactly(want):
            # A pipe read may return short; the frame is not short.
            buf = ctypes.create_string_buffer(want)
            got = b""
            while len(got) < want:
                n = wintypes.DWORD(0)
                if not k32.ReadFile(
                    handle, buf, want - len(got), ctypes.byref(n), None
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
                if n.value == 0:
                    raise OSError("the client closed the pipe mid-frame")
                got += buf.raw[: n.value]
            return got

        def serve_and_read():
            try:
                # FALSE with ERROR_PIPE_CONNECTED (535) means the client won
                # the race and is already here. That is success, not failure.
                if not k32.ConnectNamedPipe(handle, None):
                    err = ctypes.get_last_error()
                    if err != 535:
                        raise ctypes.WinError(err)
                header = read_exactly(voice_trigger.HEADER_LEN)
                # The length field is the header's last 4 bytes, little-endian.
                # Written out rather than unpacked with ``struct`` because that
                # byte order is the entire subject of this test.
                length = int.from_bytes(header[8:12], "little")
                captured["bytes"] = header + read_exactly(length)
            except BaseException as exc:  # recorded, not raised - see above
                captured["error"] = exc

        reader = threading.Thread(target=serve_and_read, daemon=True)
        reader.start()
        return reader

    def test_a_name_with_one_instance_refuses_a_second_server(self):
        """The reason the scratch name exists, as an executable fact.

        Not a restatement of the code above: this reproduces the host's own
        ``CreateNamedPipeW`` parameters on a name of its own and shows that a
        second server is refused with ``ERROR_PIPE_BUSY`` no matter what flags
        it asks for. So a test binding ``voice_trigger.PIPE_NAME`` cannot pass
        while the seam is up, and the failures that prompted this were the
        seam working, not the probe breaking.

        The flag is *not* what does it, which is easy to get wrong and was
        wrong in the notes that first explained this: on a name whose instance
        count is **not** exhausted, ``FILE_FLAG_FIRST_PIPE_INSTANCE`` gives
        ``ERROR_ACCESS_DENIED`` (5) instead.
        """

        name = self._pipe_name()
        self._host_shaped_pipe(name)
        with self.assertRaises(OSError) as caught:
            self._listener(name)
        self.assertEqual(
            caught.exception.winerror,
            231,
            "a one-instance name should refuse a second server with ERROR_PIPE_BUSY",
        )

    def test_false_with_no_server_then_true_with_one_then_false_again(self):
        name = self._pipe_name()
        trigger = voice_trigger.IpcTrigger(pipe_name=name)
        self.assertFalse(trigger.host_present())
        listener = self._listener(name)
        try:
            self.assertTrue(trigger.host_present())
        finally:
            listener.close()
        self.assertFalse(trigger.host_present())

    def test_probe_is_idempotent_and_does_not_consume_the_server_instance(self):
        # The regression, stated exactly: the old probe answered True, then
        # False, then False.
        name = self._pipe_name()
        trigger = voice_trigger.IpcTrigger(pipe_name=name)
        listener = self._listener(name)
        try:
            self.assertEqual([trigger.host_present() for _ in range(6)], [True] * 6)
            # ...and the server's instance must still be available to a real
            # client, because a presence check must not spend it.
            with open(name, "r+b", buffering=0):
                pass
        finally:
            listener.close()

    def test_a_host_that_does_not_speak_the_protocol_is_reported_as_failed(self):
        # A real listener that is not the host: the connection succeeds and the
        # handshake does not. FAILED is the honest answer - the alternative,
        # claiming delivery, would put a lie in the log for every press.
        name = self._pipe_name()
        trigger = voice_trigger.IpcTrigger(pipe_name=name, timeout=0.05)
        listener = self._listener(name)
        try:
            result = trigger.notify(_TAP, _TOKENS)
        finally:
            listener.close()
        self.assertIs(result.outcome, voice_trigger.TriggerOutcome.FAILED)
        self.assertFalse(result.delivered)
        self.assertIn("handshake", result.detail)

    def test_a_real_host_never_causes_the_chord_to_be_injected(self):
        name = self._pipe_name()
        trigger = voice_trigger.IpcTrigger(pipe_name=name, timeout=0.05)
        listener = self._listener(name)
        try:
            with _PatchVoiceFns() as fns:
                trigger.notify(_TAP, _TOKENS)
            fns.assert_nothing_was_emitted(self)
        finally:
            listener.close()

    def test_the_handshake_really_goes_out_on_a_real_pipe(self):
        # The client half of the protocol, over a real pipe, read back by an
        # independent reader. This is what proves `_PipeClient.send` writes
        # what `encode_frame` says it does, rather than only that the two
        # agree with each other.
        #
        # Read with `_raw_pipe_server`, not with an mpc Connection - see that
        # helper for why the obvious reader cannot work against a VC1 stream.
        name = self._pipe_name()
        captured = {}
        # The instance has to exist before `notify` goes looking for one, so
        # only the accept is threaded: `notify` blocks on that accept.
        reader = self._raw_pipe_server(name, captured)
        trigger = voice_trigger.IpcTrigger(pipe_name=name, timeout=0.2)
        result = trigger.notify(_TAP, _TOKENS)
        reader.join(timeout=5)

        # Checked before the assertions about the bytes: if the read itself
        # failed, "no HELLO reached the pipe" would be the wrong diagnosis and
        # it would be printed with confidence.
        self.assertFalse(reader.is_alive(), "the reader never finished")
        if "error" in captured:
            self.fail(f"reading the frame off the pipe failed: {captured['error']!r}")
        self.assertIs(result.outcome, voice_trigger.TriggerOutcome.FAILED)
        wire = captured["bytes"]
        self.assertGreaterEqual(
            len(wire), voice_trigger.HEADER_LEN, "no HELLO reached the pipe"
        )
        kind, payload, consumed = voice_trigger.decode_frame(wire)
        self.assertEqual(kind, voice_trigger.T_HELLO)
        self.assertEqual(consumed, len(wire))
        self.assertEqual(
            json.loads(payload.decode("utf-8"))["proto"], voice_trigger.PROTO_VERSION
        )


class TriggerResultTests(unittest.TestCase):
    def test_only_delivered_counts_as_delivered(self):
        for outcome in voice_trigger.TriggerOutcome:
            with self.subTest(outcome=outcome):
                result = voice_trigger.TriggerResult(outcome, "backend")
                self.assertEqual(
                    result.delivered, outcome is voice_trigger.TriggerOutcome.DELIVERED
                )

    def test_result_is_frozen_so_a_caller_cannot_rewrite_an_outcome(self):
        result = voice_trigger.TriggerResult(voice_trigger.TriggerOutcome.FAILED, "ipc")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            result.outcome = voice_trigger.TriggerOutcome.DELIVERED


class VoiceTriggerConfigNormalizationTests(unittest.TestCase):
    """A corrupt transport name must repair, never reject, and never to ipc."""

    def test_recognised_values_survive(self):
        for value in ("keyboard", "ipc"):
            with self.subTest(value=value):
                loaded = {"voice_trigger": value}
                config._normalize_voice_trigger(loaded)
                self.assertEqual(loaded["voice_trigger"], value)

    def test_junk_repairs_to_keyboard(self):
        for junk in ("", "nonsense", "IPC", None, 123, ["ipc"], {"a": 1}, True):
            with self.subTest(junk=junk):
                loaded = {"voice_trigger": junk}
                config._normalize_voice_trigger(loaded)
                self.assertEqual(loaded["voice_trigger"], "keyboard")

    def test_missing_key_is_filled_in(self):
        loaded = {}
        config._normalize_voice_trigger(loaded)
        self.assertEqual(loaded["voice_trigger"], "keyboard")

    def test_normalization_is_idempotent(self):
        loaded = {"voice_trigger": "telepathy"}
        config._normalize_voice_trigger(loaded)
        first = loaded["voice_trigger"]
        config._normalize_voice_trigger(loaded)
        self.assertEqual(loaded["voice_trigger"], first)


class VoiceTriggerConfigPersistenceTests(unittest.TestCase):
    def test_load_config_of_a_file_without_the_key_adds_the_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text('{"voice_hotkey": "ralt+space"}', encoding="utf-8")
            loaded = config.load_config(path)
        self.assertEqual(loaded["voice_trigger"], "keyboard")

    def test_load_config_repairs_a_corrupt_stored_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text('{"voice_trigger": "telepathy"}', encoding="utf-8")
            loaded = config.load_config(path)
        self.assertEqual(loaded["voice_trigger"], "keyboard")

    def test_save_then_load_preserves_ipc(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            values = config.default_config()
            values["voice_trigger"] = "ipc"
            config.save_config(path, values)
            self.assertEqual(config.load_config(path)["voice_trigger"], "ipc")

    def test_save_repairs_a_corrupt_value_before_it_hits_the_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            values = config.default_config()
            values["voice_trigger"] = "telepathy"
            config.save_config(path, values)
            self.assertEqual(config.load_config(path)["voice_trigger"], "keyboard")

    def test_saving_does_not_mutate_the_callers_dict(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            values = config.default_config()
            values["voice_trigger"] = "telepathy"
            config.save_config(path, values)
            self.assertEqual(values["voice_trigger"], "telepathy")


if __name__ == "__main__":
    unittest.main()
