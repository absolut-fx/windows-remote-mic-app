"""Definitively check whether a string is inside a frozen PyInstaller PYZ.

PyInstaller compresses module bytecode, so a raw byte-grep of the exe proves
nothing. This opens the PYZ, pulls out ovb_rc003.app, walks its code objects
for string constants, and reports which markers are present.

Usage: verify_frozen_contains.py <path-to-PYZ-or-exe>
An .exe argument is resolved to the PYZ-00.pyz build artifact next to this
script, which is what PyInstaller used to produce it.
"""
import os
import sys
import types
from PyInstaller.archive.readers import ZlibArchiveReader

target = sys.argv[1]
MARKERS = [
    # e6ef4ba — CCCD notification-subscribe retry (last cold-start step)
    "subscribe retry: CCCD write failed",
    "CCCD write succeeded on attempt",
    # 5ec443c — characteristic cache fallback
    "characteristic step fallback: recovered",
    "from the cached GATT table",
    # f0c1e44 — HID enumeration retry
    "RC003 HID device appeared; buttons recovered",
    "RC003 HID device still absent after",
    "no RC003 HID device path found; buttons unavailable",
]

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


def module_strings(module_name):
    """Every string constant in one frozen module, or '' if it is not bundled."""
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

    walk(code)
    return "\n".join(collected)


# A marker can live in any module - the HID retry is in app.py, the cold-start
# characteristic fallback is in ble_transport_winrt.py. Searching one module
# and reporting the rest as ABSENT is how this tool produced a false negative.
MODULES = [
    "ovb_rc003.app",
    "ovb_rc003.ble_transport_winrt",
    "ovb_rc003.connection_supervisor",
    "ovb_rc003.voice_trigger",
]

text_by_module = {name: module_strings(name) for name in MODULES}
haystack = "\n".join(text_by_module.values())

print("source: " + target)
for marker in MARKERS:
    if marker in haystack:
        where = next(n for n, t in text_by_module.items() if marker in t)
        print(f"PRESENT  [{where}] {marker}")
    else:
        print("ABSENT   " + marker)
