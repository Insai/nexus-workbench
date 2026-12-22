from __future__ import annotations

import numpy as np
import pytest

from nexus_workbench.local import staging as st

W, N1, N2, N3, R = range(5)


def test_perfect_agreement() -> None:
    a = np.array([W, N1, N2, N3, R, N2, N2, N3])
    r = st.compare(a, a.copy())
    assert r["epochsCompared"] == 8
    assert r["agreement"] == 1.0 and r["kappa"] == 1.0
    assert all(v["f1"] == 1.0 for v in r["perStage"].values())


def test_unscored_epochs_are_dropped_on_either_side() -> None:
    a = np.array([W, N1, N2, -1, R])
    b = np.array([W, N1, N2, N3, -1])
    r = st.compare(a, b)
    assert r["epochsCompared"] == 3 and r["agreement"] == 1.0


def test_confusion_orientation_rows_a_columns_b() -> None:
    m = st.confusion_matrix(np.array([N2, N2, N2]), np.array([N2, N1, N2]))
    assert m[N2, N2] == 2 and m[N2, N1] == 1 and m.sum() == 3


def test_hand_computed_kappa() -> None:
    # a = W W N2 N2, b = W N2 N2 N2. Observed agreement 3/4. Row totals (a): W 2, N2 2;
    # column totals (b): W 1, N2 3. Chance agreement (2*1 + 2*3) / 16 = 0.5.
    # kappa = (0.75 - 0.5) / (1 - 0.5) = 0.5.
    r = st.compare(np.array([W, W, N2, N2]), np.array([W, N2, N2, N2]))
    assert r["agreement"] == 0.75
    assert r["kappa"] == pytest.approx(0.5)
    # W: tp 1, fn 1, fp 0 -> precision 1, recall 1/2, F1 2/3.
    # N2: tp 2, fn 0, fp 1 -> precision 2/3, recall 1, F1 4/5.
    w, n2 = r["perStage"]["W"], r["perStage"]["N2"]
    assert (w["precision"], w["recall"]) == (1.0, 0.5) and w["f1"] == pytest.approx(2 / 3)
    assert n2["precision"] == pytest.approx(2 / 3) and n2["f1"] == pytest.approx(4 / 5)
    # A stage absent from both sides has no defined rate.
    assert r["perStage"]["R"] == {
        "precision": None,
        "recall": None,
        "f1": None,
        "epochsA": 0,
        "epochsB": 0,
        "agreed": 0,
    }


def test_per_stage_f1_known_case() -> None:
    # 2 true W (1 agreed, 1 called N1); 2 true N1 both agreed. W F1 2/3, N1 F1 4/5.
    r = st.compare(np.array([W, W, N1, N1]), np.array([W, N1, N1, N1]))
    assert r["perStage"]["W"]["f1"] == pytest.approx(2 / 3)
    assert r["perStage"]["N1"]["f1"] == pytest.approx(4 / 5)


def test_kappa_never_exceeds_agreement_and_is_near_zero_for_independent_scorers() -> None:
    rng = np.random.default_rng(0)
    for _ in range(20):
        a = rng.integers(0, 5, size=200)
        b = a.copy()
        flip = rng.random(200) < 0.4
        b[flip] = rng.integers(0, 5, size=int(flip.sum()))
        r = st.compare(a, b)
        assert r["kappa"] <= r["agreement"] + 1e-9
    rng = np.random.default_rng(42)
    r = st.compare(rng.integers(0, 5, 5000), rng.integers(0, 5, 5000))
    assert abs(r["kappa"]) < 0.05


def test_edge_cases() -> None:
    empty = st.compare(np.array([], int), np.array([], int))
    assert empty["epochsCompared"] == 0 and empty["kappa"] is None and empty["agreement"] is None
    one = st.compare(np.full(10, N2), np.full(10, N2))
    assert one["agreement"] == 1.0 and one["kappa"] is None  # chance agreement is 1
    none = st.compare(np.full(10, N2), np.full(10, R))
    assert none["agreement"] == 0.0 and none["kappa"] == 0.0
    assert none["perStage"]["N2"]["f1"] == 0.0
    with pytest.raises(ValueError):
        st.compare(np.zeros(3, int), np.zeros(4, int))


