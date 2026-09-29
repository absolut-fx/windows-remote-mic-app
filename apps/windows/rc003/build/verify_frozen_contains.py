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
code = pyz.extract("ovb_rc003.app")

if not isinstance(code, types.CodeType):
    import marshal

    code = marshal.loads(code)

strings = set()


def walk(co):
    for const in co.co_consts:
        if isinstance(const, str):
            strings.add(const)
        elif isinstance(const, types.CodeType):
            walk(const)


walk(code)

# Substring, not equality: adjacent string literals are concatenated by the
# compiler, so "no RC003 HID device path found; buttons unavailable" only ever
# appears as part of the longer "... until it appears (retrying)" constant.
all_text = "\n".join(strings)

print("source: " + target)
for marker in MARKERS:
    print(("PRESENT " if marker in all_text else "ABSENT  ") + marker)
