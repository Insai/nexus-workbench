"""Clean stretches of one sleep stage (INS-4652).

Built from what ``get_stages`` and ``get_quality`` already return: no other server call.
A stretch is a run of consecutive epochs that all carry the stage asked for and, unless
``quality="any"``, a per-epoch quality grade at least as good as asked. One epoch that
breaks either rule ends the run: there is no bridging over a single bad or other-stage
epoch. Stages are per epoch, so a stir shorter than an epoch shows only if it changed that
epoch's stage or grade.
"""

from __future__ import annotations

import math
import re
from typing import Any

from .bridge import BridgeError, checked_codes
from .install import UPGRADE

STAGES = ("W", "N1", "N2", "N3", "R")
#: The quality letters (``get_quality`` ``perEpoch``) each threshold accepts. ``any``: no
#: quality rule.
ACCEPTS: dict[str, frozenset[str] | None] = {
    "good": frozenset("g"),
    "marginal": frozenset("gm"),
    "any": None,
}
DEFAULT_MIN_MINUTES = 10.0
DEFAULT_MAX_COUNT = 10
_GRADES = re.compile(r"^[gmb?]*$")


def find_runs(
    codes: list[str],
    stage: str,
    grades: str = "",
    accepts: frozenset[str] | None = None,
    breaks: frozenset[int] = frozenset(),
) -> list[tuple[int, int]]:
    """Every maximal run ``(start, end)`` (0-based, both inclusive) of epochs whose code is
    ``stage``, whose grade is in ``accepts`` (``None``: any grade) and which are not in
    ``breaks``. An epoch past the end of ``grades`` counts as not graded (``?``)."""
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for i, code in enumerate(codes):
        grade = grades[i] if i < len(grades) else "?"
        ok = code == stage and i not in breaks and (accepts is None or grade in accepts)
        if ok and start is None:
            start = i
        elif not ok and start is not None:
            runs.append((start, i - 1))
            start = None
    if start is not None:
        runs.append((start, len(codes) - 1))
    return runs


def min_epochs_for(min_minutes: float, epoch_sec: float) -> int:
    """The fewest whole epochs that last at least ``min_minutes`` (never fewer than 1)."""
    return max(1, math.ceil(round(min_minutes * 60 / epoch_sec, 9)))


def elapsed(seconds: float) -> str:
    """``H:MM:SS`` from the recording start."""
    total = int(round(seconds))
    return f"{total // 3600}:{total % 3600 // 60:02d}:{total % 60:02d}"


def _quality_summary(grades: str, start: int, end: int) -> dict[str, int]:
    part = [grades[i] if i < len(grades) else "?" for i in range(start, end + 1)]
    return {
        "good": part.count("g"),
        "marginal": part.count("m"),
        "bad": part.count("b"),
        "notGraded": part.count("?"),
    }


def _grades(quality: Any, epoch: float, n_epochs: int) -> str | None:
    """The per-epoch grade letters, or ``None`` when the recording was never graded.

    ``epoch`` and ``n_epochs`` are the stages' epoch length and count. Fewer letters than
    epochs is allowed (the rest count as not graded); more is refused.
    """
    if not isinstance(quality, dict) or not quality.get("available"):
        return None
    letters = quality.get("perEpoch")
    if letters is None:
        return None
    if not isinstance(letters, str) or not _GRADES.match(letters):
        raise BridgeError(
            "The workspace sent per-epoch quality this version does not understand. "
            f"Update with `{UPGRADE}`, then try again.",
            code="unexpected_response",
        )
    q_epoch = quality.get("epochSec")
    if isinstance(q_epoch, (int, float)) and not isinstance(q_epoch, bool) and q_epoch != epoch:
        raise BridgeError(
            f"The stages use {epoch:g} s epochs but the quality grades use {q_epoch:g} s, "
            "so they cannot be matched epoch by epoch.",
            code="unexpected_response",
        )
    if len(letters) > n_epochs:
        raise BridgeError(
            f"The workspace sent quality grades for {len(letters)} epochs but stages for "
            f"{n_epochs}, so they cannot be matched epoch by epoch.",
            code="unexpected_response",
        )
    return letters


