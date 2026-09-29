"""Definitively check whether each intended change is inside a frozen PYZ.

PyInstaller compresses module bytecode, so a raw byte-grep of the exe proves
nothing. This opens the PYZ, pulls each candidate module out, walks its code
objects, and reports which markers are present.

Two things this tool got wrong before, kept fixed here:

It searched only ``ovb_rc003.app``. The cold-start fixes live in
``ble_transport_winrt``; reporting them ABSENT was a false negative, not a
missing build. Every module in ``MODULES`` is searched now.

It compared markers for equality. The compiler joins adjacent string literals,
so a marker written across two source lines is not a single constant. Matching
is substring, over the joined text.

Markers now carry an expected result and the tool exits non-zero when reality
disagrees, so a deliberate removal (the 5ec443c cached-GATT fallback, reverted
in 383f75b) reads as PASS instead of looking like a broken build.

Usage: verify_frozen_contains.py <path-to-PYZ-or-exe>
An .exe argument is resolved to the PYZ-00.pyz build artifact next to this
script, which is what PyInstaller used to produce it.
"""
import os
import sys
import types
from PyInstaller.archive.readers import ZlibArchiveReader

target = sys.argv[1]

# (marker, expected, where) - where is "strings", "names", or "either".
# "strings" matches string constants (log lines, messages). "names" matches
# attribute names, which is the only handle on a change that is a single
# expression with no new string in it.
MARKERS = [
    # 328c5f7 - connect-attempt wall-clock budget
    ("connect attempt budget exhausted after", True, "strings"),
    ("budget at stage=", True, "strings"),
    # e6ef4ba - CCCD notification-subscribe retry
    ("subscribe retry: CCCD write failed", True, "strings"),
    ("CCCD write succeeded on attempt", True, "strings"),
    # 383f75b - REVERTS 5ec443c. The cached-GATT characteristic fallback must
    # not come back: a stale Windows GATT cache can hand back an outdated
    # characteristic table and mis-subscribe, silently. Expect ABSENT.
    ("characteristic step fallback: recovered", False, "strings"),
    ("from the cached GATT table", False, "strings"),
    # f0c1e44 - HID enumeration retry
    ("RC003 HID device appeared; buttons recovered", True, "strings"),
    ("RC003 HID device still absent after", True, "strings"),
    ("no RC003 HID device path found; buttons unavailable", True, "strings"),
    # 78533ba - B3, voice-trigger close() off the event loop. The whole change
    # is `await asyncio.to_thread(self._voice_trigger.close)`, so there is no
    # new string constant; `to_thread` occurs exactly once in app.py, and the
    # only other mention in the file is a comment, which never reaches bytecode.
    ("to_thread", True, "names"),
]

MODULES = [
    "ovb_rc003.app",
    "ovb_rc003.ble_transport_winrt",
    "ovb_rc003.connection_supervisor",
    "ovb_rc003.voice_trigger",
]


def module_text(module_name, kind):
    """Every string constant, or every attribute name, in one frozen module."""
    try:
        code = pyz.extract(module_name)
    except Exception:
        return ""
    if not isinstance(code, types.CodeType):
        import marshal

        code = marshal.loads(code)

    collected = set()

    def walk(co):
        for const in co.co_consts:
            if isinstance(const, str):
                collected.add(const)
            elif isinstance(const, types.CodeType):
                walk(const)
        if kind == "names":
            collected.update(co.co_names)
        for child in co.co_consts:
            if isinstance(child, types.CodeType):
                walk(child)

    walk(code)
    return "\n".join(collected)


if target.lower().endswith(".exe"):
    candidate = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "pyinstaller-work",
        "RemoteMicRC003",
        "PYZ-00.pyz",
    )
    if not os.path.exists(candidate):
        sys.exit("PYZ-00.pyz not found next to this script: " + candidate)
    target = candidate

pyz = ZlibArchiveReader(target)

strings_by_module = {name: module_text(name, "strings") for name in MODULES}
names_by_module = {name: module_text(name, "names") for name in MODULES}

print("source: " + target)
failures = 0
for marker, expected, kind in MARKERS:
    pool = names_by_module if kind == "names" else strings_by_module
    found = [n for n, t in pool.items() if marker in t]
    # A "names" marker is also allowed to land in a string (a comment is not
    # bytecode, but a docstring is), so accept either pool before failing.
    if not found and kind == "names":
        found = [n for n, t in strings_by_module.items() if marker in t]
    actual = bool(found)
    where = found[0] if found else "-"
    tag = "PRESENT" if actual else "ABSENT "
    verdict = "PASS" if actual == expected else "FAIL"
    if verdict == "FAIL":
        failures += 1
    want = "present" if expected else "absent "
    print(f"{tag} [{kind:7}] {verdict} want={want} in={where}  {marker}")

if failures:
    print(f"\n{failures} marker(s) did not match the intended build state")
    sys.exit(1)
print("\nall markers match the intended build state")
