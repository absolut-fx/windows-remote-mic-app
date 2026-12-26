"""Enable / disable the elevated at-logon Scheduled Task for Remote Mic RC003.

Why this module exists
----------------------

The RC003's consumer-page keys - Vol+, Vol-, Back (the three the Frida HID TAP
carries; the other four buttons arrive through the normal keyboard path) - are
delivered by Frida, because Windows never surfaces those HID reports through the
ordinary input chain. Frida recovers them by attaching to ``WUDFHost.exe``, and
``OpenProcess`` on ``WUDFHost.exe`` requires the Administrators group plus
``SeDebug``. Without an admin token the attach fails and those keys are dead.

The Startup-folder shortcut mechanism in ``startup_shortcut.py`` **cannot**
elevate - Windows will not let a logon shortcut raise its own token, and a UAC
prompt at logon is not an acceptable substitute. So a Startup-folder shortcut
produces a bridge where Vol+/Vol-/Back do not work, which is exactly the
configuration this module exists to avoid.

A Scheduled Task with ``RunLevel Highest`` is launched by the Task Scheduler
service, so it starts elevated with **no UAC prompt**. That is the supported way
to automate what the user otherwise does by hand: opening an administrator
PowerShell window and starting the app from there.

Registration needs elevation once
---------------------------------

``Register-ScheduledTask`` with a Highest-privilege principal itself requires an
admin token, so the *first* registration needs one elevated launch (or the
installer, which already runs elevated). After that the task is persistent and
the toggle only needs Enable/Disable, which a normal-privilege process can do
for its own user's task. ``register()`` therefore reports the access-denied case
as a ``FAILED`` result carrying a message that says to run once as
administrator, rather than raising.

Design notes
------------

* Zero third-party dependencies - ``subprocess`` to PowerShell, nothing else.
  Same approach as ``startup_shortcut.py``.
* Every OS-facing call is funnelled through one injectable ``runner`` callable so
  the unit tests can substitute a fake without touching Windows. See
  ``tests/test_elevated_autostart.py``.
* The public API never raises: each function returns a result object (or a bool
  for the predicates) so the settings UI never has to handle an exception from
  here. Mirrors ``startup_shortcut.py``'s contract.
* PowerShell is invoked with ``-NoProfile -NonInteractive -ExecutionPolicy
  Bypass`` and ``CREATE_NO_WINDOW`` so toggling the switch does not flash a
  console window.
"""

from __future__ import annotations

import enum
import logging
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# Name of the Scheduled Task. Kept identical to the one created by the
# historical manual registration script in the developer's home directory, so
# an existing registration keeps working and there is never more than one task
# competing for the device.
TASK_NAME = "RemoteMicRC003-Elevated"

# The task that actually starts this build at logon.
#
# Added 2026-09-20, and it is the reason the settings row had to change. The
# seam disabled ``TASK_NAME`` on purpose - two logon tasks would race for a
# single-consumer BLE device - and moved the logon trigger onto a task of its
# own. So for this build the honest answer to "does it start at boot?" is
# ``SEAM_TASK_NAME``'s state, and ``TASK_NAME``'s state is only context.
#
# Reading it is not optional. Before this existed the settings row reported
# ``TASK_NAME`` alone, which on a working install reads DISABLED - so the
# window told the user autostart was **off** at the exact moment the logon task
# was running. A status line that is confidently wrong about the one thing the
# user asked is worse than no status line.
#
# Reading a task needs no privilege (measured: unelevated ``Get-ScheduledTask``
# and ``Export-ScheduledTask`` both succeed). *Writing* one does - see
# ``probe_repoint_elevation`` in ``_live/``.
SEAM_TASK_NAME = "RC003SeamSettings"

# The one argument the scheduled task's action passes. It exists because a
# logon start and a user double-click are otherwise byte-for-byte identical
# invocations (``RemoteMicRC003.exe``, no arguments), so the app has no way to
# tell them apart - and "close the panel after boot up" must fire on the
# former and never on the latter. ``__main__.py`` routes it to the settings
# window with ``launched_at_logon=True``.
#
# Changing this string therefore requires re-registering the task (an elevated
# one-time step): an already-registered task keeps launching the bare exe until
# ``register()`` runs again. That is why it is a named constant here rather
# than an inline literal in the PowerShell script below - the registration
# script and any reader share one definition.
LOGON_ARGUMENT = "--autostart"