def find(
    stages: Any,
    quality: Any,
    *,
    stage: str,
    min_minutes: float | None = None,
    min_epochs: int | None = None,
    max_count: int = DEFAULT_MAX_COUNT,
    threshold: str = "good",
) -> dict[str, Any]:
    """The result of ``find_stretches`` from a ``get_stages`` result and a ``get_quality``
    result (``None`` when it was not read).

    Hidden stages give ``{"source": ..., "hidden": "blind"}`` and nothing else: nothing is
    computed from quality alone. Raises :class:`BridgeError` on a reply this version does
    not understand.
    """
    if stage not in STAGES:
        raise BridgeError(f"stage must be one of {', '.join(STAGES)}.")
    if threshold not in ACCEPTS:
        raise BridgeError("quality must be good, marginal or any.")
    if not isinstance(stages, dict):
        raise BridgeError("No stages came back.", code="unexpected_response")
    source = stages.get("source", "machine")
    if stages.get("hidden"):
        return {"source": source, "hidden": "blind"}
    if not stages.get("available") or "stages" not in stages:
        reason = (
            "You have not scored this recording yet."
            if source == "mine"
            else "This recording has no machine staging yet."
        )
        return {"source": source, "available": False, "reason": reason}

    codes = checked_codes(stages)
    epoch = stages.get("epochSec", 30)
    if not isinstance(epoch, (int, float)) or isinstance(epoch, bool) or epoch <= 0:
        epoch = 30
    epoch = float(epoch)
    if min_epochs is not None:
        need = max(1, min_epochs)
    else:
        need = min_epochs_for(DEFAULT_MIN_MINUTES if min_minutes is None else min_minutes, epoch)

    grades = _grades(quality, epoch, len(codes))
    accepts = ACCEPTS[threshold]
    out: dict[str, Any] = {
        "source": source,
        "available": True,
        "stage": stage,
        "quality": threshold,
        "qualityAvailable": grades is not None,
        "epochSec": epoch,
        "nEpochs": len(codes),
        "minEpochs": need,
        "minMinutes": round(need * epoch / 60, 2),
    }
    if grades is None and accepts is not None:
        out.update(
            found=0,
            stretches=[],
            truncated=False,
            longestEpochs=0,
            reason=(
                "This recording's signal quality was never graded, so no stretch can be "
                "called clean. Pass quality=any to find stretches by stage alone."
            ),
        )
        return out

    breaks: frozenset[int] = frozenset()
    if source == "mine":
        flagged = stages.get("noSignal") or []
        breaks = frozenset(i for i in flagged if isinstance(i, int) and not isinstance(i, bool))
    runs = find_runs(codes, stage, grades or "", accepts, breaks)
    longest = max((end - start + 1 for start, end in runs), default=0)
    qualifying = [(s, e) for s, e in runs if e - s + 1 >= need]
    qualifying.sort(key=lambda r: (-(r[1] - r[0] + 1), r[0]))
    shown = qualifying[:max_count]
    rows = []
    for start, end in shown:
        n = end - start + 1
        row: dict[str, Any] = {
            "startEpoch": start,
            "endEpoch": end,
            "epochs": n,
            "minutes": round(n * epoch / 60, 2),
            "startSec": start * epoch,
            "endSec": (end + 1) * epoch,
            "startElapsed": elapsed(start * epoch),
            "endElapsed": elapsed((end + 1) * epoch),
        }
        if grades is not None:
            row["qualitySummary"] = _quality_summary(grades, start, end)
        rows.append(row)
    out.update(
        found=len(qualifying),
        stretches=rows,
        truncated=len(qualifying) > len(shown),
        longestEpochs=longest,
    )
    if not qualifying:
        what = {
            "good": " with good signal on every epoch",
            "marginal": " with good or marginal signal on every epoch",
            "any": "",
        }[threshold]
        if not codes:
            out["reason"] = "The night has no epochs."
        elif longest == 0:
            out["reason"] = f"No epoch is {stage}{what}."
        else:
            out["reason"] = (
                f"No run of {stage}{what} lasts {need} epochs; the longest lasts {longest}."
            )
    return out
