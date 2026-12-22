"""Agreement between two hypnograms: raw agreement, Cohen's kappa, per-stage precision, recall
and F1, the confusion matrix, a check for a shifted file and where the disagreements sit.

Stages are coded ``0=W 1=N1 2=N2 3=N3 4=R``. Any negative code means unscored; an epoch
unscored on either side is left out of every number.
"""

from __future__ import annotations

from typing import Any

import numpy as np

STAGES = ("W", "N1", "N2", "N3", "R")
UNSCORED = -1
#: Largest shift tried by :func:`alignment`, in epochs either way.
MAX_SHIFT_EPOCHS = 20
#: Compared epochs every shift must leave (two hours of 30 s epochs). In a shorter recording two
#: unrelated files can agree by chance at one of the shifts.
MIN_ALIGNMENT_EPOCHS = 240
#: Kappa a shift must gain over no shift before the files are called shifted.
SHIFT_KAPPA_GAIN = 0.05
#: Kappa the best shift must reach. Two unrelated nights also gain a little from the best of 40
#: shifts, but seldom reach this when the files cover the night only.
SHIFT_MIN_KAPPA = 0.4
#: Stage changes each file needs. With one or two, a scorer who moved a single boundary looks
#: the same as a shifted file.
SHIFT_MIN_STAGE_CHANGES = 5