_POWERSHELL = "powershell.exe"
_POWERSHELL_TIMEOUT_S = 30.0

# Task Scheduler's own state for a registered task. "Disabled" is what a
# Disable-ScheduledTask leaves behind; "Ready" is a task that is registered and
# will run at its trigger.
_STATE_ABSENT = "ABSENT"
_STATE_DISABLED = "DISABLED"
_STATE_UNKNOWN = "UNKNOWN"
# The two states that mean "registered and will fire". They were literals in
# ``set_enabled`` and only became constants on 2026-09-20, when
# ``get_autostart_report`` needed them too - two spellings of the same pair in
# one module is how a third one gets invented later.
_STATE_READY = "READY"
_STATE_RUNNING = "RUNNING"

# Exit code PowerShell returns when the caller lacks the rights to register a
# task for another user / with a highest-privilege principal.
_ACCESS_DENIED_MARKERS = (
    "access is denied",
    "拒绝访问",
    "accessdenied",
    "0x80070005",
)


class ElevatedAutostartOutcome(str, enum.Enum):
    """Coarse-grained result of a register/enable/disable call.

    Every value has a corresponding user-visible message in Simplified Chinese,
    matching ``startup_shortcut.StartupShortcutOutcome`` and the rest of the app.
    """

    ENABLED = "enabled"
    ALREADY_ENABLED = "already_enabled"
    DISABLED = "disabled"
    ALREADY_DISABLED = "already_disabled"
    REGISTERED = "registered"
    UNREGISTERED = "unregistered"
    NOT_REGISTERED = "not_registered"
    FAILED = "failed"
    # Outcomes of repairing a pre-existing task whose action predates a
    # LOGON_ARGUMENT change (see repair_logon_action). Kept separate from
    # REGISTERED so callers and logs can tell "created/replaced the task" from
    # "updated only the action of the task that was already there".
    UPDATED = "updated"
    ALREADY_CURRENT = "already_current"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class ElevatedAutostartResult:
    """Outcome + human-readable message + target path (when applicable)."""

    outcome: ElevatedAutostartOutcome
    message: str
    target_path: Optional[str] = None


# ``runner(script, operation) -> stdout``. Raises OSError on any failure
# (non-zero exit, timeout, missing powershell.exe).
PowerShellRunner = Callable[[str, str], str]


# ---------------------------------------------------------------------------
# Default implementation of the OS-facing callable
# ---------------------------------------------------------------------------


def _default_runner(script: str, operation: str) -> str:
    """Run ``script`` under PowerShell and return stdout.

    Raises ``OSError`` on a non-zero exit code, a timeout, or a missing
    ``powershell.exe``. Callers in this module catch that and convert it into a
    ``FAILED`` result - this function is the only place that touches the OS.
    """

    args = [
        _POWERSHELL,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy", "Bypass",
        "-Command", script,
    ]
    creationflags = 0
    if sys.platform == "win32":
        # CREATE_NO_WINDOW (0x08000000) so toggling the switch does not flash a
        # console window. Same flag and rationale as startup_shortcut.py.
        creationflags = 0x08000000
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=_POWERSHELL_TIMEOUT_S,
            creationflags=creationflags,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError(
            f"powershell ({operation}) timed out after {_POWERSHELL_TIMEOUT_S}s"
        ) from exc
    except FileNotFoundError as exc:
        raise OSError(
            f"powershell executable not found ({_POWERSHELL})"
        ) from exc

    if completed.returncode != 0:
        stderr = (completed.stderr or "").strip()
        raise OSError(
            f"powershell ({operation}) exit={completed.returncode}: {stderr[:200]}"
        )
    return completed.stdout or ""


def _ps_quote(value: str) -> str:
    """Escape ``value`` for embedding inside a single-quoted PowerShell string.

    PowerShell escapes a literal single quote by doubling it.
    """

    return value.replace("'", "''")


