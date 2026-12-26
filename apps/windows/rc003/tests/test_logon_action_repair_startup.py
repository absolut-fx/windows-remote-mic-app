"""Tests for the startup-time stale-logon-task repair decision in settings_ui.

Pure-Python, no Qt: the settings window must decide whether this launch is a
logon launch before any Qt object exists (see settings_ui.main).
"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from ovb_rc003 import elevated_autostart as ea
from ovb_rc003 import settings_ui


class _NullLogger:
    def info(self, *_args, **_kwargs):
        pass

    def exception(self, *_args, **_kwargs):
        pass


class AttemptPredicateTests(unittest.TestCase):
    def test_only_frozen_and_elevated_attempts_repair(self):
        cases = {
            (True, True): True,
            (True, False): False,
            (False, True): False,
            (False, False): False,
        }
        for (frozen, elevated), expected in cases.items():
            with self.subTest(frozen=frozen, elevated=elevated):
                self.assertEqual(
                    settings_ui.should_attempt_logon_action_repair(
                        frozen=frozen, elevated=elevated
                    ),
                    expected,
                )


class StartupRepairDecisionTests(unittest.TestCase):
    def _result(self, outcome):
        return ea.ElevatedAutostartResult(outcome=outcome, message="test")

    def test_a_launch_already_carrying_autostart_does_not_query(self):
        with mock.patch.object(ea, "repair_logon_action") as repair:
            self.assertFalse(
                settings_ui.repair_stale_logon_action_for_startup(
                    launched_at_logon=True,
                    frozen=True,
                    elevated=True,
                    target_exe=Path("C:/app/RemoteMicRC003.exe"),
                    logger=_NullLogger(),
                )
            )
        repair.assert_not_called()

    def test_an_unelevated_or_unfrozen_launch_does_not_query(self):
        for frozen, elevated in ((False, True), (True, False), (False, False)):
            with self.subTest(frozen=frozen, elevated=elevated):
                with mock.patch.object(ea, "repair_logon_action") as repair:
                    self.assertFalse(
                        settings_ui.repair_stale_logon_action_for_startup(
                            launched_at_logon=False,
                            frozen=frozen,
                            elevated=elevated,
                            target_exe=Path("C:/app/RemoteMicRC003.exe"),
                            logger=_NullLogger(),
                        )
                    )
                repair.assert_not_called()

    def test_a_repaired_launch_counts_as_a_logon_launch(self):
        with mock.patch.object(
            ea,
            "repair_logon_action",
            return_value=self._result(ea.ElevatedAutostartOutcome.UPDATED),
        ) as repair:
            self.assertTrue(
                settings_ui.repair_stale_logon_action_for_startup(
                    launched_at_logon=False,
                    frozen=True,
                    elevated=True,
                    target_exe=Path("C:/app/RemoteMicRC003.exe"),
                    logger=_NullLogger(),
                )
            )
        repair.assert_called_once_with(Path("C:/app/RemoteMicRC003.exe"))

    def test_other_outcomes_do_not_make_it_a_logon_launch(self):
        for outcome in (
            ea.ElevatedAutostartOutcome.ALREADY_CURRENT,
            ea.ElevatedAutostartOutcome.NOT_REGISTERED,
            ea.ElevatedAutostartOutcome.SKIPPED,
            ea.ElevatedAutostartOutcome.FAILED,
        ):
            with self.subTest(outcome=outcome):
                with mock.patch.object(
                    ea, "repair_logon_action", return_value=self._result(outcome)
                ):
                    self.assertFalse(
                        settings_ui.repair_stale_logon_action_for_startup(
                            launched_at_logon=False,
                            frozen=True,
                            elevated=True,
                            target_exe=Path("C:/app/RemoteMicRC003.exe"),
                            logger=_NullLogger(),
                        )
                    )

    def test_a_raising_repair_never_breaks_startup(self):
        with mock.patch.object(
            ea, "repair_logon_action", side_effect=RuntimeError("boom")
        ):
            self.assertFalse(
                settings_ui.repair_stale_logon_action_for_startup(
                    launched_at_logon=False,
                    frozen=True,
                    elevated=True,
                    target_exe=Path("C:/app/RemoteMicRC003.exe"),
                    logger=_NullLogger(),
                )
            )


if __name__ == "__main__":
    unittest.main()
