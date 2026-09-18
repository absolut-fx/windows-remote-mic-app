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
import multiprocessing.connection as mpc
import sys
import tempfile
import unittest
from pathlib import Path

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


class IpcTriggerTests(unittest.TestCase):
    """The replacement transport. Today it diagnoses; it does not yet speak."""

    #: A pipe name that cannot exist, so "absent" is guaranteed rather than
    #: dependent on whether the real host happens to be running.
    _NO_SUCH_HOST = r"\\.\pipe\voicetyper-rc003-no-such-host-for-this-test"

    def test_pipe_name_matches_the_documented_protocol(self):
        self.assertEqual(voice_trigger.PIPE_NAME, r"\\.\pipe\voicetyper-rc003")
        self.assertEqual(voice_trigger.IpcTrigger()._pipe_name, voice_trigger.PIPE_NAME)

    def test_absent_host_is_reported_as_host_absent(self):
        trigger = voice_trigger.IpcTrigger(pipe_name=self._NO_SUCH_HOST)
        self.assertFalse(trigger.host_present())
        result = trigger.notify(_TAP, _TOKENS)
        self.assertIs(result.outcome, voice_trigger.TriggerOutcome.HOST_ABSENT)
        self.assertFalse(result.delivered)
        self.assertEqual(result.backend, "ipc")
        self.assertIn("no listener", result.detail)

    def test_absent_host_never_falls_back_to_injecting_the_chord(self):
        # This is the load-bearing negative test of the whole seam. If the
        # ipc transport ever "helpfully" injected the chord when the host was
        # missing, the bridge would go back to firing keystrokes into the
        # void - the exact defect that took three sessions to diagnose.
        trigger = voice_trigger.IpcTrigger(pipe_name=self._NO_SUCH_HOST)
        with _PatchVoiceFns() as fns:
            for action in (_TAP, _KEY_DOWN, _KEY_UP):
                trigger.notify(action, _TOKENS)
        fns.assert_nothing_was_emitted(self)

    def test_present_host_is_reported_as_failed_not_delivered(self):
        # The framing is not written yet, so with a host present the only
        # honest answer is FAILED - claiming DELIVERED here would put a lie in
        # the log for every session.
        trigger = voice_trigger.IpcTrigger(host_probe=lambda name: True)
        self.assertTrue(trigger.host_present())
        result = trigger.notify(_TAP, _TOKENS)
        self.assertIs(result.outcome, voice_trigger.TriggerOutcome.FAILED)
        self.assertFalse(result.delivered)
        self.assertIn("not implemented", result.detail)

    def test_a_present_host_also_never_injects_the_chord(self):
        trigger = voice_trigger.IpcTrigger(host_probe=lambda name: True)
        with _PatchVoiceFns() as fns:
            trigger.notify(_TAP, _TOKENS)
        fns.assert_nothing_was_emitted(self)

    def test_the_probe_is_asked_about_this_triggers_own_pipe_name(self):
        asked = []
        trigger = voice_trigger.IpcTrigger(
            pipe_name=r"\\.\pipe\some-other-name",
            host_probe=lambda name: asked.append(name) or False,
        )
        trigger.host_present()
        self.assertEqual(asked, [r"\\.\pipe\some-other-name"])

    def test_host_present_does_not_raise_on_a_name_the_os_rejects(self):
        # A malformed name must read as "absent", not blow up inside a button
        # callback. The old implementation opened the pipe, so "\0" raised
        # ValueError ("embedded null character") - not an OSError - and
        # escaped. WaitNamedPipeW answers FALSE (ERROR_BAD_PATHNAME) instead.
        for junk in ("", "\0", "not a pipe at all"):
            with self.subTest(junk=junk):
                self.assertFalse(voice_trigger.IpcTrigger(pipe_name=junk).host_present())

    @unittest.skipIf(sys.platform == "win32", "asserts the non-Windows branch")
    def test_off_windows_the_probe_reports_absent_rather_than_raising(self):
        self.assertFalse(voice_trigger.IpcTrigger().host_present())

    def test_backend_name_is_ipc(self):
        self.assertEqual(voice_trigger.IpcTrigger().backend_name(), "ipc")


@unittest.skipUnless(
    sys.platform == "win32",
    "the real named-pipe probe needs kernel32; off Windows _wait_named_pipe "
    "correctly reports absent without asking anyone",
)
class RealNamedPipeProbeTests(unittest.TestCase):
    """The OS call itself, against a genuine Windows named-pipe server.

    This is the test that would have caught the original probe. That version
    used ``open(pipe_name, "r+b")``, which *connects* rather than queries: it
    answered True once and then False on every later call, because the first
    probe consumed the server's only available instance. A fake probe cannot
    reproduce that - only a real server can, which is why these tests stand one
    up with ``multiprocessing.connection.Listener`` (a genuine
    ``CreateNamedPipe`` server).
    """

    def _listener(self):
        return mpc.Listener(voice_trigger.PIPE_NAME, family="AF_PIPE")

    def test_false_with_no_server_then_true_with_one_then_false_again(self):
        trigger = voice_trigger.IpcTrigger()  # the real PIPE_NAME
        self.assertFalse(trigger.host_present())
        listener = self._listener()
        try:
            self.assertTrue(trigger.host_present())
        finally:
            listener.close()
        self.assertFalse(trigger.host_present())

    def test_probe_is_idempotent_and_does_not_consume_the_server_instance(self):
        # The regression, stated exactly: the old probe answered True, then
        # False, then False.
        trigger = voice_trigger.IpcTrigger()
        listener = self._listener()
        try:
            self.assertEqual([trigger.host_present() for _ in range(6)], [True] * 6)
            # ...and the server's instance must still be available to a real
            # client, because a presence check must not spend it.
            with open(voice_trigger.PIPE_NAME, "r+b", buffering=0):
                pass
        finally:
            listener.close()

    def test_a_real_host_is_reported_as_failed_not_delivered(self):
        trigger = voice_trigger.IpcTrigger()
        listener = self._listener()
        try:
            result = trigger.notify(_TAP, _TOKENS)
        finally:
            listener.close()
        self.assertIs(result.outcome, voice_trigger.TriggerOutcome.FAILED)
        self.assertFalse(result.delivered)

    def test_a_real_host_never_causes_the_chord_to_be_injected(self):
        trigger = voice_trigger.IpcTrigger()
        listener = self._listener()
        try:
            with _PatchVoiceFns() as fns:
                trigger.notify(_TAP, _TOKENS)
            fns.assert_nothing_was_emitted(self)
        finally:
            listener.close()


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