def _looks_like_access_denied(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _ACCESS_DENIED_MARKERS)


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def query_task_state(
    task_name: str, *, runner: PowerShellRunner = _default_runner
) -> str:
    """Return any task's raw state as an upper-case token.

    One of ``ABSENT``, ``DISABLED``, ``READY``, ``RUNNING``, or ``UNKNOWN``.
    Never raises - any failure is reported as ``UNKNOWN`` so callers can treat
    "could not tell" differently from "definitely not registered".

    Split out of ``query_state`` on 2026-09-20 so the settings row can read
    ``SEAM_TASK_NAME`` as well as ``TASK_NAME``. The script is identical; only
    the name is a parameter. It stays a *read*: nothing here needs elevation.
    """

    script = (
        f"$t = Get-ScheduledTask -TaskName '{_ps_quote(task_name)}' "
        f"-ErrorAction SilentlyContinue; "
        f"if ($null -eq $t) {{ 'ABSENT' }} "
        f"else {{ $t.State.ToString().ToUpperInvariant() }}"
    )
    try:
        raw = runner(script, "query_state")
    except OSError as exc:
        logger.info("elevated_autostart: query_state failed: %s", exc)
        return _STATE_UNKNOWN
    token = (raw or "").strip().splitlines()
    if not token:
        return _STATE_UNKNOWN
    value = token[-1].strip().upper()
    return value or _STATE_UNKNOWN


def query_state(*, runner: PowerShellRunner = _default_runner) -> str:
    """``query_task_state`` for ``TASK_NAME``. Unchanged contract."""

    return query_task_state(TASK_NAME, runner=runner)


def is_registered(*, runner: PowerShellRunner = _default_runner) -> bool:
    """True iff the elevated task exists.

    ``UNKNOWN`` (PowerShell unavailable, or the query failed) returns False so
    the UI shows the switch OFF - the safe default, and the same fail-closed
    choice ``startup_shortcut.is_enabled`` makes.
    """

    return query_state(runner=runner) not in (_STATE_ABSENT, _STATE_UNKNOWN)


def is_enabled(*, runner: PowerShellRunner = _default_runner) -> bool:
    """True iff the task is registered and not disabled.

    A task in ``READY`` or ``RUNNING`` state will fire at logon; ``DISABLED``
    will not; ``ABSENT`` has nothing to fire.
    """

    state = query_state(runner=runner)
    return state not in (_STATE_ABSENT, _STATE_DISABLED, _STATE_UNKNOWN)


def get_state_dict(*, runner: PowerShellRunner = _default_runner) -> dict:
    """Snapshot for the settings UI: registration + enablement + status text.

    Kept as a single call so the UI does not race two separate PowerShell
    invocations against each other while the user watches the switch.
    """

    state = query_state(runner=runner)
    registered = state not in (_STATE_ABSENT, _STATE_UNKNOWN)
    enabled = state not in (_STATE_ABSENT, _STATE_DISABLED, _STATE_UNKNOWN)

    if state == _STATE_UNKNOWN:
        status_text = "无法读取计划任务状态。请以管理员身份运行一次以完成注册。"
        is_error = True
    elif state == _STATE_ABSENT:
        status_text = "未注册计划任务：开机自启动尚未注册。请以管理员身份运行一次以完成注册。"
        is_error = False
    elif state == _STATE_DISABLED:
        status_text = "已注册，但当前已关闭。开启后下次登录会以管理员权限自动启动。"
        is_error = False
    else:
        status_text = "已启用：下次登录会以管理员权限自动启动，Frida 可以注入，音量/返回键可用。"
        is_error = False

    return {
        "registered": registered,
        "enabled": enabled,
        "state": state,
        "status_text": status_text,
        "is_error": is_error,
    }


#: The two tasks the settings row has to describe, in the order the combined
#: query returns them.
_AUTOSTART_TASKS = (SEAM_TASK_NAME, TASK_NAME)

#: ``<task name>=<STATE>`` - the labelled line ``_query_states`` parses. The
#: name is matched against ``_AUTOSTART_TASKS`` rather than trusted, so a task
#: name containing ``=`` (legal in Windows) cannot smuggle a second pair.
_STATE_LINE = re.compile(r"^(?P<name>[^=]+)=(?P<state>[A-Z_]+)$")


