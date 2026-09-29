"""Measure ``PcmStats.add`` against real-shaped frames.

Frame shape: ``DEFAULT_FRAME_SIZE`` = 120 int16 samples at 16 kHz, so the bridge
calls ``add`` about 16000/120 = 133.3 times per second of voice audio.

Run from the rc003 app root (the directory containing ``src/``):
    python scripts/bench_pcmstats.py

Per-pass attribution is the point: the proposal lists "7 passes plus a per-sample
Python loop" and does not say which is expensive. Measure, then target.
"""

from __future__ import annotations

import random
import sys
import timeit
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from ovb_rc003.atvv_session import PcmStats  # noqa: E402

FRAME = 120
RATE = 16000
FRAMES_PER_SEC = RATE / FRAME


def synth(n: int, seed: int = 1) -> list[int]:
    """Speech-shaped int16: mostly small, rare peaks, rare clipping."""
    r = random.Random(seed)
    out = []
    for _ in range(n):
        v = int(r.gauss(0, 900))
        if r.random() < 0.001:
            v = r.choice([-32768, 32767, -32760, 32760])
        out.append(max(-32768, min(32767, v)))
    return out


def best(fn, number: int, repeat: int = 5) -> float:
    return min(timeit.repeat(fn, number=number, repeat=repeat)) / number


def main() -> int:
    frame = synth(FRAME)

    def whole() -> None:
        s = PcmStats()
        for _ in range(1334):
            s.add(frame)

    per_frame = best(whole, 4) / 1334
    print("=== add() end to end ===")
    print(f"  per 120-sample frame : {per_frame * 1e6:7.2f} us")
    print(
        f"  per second of voice  : {per_frame * FRAMES_PER_SEC * 1000:7.3f} ms"
        f"  ({FRAMES_PER_SEC:.1f} frames/s)"
    )
    print()

    print("=== per-pass attribution, one frame (120 samples) ===")
    passes = [
        ("max(abs(x) for x)        ", "max(abs(sample) for sample in samples)"),
        ("sum(x*x for x)           ", "sum(sample * sample for sample in samples)"),
        ("sum(abs(x) for x)        ", "sum(abs(sample) for sample in samples)"),
        ("sum(samples)             ", "sum(samples)"),
        ("sum(abs(x)>=32760 for x) ", "sum(abs(sample) >= 32760 for sample in samples)"),
        ("min(samples)             ", "min(samples)"),
        ("max(samples)             ", "max(samples)"),
    ]
    total = 0.0
    for label, stmt in passes:
        t = timeit.Timer(stmt, globals={"samples": frame})
        us = best(t.timeit, 300, 3) * 1e6
        total += us
        print(f"  {label}: {us:8.2f} us")
    print(f"  {'7-pass SUM':<26}: {total:8.2f} us")

    # The zero-crossing scan is a hand-written loop, so time it the same way.
    def zc(samples: list[int]) -> int:
        n = 0
        prev: int | None = None
        for sample in samples:
            if prev is not None and ((prev < 0 <= sample) or (prev > 0 >= sample)):
                n += 1
            prev = sample
        return n

    t = timeit.Timer("zc(samples)", globals={"zc": zc, "samples": frame})
    zc_us = best(t.timeit, 300, 3) * 1e6
    print(f"  {'zero_crossings loop':<26}: {zc_us:8.2f} us")
    print(f"  {'8 passes total':<26}: {total + zc_us:8.2f} us")
    print(f"  {'measured add() overall':<26}: {per_frame * 1e6:8.2f} us")
    print()

    print("=== scaling with frame size (is it per-sample?) ===")
    for n in (120, 240, 480):
        f = synth(n)

        def go(_f=f) -> None:
            s = PcmStats()
            s.add(_f)

        us = best(go, 300, 3) * 1e6
        print(f"  {n:4d} samples: {us:8.2f} us  ({us / n:6.3f} us/sample)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