def confusion_matrix(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """``C[i, j]`` = number of epochs where ``a`` says stage ``i`` and ``b`` says stage ``j``.

    ``a`` and ``b`` must have the same length; epochs negative on either side are dropped.
    """
    a = np.asarray(a, dtype=int)
    b = np.asarray(b, dtype=int)
    if a.shape != b.shape:
        raise ValueError(f"length mismatch: {a.size} and {b.size} epochs")
    keep = (a >= 0) & (b >= 0)
    a, b = a[keep], b[keep]
    if a.size and (a.max() >= len(STAGES) or b.max() >= len(STAGES)):
        raise ValueError("stage codes must be 0 to 4, or negative for unscored")
    m = np.zeros((len(STAGES), len(STAGES)), dtype=int)
    np.add.at(m, (a, b), 1)
    return m


def kappa_from_confusion(m: np.ndarray) -> float | None:
    """Cohen's kappa from a confusion matrix. ``None`` when undefined (no epochs, or chance
    agreement is 1 because both sides use one and the same single stage)."""
    m = np.asarray(m, dtype=float)
    n = m.sum()
    if n == 0:
        return None
    p_o = np.trace(m) / n
    p_e = float((m.sum(axis=1) * m.sum(axis=0)).sum()) / (n * n)
    if np.isclose(p_e, 1.0):
        return None
    return float((p_o - p_e) / (1.0 - p_e))


def agreement_from_confusion(m: np.ndarray) -> float | None:
    """Share of compared epochs where both sides agree; ``None`` with no epochs."""
    n = int(np.asarray(m).sum())
    return float(np.trace(m)) / n if n else None


def per_stage_from_confusion(m: np.ndarray) -> dict[str, dict[str, Any]]:
    """Per stage, with ``a`` as the reference: precision, recall, F1 and the counts behind them.

    A rate whose denominator is zero is ``None`` (undefined), not 0.
    """
    m = np.asarray(m, dtype=int)
    out: dict[str, dict[str, Any]] = {}
    for i, name in enumerate(STAGES):
        tp = int(m[i, i])
        support = int(m[i, :].sum())
        predicted = int(m[:, i].sum())
        fn, fp = support - tp, predicted - tp
        denom = 2 * tp + fp + fn
        out[name] = {
            "precision": tp / predicted if predicted else None,
            "recall": tp / support if support else None,
            "f1": 2 * tp / denom if denom else None,
            "epochsA": support,
            "epochsB": predicted,
            "agreed": tp,
        }
    return out


def compare(a: np.ndarray, b: np.ndarray) -> dict[str, Any]:
    """All agreement numbers for two equal-length hypnograms (codes as in this module)."""
    a = np.asarray(a, dtype=int)
    b = np.asarray(b, dtype=int)
    m = confusion_matrix(a, b)
    n = int(m.sum())
    return {
        "epochsCompared": n,
        "agreement": agreement_from_confusion(m),
        "kappa": kappa_from_confusion(m),
        "perStage": per_stage_from_confusion(m),
        "confusion": m,
    }


def _shifted(a: np.ndarray, b: np.ndarray, shift: int) -> tuple[np.ndarray, np.ndarray]:
    """The overlapping parts of ``a`` and ``b`` when ``b[i + shift]`` is paired with ``a[i]``."""
    if shift >= 0:
        return a[: a.size - shift], b[shift:]
    return a[-shift:], b[: b.size + shift]


def alignment(a: np.ndarray, b: np.ndarray) -> dict[str, Any]:
    """Whether moving ``b`` by whole epochs would agree with ``a`` better.

    Kappa is computed at every shift up to :data:`MAX_SHIFT_EPOCHS` either way. A positive
    ``bestShiftEpochs`` means ``b`` runs late: its epoch ``i + shift`` fits ``a``'s epoch ``i``.
    The files are called shifted only when the best shift gains :data:`SHIFT_KAPPA_GAIN`
    and reaches :data:`SHIFT_MIN_KAPPA`, which two unrelated nights seldom do.
    ``None`` values mean too few epochs are scored in both files, or kappa is undefined.
    ``likelyShifted`` alone is ``None`` with fewer than :data:`SHIFT_MIN_STAGE_CHANGES` changes.
    """
    a = np.asarray(a, dtype=int)
    b = np.asarray(b, dtype=int)
    out: dict[str, Any] = {
        "searchedEpochs": MAX_SHIFT_EPOCHS,
        "bestShiftEpochs": None,
        "kappaAtBestShift": None,
        "likelyShifted": None,
    }
    as_given = confusion_matrix(a, b)
    here = kappa_from_confusion(as_given)
    if here is None or int(as_given.sum()) < MIN_ALIGNMENT_EPOCHS:
        return out
    best, best_kappa = 0, here
    for size in range(1, MAX_SHIFT_EPOCHS + 1):
        for shift in (size, -size):
            if a.size - size < MIN_ALIGNMENT_EPOCHS:
                return out
            m = confusion_matrix(*_shifted(a, b, shift))
            k = kappa_from_confusion(m)
            if int(m.sum()) < MIN_ALIGNMENT_EPOCHS:
                return out
            if k is not None and k > best_kappa:
                best, best_kappa = shift, k
    out["bestShiftEpochs"] = best
    out["kappaAtBestShift"] = best_kappa
    # Changes that count are those the comparison sees: where both files are scored.
    both = (a >= 0) & (b >= 0)
    if min(stage_changes(np.where(both, x, UNSCORED)) for x in (a, b)) < SHIFT_MIN_STAGE_CHANGES:
        return out
    out["likelyShifted"] = (
        best != 0 and best_kappa >= SHIFT_MIN_KAPPA and best_kappa - here >= SHIFT_KAPPA_GAIN
    )
    return out


def _changes(x: np.ndarray) -> np.ndarray:
    """``True`` at ``i`` when epochs ``i`` and ``i + 1`` are both scored and differ."""
    return (x[:-1] >= 0) & (x[1:] >= 0) & (x[:-1] != x[1:])


def disagreements(a: np.ndarray, b: np.ndarray) -> dict[str, Any]:
    """How many disagreements sit at a stage change of ``a``, next to how many of all compared
    epochs do. An epoch is at a stage change when ``a`` changes stage just before or after it."""
    a = np.asarray(a, dtype=int)
    b = np.asarray(b, dtype=int)
    change = _changes(a)
    at = np.zeros(a.size, dtype=bool)
    at[:-1] |= change
    at[1:] |= change
    keep = (a >= 0) & (b >= 0)
    differ = keep & (a != b)
    n, n_differ = int(keep.sum()), int(differ.sum())
    n_at, n_differ_at = int((keep & at).sum()), int((differ & at).sum())
    return {
        "epochs": n_differ,
        "atStageChange": n_differ_at,
        "atStageChangeShare": n_differ_at / n_differ if n_differ else None,
        "allEpochsAtStageChange": n_at,
        "allEpochsAtStageChangeShare": n_at / n if n else None,
    }


def stage_changes(x: np.ndarray) -> int:
    """Number of stage changes between neighbouring scored epochs."""
    return int(_changes(np.asarray(x, dtype=int)).sum())