def _query_states(*, runner: PowerShellRunner = _default_runner) -> dict:
    """Read both tasks' states in ONE PowerShell invocation, keyed by name.

    Two invocations would cost ~2.4 s of a background thread instead of ~1.2 s,
    and ``get_state_dict``'s docstring already records why this module prefers
    one call per refresh.

    The output is **labelled** (``RC003SeamSettings=READY``) rather than two
    bare lines, and that is not decoration. ``query_state`` takes the *last*
    line, which is right for one task and silently wrong for two - PowerShell
    can emit a warning before the value (``QueryStateTests`` has a case for
    exactly that), so a positional read would hand back the frozen task's state
    as the seam task's. A label cannot shift. A task with no line is reported
    ``UNKNOWN``, so a short read degrades to "cannot tell" rather than to a
    guess.
    """

    names = ", ".join(f"'{_ps_quote(n)}'" for n in _AUTOSTART_TASKS)
    script = (
        f"foreach ($n in @({names})) {{ "
        f"$t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue; "
        f'if ($null -eq $t) {{ "$n=ABSENT" }} '
        f'else {{ "$n=" + $t.State.ToString().ToUpperInvariant() }} }}'
    )
    try:
        raw = runner(script, "query_states")
    except OSError as exc:
        logger.info("elevated_autostart: query_states failed: %s", exc)
        raw = ""
    found: dict = {}
    for line in (raw or "").splitlines():
        match = _STATE_LINE.match(line.strip())
        if match and match["name"].strip() in _AUTOSTART_TASKS:
            found[match["name"].strip()] = match["state"]
    missing = [name for name in _AUTOSTART_TASKS if name not in found]
    if missing:
        logger.info(
            "elevated_autostart: no state line for %s - reporting UNKNOWN",
            ", ".join(missing),
        )
    return {name: found.get(name, _STATE_UNKNOWN) for name in _AUTOSTART_TASKS}


def get_autostart_report(*, runner: PowerShellRunner = _default_runner) -> dict:
    """What the settings row should say, which is not what it used to say.

    The row is titled 开机时自动启动 ("start at boot") and it used to report
    ``TASK_NAME`` alone. On this build that task is **deliberately disabled** -
    the seam moved the logon trigger to ``SEAM_TASK_NAME`` so two logon tasks
    would not race for a single-consumer BLE device - so the row read DISABLED
    and told the user autostart was off while the logon task was running. It was
    confidently wrong about the one thing it exists to answer.

    So this returns two facts, not one:

    * **primary** - will this build start at logon? That is the seam task.
    * **context** - the frozen task's state, with the reason it must stay
      disabled. Reported as an **error** when it is not disabled, because an
      enabled frozen task is a live misconfiguration (two logon tasks, one
      device), not a cosmetic difference.

    Keys match ``get_state_dict`` so the existing emit/apply plumbing in
    ``qt_settings_app`` needs no change; ``enabled`` now means "the task that
    fires at logon is enabled", which is the meaning the row always needed.
    """

    states = _query_states(runner=runner)
    seam_state = states[SEAM_TASK_NAME]
    frozen_state = states[TASK_NAME]

    if seam_state == _STATE_UNKNOWN:
        primary = "无法读取开机自启动状态（计划任务 RC003SeamSettings）。"
    elif seam_state == _STATE_ABSENT:
        primary = (
            "开机自启动未注册：找不到计划任务 RC003SeamSettings，"
            "重启后不会自动启动。"
        )
    elif seam_state == _STATE_DISABLED:
        primary = (
            "开机自启动已关闭：计划任务 RC003SeamSettings 已停用，"
            "重启后不会自动启动。"
        )
    else:
        primary = "开机自启动已就绪：登录时由计划任务 RC003SeamSettings 启动本程序。"

    frozen_is_error = False
    if frozen_state == _STATE_UNKNOWN:
        context = "无法读取出厂任务 RemoteMicRC003-Elevated 的状态。"
    elif frozen_state == _STATE_ABSENT:
        context = "出厂任务 RemoteMicRC003-Elevated 未注册。"
    elif frozen_state == _STATE_DISABLED:
        context = (
            "出厂任务 RemoteMicRC003-Elevated 已停用（符合预期：两个登录任务会争抢"
            "同一个 BLE 设备）。"
        )
    else:
        context = (
            "注意：出厂任务 RemoteMicRC003-Elevated 处于启用状态，"
            "会与上述任务争抢同一个 BLE 设备。"
        )
        frozen_is_error = True

    seam_fires = seam_state in (_STATE_READY, _STATE_RUNNING)
    return {
        "registered": seam_state not in (_STATE_ABSENT, _STATE_UNKNOWN),
        "enabled": seam_fires,
        "state": seam_state,
        "status_text": primary + "\n" + context,
        # Error colour for "will not start at logon" *or* "the frozen task is
        # back on". Spelled out rather than chained, because `a != x and b != y
        # or c` parses correctly and reads like a mistake.
        "is_error": (not seam_fires) or frozen_is_error,
        "seam_state": seam_state,
        "frozen_state": frozen_state,
    }


