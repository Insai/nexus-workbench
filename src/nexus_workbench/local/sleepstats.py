"""Sleep statistics from one hypnogram: times, latencies and continuity, in minutes.

Numbers only, no files. Every latency and period is counted in whole epochs. Definitions that
differ between tools are returned separately rather than picked silently: wake inside the sleep
period and wake after the final awakening are two numbers.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from .staging import STAGES

WAKE = STAGES.index("W")
REM = STAGES.index("R")
#: Sleep stages in the order reported.
SLEEP_STAGES = tuple(s for s in STAGES if s != "W")


def _runs(mask: np.ndarray) -> int:
    """How many unbroken runs of True there are."""
    m = np.asarray(mask, dtype=bool)
    return int(m[:1].sum() + (m[1:] & ~m[:-1]).sum())


def sleep_statistics(stages: np.ndarray, epoch_sec: float) -> dict[str, Any]:
    """Statistics of ``stages``, which must already run from lights off to lights on.

    ``None`` stands for a number that does not exist, such as a latency to a stage that never
    came. Unscored epochs count in the time in bed and nowhere else.
    """
    x = np.asarray(stages, dtype=int)
    asleep = (x >= 0) & (x != WAKE)
    at = np.flatnonzero(asleep)

    def minutes(n: float) -> float:
        return float(n) * epoch_sec / 60

    def first(code: int) -> int | None:
        hits = np.flatnonzero(x == code)
        return int(hits[0]) if hits.size else None

    tib, tst = minutes(x.size), minutes(at.size)
    onset = int(at[0]) if at.size else None
    last = int(at[-1]) if at.size else None
    period = x[onset : last + 1] if onset is not None and last is not None else x[:0]
    spt = minutes(period.size)
    rem = first(REM)
    changed = (period[1:] != period[:-1]) & (period[1:] >= 0) & (period[:-1] >= 0)
    shifts = int(changed.sum())
    return {
        "timeInBedMin": tib,
        "sleepPeriodMin": spt,
        "totalSleepMin": tst,
        "sleepEfficiencyPct": 100 * tst / tib if tib else None,
        "sleepMaintenancePct": 100 * tst / spt if spt else None,
        "sleepOnsetLatencyMin": None if onset is None else minutes(onset),
        "remLatencyMin": None if onset is None or rem is None else minutes(rem - onset),
        "wasoMin": None if onset is None else minutes(int((period == WAKE).sum())),
        "wakeAfterFinalAwakeningMin": (
            None if last is None else minutes(int((x[last + 1 :] == WAKE).sum()))
        ),
        "awakenings": _runs(period == WAKE),
        "stageShifts": shifts,
        "stageShiftsPerSleepHour": 60 * shifts / tst if tst else None,
        "stages": {
            name: {
                "minutes": minutes(int((x == code).sum())),
                "pctOfSleep": 100 * float((x == code).sum()) / at.size if at.size else None,
                "latencyMin": None if (f := first(code)) is None else minutes(f),
            }
            for code, name in enumerate(STAGES)
            if name in SLEEP_STAGES
        },
        "unscored": {
            "totalMin": minutes(int((x < 0).sum())),
            "beforeOnsetMin": minutes(int((x[:onset] < 0).sum())),
            "inSleepPeriodMin": minutes(int((period < 0).sum())),
        },
    }