def _night(seed: int = 0) -> np.ndarray:
    """Bouts of 3 to 25 epochs, as a night has."""
    rng = np.random.default_rng(seed)
    out: list[int] = []
    while len(out) < 600:
        out += [int(rng.integers(0, 5))] * int(rng.integers(3, 26))
    return np.array(out[:600])


@pytest.mark.parametrize("late", [-7, -1, 2, 20])
def test_alignment_finds_a_shifted_file(late: int) -> None:
    a = _night()
    b = np.full(a.size, -1)
    if late > 0:
        b[late:] = a[:-late]
    else:
        b[:late] = a[-late:]
    r = st.alignment(a, b)
    assert r["bestShiftEpochs"] == late and r["kappaAtBestShift"] == pytest.approx(1.0)
    assert r["likelyShifted"] is True


def test_alignment_leaves_ordinary_disagreement_alone() -> None:
    a = _night()
    assert st.alignment(a, a)["likelyShifted"] is False
    b = a.copy()
    rng = np.random.default_rng(1)
    b[rng.choice(a.size, 120, replace=False)] = 1
    r = st.alignment(a, b)
    assert r["bestShiftEpochs"] == 0 and r["likelyShifted"] is False


def test_alignment_does_not_judge_a_short_or_undefined_night() -> None:
    a = _night()[:250]
    assert st.alignment(a, a)["likelyShifted"] is None
    same = np.full(600, 2)
    assert st.alignment(same, same)["bestShiftEpochs"] is None  # kappa is undefined


def test_disagreements_at_stage_changes_by_hand() -> None:
    #             change here v        v and here
    a = np.array([W, W, W, W, N2, N2, N2, N2, -1, R])
    b = np.array([W, W, W, N2, N2, N1, N2, N2, R, R])
    r = st.disagreements(a, b)
    assert (r["epochs"], r["atStageChange"], r["allEpochsAtStageChange"]) == (2, 1, 2)
    assert r["atStageChangeShare"] == 0.5
    assert r["allEpochsAtStageChangeShare"] == pytest.approx(2 / 9)
    assert st.stage_changes(a) == 1  # an unscored gap is not a change
    assert st.disagreements(a, a)["atStageChangeShare"] is None


def test_alignment_does_not_call_two_unrelated_nights_shifted() -> None:
    """The best of 40 shifts gains a little by chance, which is not a shifted copy."""
    gained = 0
    for seed in range(30):
        r = st.alignment(_night(seed), _night(seed + 1000))
        gained += r["bestShiftEpochs"] != 0
        assert r["likelyShifted"] is False
    assert gained > 15  # so the kappa floor is what decides


def test_alignment_still_finds_a_shift_between_scorers_who_agree_moderately() -> None:
    a = _night()
    rng = np.random.default_rng(3)
    noisy = np.where(rng.random(a.size) < 0.35, rng.integers(0, 5, a.size), a)
    b = np.full(a.size, -1)
    b[10:] = noisy[:-10]
    r = st.alignment(a, b)
    assert r["bestShiftEpochs"] == 10 and r["likelyShifted"] is True


def test_one_moved_boundary_is_not_called_a_shift() -> None:
    a = np.array([W] * 150 + [N2] * 150)
    b = np.array([W] * 165 + [N2] * 135)
    r = st.alignment(a, b)
    assert r["bestShiftEpochs"] == 15 and r["likelyShifted"] is None


def test_alignment_judges_only_what_both_files_scored() -> None:
    a = _night()
    b = np.full(a.size, -1)
    b[:200] = a[:200]  # under two hours in common
    assert st.alignment(a, b)["bestShiftEpochs"] is None
    # Many changes in each file, but hardly any where both are scored.
    a = np.concatenate([np.tile([W, N1], 30), np.full(150, W), np.full(150, N2), np.full(60, -1)])
    b = np.concatenate([np.full(60, -1), np.full(165, W), np.full(135, N2), np.tile([W, N1], 30)])
    assert min(st.stage_changes(a), st.stage_changes(b)) > 5
    assert st.alignment(a, b)["likelyShifted"] is None