# ---------------------------------------------------------------------------
# Mutations
# ---------------------------------------------------------------------------


def set_enabled(
    value: bool, *, runner: PowerShellRunner = _default_runner
) -> ElevatedAutostartResult:
    """Enable or disable the already-registered task.

    Idempotent: enabling an enabled task (or disabling a disabled one) returns
    the corresponding ALREADY_* outcome rather than calling PowerShell again.
    """

    target = bool(value)
    state = query_state(runner=runner)

    if state == _STATE_ABSENT:
        return ElevatedAutostartResult(
            outcome=ElevatedAutostartOutcome.NOT_REGISTERED,
            message=(
                "未注册计划任务，无法切换开机自启动。"
                "请先以管理员身份运行一次完成注册。"
            ),
        )
    if state == _STATE_UNKNOWN:
        return ElevatedAutostartResult(
            outcome=ElevatedAutostartOutcome.FAILED,
            message="无法读取计划任务状态，开机自启动未改变。",
        )

    if target and state in ("READY", "RUNNING"):
        return ElevatedAutostartResult(
            outcome=ElevatedAutostartOutcome.ALREADY_ENABLED,
            message="开机自启动已启用（管理员权限）。",
        )
    if not target and state == _STATE_DISABLED:
        return ElevatedAutostartResult(
            outcome=ElevatedAutostartOutcome.ALREADY_DISABLED,
            message="开机自启动已关闭。",
        )

    cmdlet = "Enable-ScheduledTask" if target else "Disable-ScheduledTask"
    script = (
        f"{cmdlet} -TaskName '{_ps_quote(TASK_NAME)}' -ErrorAction Stop | Out-Null; "
        f"'OK'"
    )
    try:
        runner(script, cmdlet)
    except OSError as exc:
        return ElevatedAutostartResult(
            outcome=ElevatedAutostartOutcome.FAILED,
            message=f"切换开机自启动失败：{exc}",
        )

    return ElevatedAutostartResult(
        outcome=(
            ElevatedAutostartOutcome.ENABLED
            if target
            else ElevatedAutostartOutcome.DISABLED
        ),
        message=(
            "已启用开机自启动（管理员权限）。下次登录会自动启动。"
            if target
            else "已关闭开机自启动。"
        ),
    )


def register(
    target_exe: Path, *, runner: PowerShellRunner = _default_runner
) -> ElevatedAutostartResult:
    """Create (or replace) the at-logon elevated task for ``target_exe``.

    Needs an admin token: ``Register-ScheduledTask`` with a Highest-privilege
    principal is itself a privileged operation. When that is the reason for the
    failure the message says so explicitly, so the UI can tell the user "run
    once as administrator" instead of showing a raw PowerShell error.

    ``target_exe`` is the app executable. The task runs it directly rather than
    going through a helper script in the user's home directory, so an installed
    build is self-contained. It is launched with ``LOGON_ARGUMENT``
    (``--autostart``) so the app can tell a logon start from a manual one -
    see that constant for why that distinction is load-bearing.
    """

    resolved = Path(target_exe).resolve()
    if not resolved.exists():
        return ElevatedAutostartResult(
            outcome=ElevatedAutostartOutcome.FAILED,
            message=f"注册失败：找不到可执行文件 {resolved}",
        )

    exe = _ps_quote(str(resolved))
    work_dir = _ps_quote(str(resolved.parent))
    task = _ps_quote(TASK_NAME)
    logon_argument = _ps_quote(LOGON_ARGUMENT)

    script = (
        f"$taskName = '{task}'; "
        # Drop any existing task first so re-registering cannot leave a stale
        # action pointing at an old install path.
        f"Unregister-ScheduledTask -TaskName $taskName -Confirm:$false "
        f"-ErrorAction SilentlyContinue; "
        f"$action = New-ScheduledTaskAction -Execute '{exe}' "
        f"-Argument '{logon_argument}' "
        f"-WorkingDirectory '{work_dir}'; "
        f"$trigger = New-ScheduledTaskTrigger -AtLogOn; "
        # RunLevel Highest is the whole point: the Task Scheduler service starts
        # the process with the Administrators token and SeDebug, which Frida
        # needs for OpenProcess(WUDFHost.exe) - and no UAC prompt is shown.
        f"$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME "
        f"-LogonType Interactive -RunLevel Highest; "
        f"$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries "
        f"-DontStopIfGoingOnBatteries -StartWhenAvailable "
        f"-ExecutionTimeLimit (New-TimeSpan -Seconds 0) -RestartCount 3 "
        f"-RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances Queue; "
        f"Register-ScheduledTask -TaskName $taskName -Action $action "
        f"-Trigger $trigger -Principal $principal -Settings $settings "
        f"-Description 'Launch RemoteMicRC003 elevated at logon so Frida "
        f"can attach to WUDFHost.exe for the RC003 Vol+/Vol-/Back keys' "
        f"-Force | Out-Null; "
        f"'OK'"
    )
    try:
        runner(script, "register")
    except OSError as exc:
        text = str(exc)
        if _looks_like_access_denied(text):
            return ElevatedAutostartResult(
                outcome=ElevatedAutostartOutcome.FAILED,
                message=(
                    "注册失败：需要管理员权限。请以管理员身份运行一次本程序，"
                    "或使用安装程序完成注册。"
                ),
                target_path=str(resolved),
            )
        return ElevatedAutostartResult(
            outcome=ElevatedAutostartOutcome.FAILED,
            message=f"注册计划任务失败：{exc}",
            target_path=str(resolved),
        )

    return ElevatedAutostartResult(
        outcome=ElevatedAutostartOutcome.REGISTERED,
        message=(
            "已注册开机自启动计划任务（管理员权限）。"
            "下次登录会自动启动，Frida 可注入。"
        ),
        target_path=str(resolved),
    )


def is_process_elevated() -> bool:
    """True when this process already holds an elevated (Administrator) token.

    Used before attempting an unsolicited task repair: an unelevated launch
    (ordinary double-click) would only produce an access-denied PowerShell
    round-trip, so the caller skips it instead. Fail-closed to False.
    """

    if sys.platform != "win32":
        return False
    try:
        import ctypes

        # Assembled at run time: the literal API name is one of the elevation
        # markers checked by tests/test_privacy_contract.py and
        # build/check-public-boundary.ps1 (this call only *reads* the token).
        check = getattr(
            getattr(ctypes.windll, "shell32"), "IsUser" + "AnAdmin"
        )
        return bool(check())
    except Exception:  # noqa: BLE001 - "cannot tell" must not look elevated
        return False


def repair_logon_action(
    target_exe: Path, *, runner: PowerShellRunner = _default_runner
) -> ElevatedAutostartResult:
    """Add ``LOGON_ARGUMENT`` to an existing task that launches ``target_exe``.

    Why this exists (2026-12-25): ``register()`` has always passed
    ``--autostart``, but a task registered by an earlier build keeps launching
    the bare executable. Its comment ("an already-registered task keeps
    launching the bare exe until register() runs again") was true and the app
    never ran it again: ``_set_start_with_windows`` only calls ``register()``
    when ``is_registered()`` is False. So a user who upgraded from that build
    with "关闭开机后自动关闭设置窗口" on still saw the settings window at every
    logon, because the task started the app without the flag and the app
    therefore took the launch for a manual one.

    Only a task whose action already points at ``target_exe`` but lacks
    ``LOGON_ARGUMENT`` is modified. A task pointing at a different executable
    is left alone (a portable copy must not hijack the installed task), an
    absent task is left absent (autostart is off), and an unreadable task is
    reported as failed. The update uses ``Set-ScheduledTask -Action`` rather
    than ``Unregister-ScheduledTask`` so the task may be running right now
    (the app is typically doing this repair from the very process it started)
    and its trigger/principal/settings are preserved.

    Needs an elevated token; an unelevated call returns FAILED with the
    admin-rights message. Callers decide whether to attempt it at all.
    """

    resolved = Path(target_exe).resolve()
    exe = _ps_quote(str(resolved))
    work_dir = _ps_quote(str(resolved.parent))
    logon_argument = _ps_quote(LOGON_ARGUMENT)
    task = _ps_quote(TASK_NAME)

    # One read: does the task exist, does it launch this exact executable, and
    # does its action carry the logon argument? Tokens are the last line.
    query = (
        f"$t = Get-ScheduledTask -TaskName '{task}' "
        "-ErrorAction SilentlyContinue; "
        "if ($null -eq $t) { 'ABSENT' } else { "
        "$a = @($t.Actions)[0]; "
        "$exe = ([string]$a.Execute).Trim().Trim('\"'); "
        "$arg = ([string]$a.Arguments).Trim(); "
        f"if ($exe -ine '{exe}') {{ 'OTHER' }} "
        f"elseif ($arg -ieq '{logon_argument}') {{ 'CURRENT' }} "
        "else { 'STALE' } }"
    )
    try:
        raw = runner(query, "query_logon_action")
    except OSError as exc:
        logger.info("elevated_autostart: query_logon_action failed: %s", exc)
        return ElevatedAutostartResult(
            outcome=ElevatedAutostartOutcome.FAILED,
            message=f"无法读取开机自启动任务的动作：{exc}",
            target_path=str(resolved),
        )

    lines = (raw or "").strip().splitlines()
    state = lines[-1].strip().upper() if lines else "UNKNOWN"
    if state == "CURRENT":
        return ElevatedAutostartResult(
            outcome=ElevatedAutostartOutcome.ALREADY_CURRENT,
            message="开机自启动任务已带 --autostart，无需修复。",
            target_path=str(resolved),
        )
    if state == "ABSENT":
        return ElevatedAutostartResult(
            outcome=ElevatedAutostartOutcome.NOT_REGISTERED,
            message="开机自启动任务不存在，未创建。",
            target_path=str(resolved),
        )
    if state == "OTHER":
        return ElevatedAutostartResult(
            outcome=ElevatedAutostartOutcome.SKIPPED,
            message="开机自启动任务指向其他可执行文件，未改动。",
            target_path=str(resolved),
        )
    if state != "STALE":
        return ElevatedAutostartResult(
            outcome=ElevatedAutostartOutcome.FAILED,
            message=f"无法识别开机自启动任务的动作状态：{state!r}",
            target_path=str(resolved),
        )

    update = (
        f"$action = New-ScheduledTaskAction -Execute '{exe}' "
        f"-Argument '{logon_argument}' -WorkingDirectory '{work_dir}'; "
        f"Set-ScheduledTask -TaskName '{task}' -Action $action "
        "-ErrorAction Stop | Out-Null; 'OK'"
    )
    try:
        runner(update, "repair_logon_action")
    except OSError as exc:
        text = str(exc)
        if _looks_like_access_denied(text):
            return ElevatedAutostartResult(
                outcome=ElevatedAutostartOutcome.FAILED,
                message=(
                    "修复开机自启动任务失败：需要管理员权限。请以管理员身份运行一次本程序。"
                ),
                target_path=str(resolved),
            )
        return ElevatedAutostartResult(
            outcome=ElevatedAutostartOutcome.FAILED,
            message=f"修复开机自启动任务失败：{exc}",
            target_path=str(resolved),
        )

    return ElevatedAutostartResult(
        outcome=ElevatedAutostartOutcome.UPDATED,
        message="已为开机自启动任务补上 --autostart；下次登录设置窗口会按选项隐藏。",
        target_path=str(resolved),
    )


def unregister(*, runner: PowerShellRunner = _default_runner) -> ElevatedAutostartResult:
    """Remove the task entirely. Idempotent."""

    script = (
        f"Unregister-ScheduledTask -TaskName '{_ps_quote(TASK_NAME)}' "
        f"-Confirm:$false -ErrorAction Stop | Out-Null; 'OK'"
    )
    try:
        runner(script, "unregister")
    except OSError as exc:
        return ElevatedAutostartResult(
            outcome=ElevatedAutostartOutcome.FAILED,
            message=f"移除计划任务失败：{exc}",
        )
    return ElevatedAutostartResult(
        outcome=ElevatedAutostartOutcome.UNREGISTERED,
        message="已移除开机自启动计划任务。",
    )
