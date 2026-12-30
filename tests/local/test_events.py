from __future__ import annotations

import random
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pytest

from nexus_workbench.local import api
from nexus_workbench.local.events import (
    Event,
    MatchTooLong,
    _overlaps,
    _RefIndex,
    as_events,
    by_stage,
    match_events,
    score_events,
    shuffled_null,
    timing,
)

#: Positions examined per event that count as "close to linear". All pairs would be thousands.
WORK_PER_EVENT = 5
#: Documented limit for all shuffles together.
SHUFFLE_WORK = 10_000_000


def test_overlap_matching_with_a_tolerance() -> None:
    cand = [(10, 3), (30, 3), (100, 2)]
    ref = [(11, 2), (31, 4)]
    mr = match_events(cand, ref, tolerance_sec=3.0)
    assert mr.pairs == [(0, 0), (1, 1)]
    assert mr.extra == [2] and mr.missed == []


def test_identical_events_match_when_duration_equals_min_overlap() -> None:
    """Overlap is measured in floating point, so end minus onset can come out a hair below
    the duration; an event must still match an identical copy of itself."""
    rng = random.Random(0)  # noqa: S311 (test data, not security)
    for duration in (0.3, 1.1):
        events = [(round(rng.uniform(0, 28790), 2), duration) for _ in range(2153)]
        s = score_events(events, events, min_overlap_sec=duration)
        assert s.matched == 2153 and s.missed == 0 and s.extra == 0


@pytest.mark.parametrize("first_onset", [0.0, 28_000.0, 1_700_000_000.0])
@pytest.mark.parametrize("computed", [False, True])
def test_a_list_matches_itself_at_every_min_overlap_up_to_its_shortest_event(
    computed: bool, first_onset: float
) -> None:
    """Durations as typed, and as a file with onset and end gives them (end minus onset). The
    last start is a time in seconds since 1970, where float rounding is far coarser."""
    rng = random.Random(1)  # noqa: S311 (test data, not security)
    for tenths in range(1, 31):
        shortest = tenths / 10
        events = []
        for k in range(200):
            onset = round(first_onset + 10 * k + rng.uniform(0, 5), 2)
            duration = shortest if k % 2 else round(shortest + rng.uniform(0, 1), 2)
            if computed:
                duration = round(onset + duration, 2) - onset
            events.append((onset, duration))
        for min_overlap in (shortest, shortest / 2, 0.0):
            assert score_events(events, events, min_overlap_sec=min_overlap).f1 == 1.0


def test_events_clearly_shorter_than_min_overlap_still_do_not_match() -> None:
    for onset in (0.0, 28_000.0, 1_700_000_000.0):
        short, long = [(onset, 0.299)], [(onset - 1, 3.0)]
        assert match_events(short, short, min_overlap_sec=0.3).pairs == []
        assert match_events(short, long, min_overlap_sec=0.3).pairs == []
        assert match_events(long, short, min_overlap_sec=0.3).pairs == []


def test_compare_events_scores_a_file_of_onsets_and_ends_against_itself(tmp_path: Path) -> None:
    path = tmp_path / "events.csv"
    rows = [f"{3 * k + k / 100:.2f},{3 * k + k / 100 + 0.7:.2f}" for k in range(200)]
    path.write_text("\n".join(["onset,end", *rows]) + "\n")
    result = api.compare_events(str(path), str(path), min_overlap=0.7, n_shuffles=0)
    assert result["f1"] == 1.0


def test_scores_hand_computed() -> None:
    # 2 of 3 candidates match, both references found: precision 2/3, recall 1,
    # F1 = 2 * (2/3) * 1 / (2/3 + 1) = 0.8, one extra in 8 h = 0.125 per hour.
    s = score_events([(10, 3), (30, 3), (100, 2)], [(11, 2), (31, 4)], 8.0, tolerance_sec=3.0)
    assert (s.matched, s.missed, s.extra) == (2, 0, 1)
    assert s.precision == pytest.approx(2 / 3)
    assert s.recall == 1.0
    assert s.f1 == pytest.approx(0.8)
    assert s.false_positives_per_hour == 0.125


def test_one_to_one() -> None:
    mr = match_events([(10, 2), (11, 2)], [(10, 2)])
    assert mr.pairs == [(0, 0)] and mr.extra == [1] and mr.missed == []


def test_onset_policy() -> None:
    mr = match_events(
        [(10, 1), (30, 1)], [(11, 5), (100, 5)], tolerance_sec=2.0, require_overlap=False
    )
    assert mr.pairs == [(0, 0)] and mr.extra == [1] and mr.missed == [1]


def test_min_overlap() -> None:
    cand, ref = [(10, 2)], [(11, 2)]  # they overlap by 1 s
    assert len(match_events(cand, ref, min_overlap_sec=0.5).pairs) == 1
    assert len(match_events(cand, ref, min_overlap_sec=1.0).pairs) == 1
    assert len(match_events(cand, ref, min_overlap_sec=1.5).pairs) == 0


def test_zero_length_events_inside_an_event_count_as_overlapping() -> None:
    assert len(match_events([(11, 0)], [(10, 2)]).pairs) == 1
    assert len(match_events([(13, 0)], [(10, 2)]).pairs) == 0
    assert len(match_events([(13, 0)], [(10, 2)], tolerance_sec=1.5).pairs) == 1


def test_no_overlap_and_empty_lists() -> None:
    s = score_events([(100, 1)], [(10, 1)], 1.0)
    assert (s.matched, s.missed, s.extra, s.f1) == (0, 1, 1, 0.0)
    e = score_events([], [(5, 2), (20, 2)], 1.0)
    assert e.recall == 0.0 and e.precision is None and e.f1 == 0.0
    both = score_events([], [], None)
    assert both.f1 is None and both.false_positives_per_hour is None
    perfect = score_events([Event(5, 2), Event(20, 2)], [Event(5, 2), Event(20, 2)], 1.0)
    assert perfect.f1 == 1.0


def _all_pairs(cand, ref, tol, mo):  # type: ignore[no-untyped-def]
    """Slow reference: every candidate checks every reference event."""
    p, t = as_events(cand), as_events(ref)
    used: set[int] = set()
    pairs = []
    for pi in sorted(range(len(p)), key=lambda i: (p[i].onset_sec, i)):
        best = None
        for ti in range(len(t)):
            if ti in used or not _overlaps(p[pi], t[ti], tol, mo):
                continue
            key = abs((p[pi].onset_sec + p[pi].end_sec) / 2 - (t[ti].onset_sec + t[ti].end_sec) / 2)
            if best is None or (key, ti) < best:
                best = (key, ti)
        if best is not None:
            used.add(best[1])
            pairs.append((pi, best[1]))
    return pairs


def test_windowed_matcher_equals_all_pairs() -> None:
    rng = random.Random(0)  # noqa: S311 (test data, not security)
    for _ in range(200):
        n_c, n_r = rng.randint(0, 30), rng.randint(0, 30)
        cand = [
            (rng.randint(0, 120) / 2, rng.choice([0.0, 0.5, 1.0, 2.0, 15.0])) for _ in range(n_c)
        ]
        ref = [
            (rng.randint(0, 120) / 2, rng.choice([0.0, 0.5, 1.0, 2.0, 30.0])) for _ in range(n_r)
        ]
        for tol in (0.0, 0.5, 3.0):
            for mo in (0.0, 0.5):
                got = match_events(cand, ref, tolerance_sec=tol, min_overlap_sec=mo).pairs
                assert got == _all_pairs(cand, ref, tol, mo)


def test_shuffled_null_is_deterministic_and_below_a_perfect_match() -> None:
    ref = [Event(t, 2) for t in range(0, 600, 60)]
    a = shuffled_null(ref, ref, n_shuffles=100, span_sec=600.0, seed=7)
    b = shuffled_null(ref, ref, n_shuffles=100, span_sec=600.0, seed=7)
    c = shuffled_null(ref, ref, n_shuffles=100, span_sec=600.0, seed=8)
    assert a == b
    assert a != c
    assert a["f1Mean"] < 1.0 and a["f1P95"] <= 1.0 and a["nShuffles"] == 100
    assert shuffled_null([], ref)["nShuffles"] == 0


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The matching work of each pass, the real match first and then the shuffles. Counted in
    positions examined, not seconds, so a busy computer cannot fail these tests."""
    seen: list[int] = []
    real: Callable[..., tuple[object, int]] = _RefIndex.match

    def counted(self: _RefIndex, *args: object, **kw: object) -> tuple[object, int]:
        try:
            result, spent = real(self, *args, **kw)
        except MatchTooLong:
            seen.append(-1)
            raise
        seen.append(spent)
        return result, spent

    monkeypatch.setattr(_RefIndex, "match", counted)
    return seen


def test_matching_stays_quick_with_a_long_reference_event(tmp_path: Path, work: list[int]) -> None:
    """One reference event spans the night: matching must not become candidates times refs."""
    rng = random.Random(1)  # noqa: S311 (test data, not security)
    cand = tmp_path / "cand.csv"
    cand.write_text("".join(f"{rng.uniform(0, 28790):.2f},5\n" for _ in range(2000)))
    ref = tmp_path / "ref.csv"
    ref.write_text("0,28800\n" + "".join(f"{rng.uniform(0, 28790):.2f},5\n" for _ in range(2000)))
    r = api.compare_events(str(ref), str(cand))
    assert work[0] < WORK_PER_EVENT * 4001
    assert sum(work[1:]) <= SHUFFLE_WORK
    assert r["shuffledNull"]["nShuffles"] >= 1


def test_matching_stays_quick_with_many_events_and_a_wide_tolerance(
    tmp_path: Path, work: list[int]
) -> None:
    rng = random.Random(2)  # noqa: S311 (test data, not security)
    cand = tmp_path / "cand.csv"
    cand.write_text("".join(f"{rng.uniform(0, 28790):.2f},5\n" for _ in range(20_000)))
    ref = tmp_path / "ref.csv"
    ref.write_text("".join(f"{rng.uniform(0, 28790):.2f},5\n" for _ in range(20_000)))
    r = api.compare_events(str(ref), str(cand), tolerance_sec=3600)
    assert work[0] < WORK_PER_EVENT * 40_000
    assert sum(work[1:]) <= SHUFFLE_WORK
    null = r["shuffledNull"]
    assert 1 <= null["nShuffles"] < 200 and null["reduced"] is True
    assert r["matched"] > 19_000


def test_default_shuffles_all_run_on_an_ordinary_night(tmp_path: Path, work: list[int]) -> None:
    """3,000 reference events and a detector that finds each one a little off: all 200
    default shuffles run, and none is dropped for the work bound."""
    rng = random.Random(5)  # noqa: S311 (test data, not security)
    rows = [(rng.uniform(0, 28790), rng.uniform(0.5, 2.0)) for _ in range(3000)]
    ref = tmp_path / "ref.csv"
    ref.write_text("".join(f"{t:.3f},{d:.3f}\n" for t, d in rows))
    cand = tmp_path / "cand.csv"
    cand.write_text(
        "".join(
            f"{max(0.0, t + rng.gauss(0, 0.3)):.3f},{d * rng.uniform(0.8, 1.2):.3f}\n"
            for t, d in rows
        )
    )
    r = api.compare_events(str(ref), str(cand), recording_hours=8)
    assert work[0] < WORK_PER_EVENT * 6000
    assert sum(work[1:]) <= SHUFFLE_WORK
    null = r["shuffledNull"]
    assert null["nShuffles"] == 200 and null["reduced"] is False


def test_shuffled_null_stops_at_the_work_bound() -> None:
    ref = [Event(t, 2) for t in range(0, 6000, 6)]
    full = shuffled_null(ref, ref, n_shuffles=50, span_sec=6000.0)
    capped = shuffled_null(ref, ref, n_shuffles=50, span_sec=6000.0, max_work=20_000)
    assert full["nShuffles"] == 50
    assert 1 <= int(capped["nShuffles"] or 0) < 50
    none = shuffled_null(ref, ref, n_shuffles=50, span_sec=6000.0, max_work=1)
    assert none["nShuffles"] == 0 and none["f1Mean"] is None


def test_onset_matcher_equals_all_pairs() -> None:
    rng = random.Random(3)  # noqa: S311 (test data, not security)
    for _ in range(200):
        cand = [(rng.randint(0, 120) / 2, 1.0) for _ in range(rng.randint(0, 30))]
        ref = [(rng.randint(0, 120) / 2, 2.0) for _ in range(rng.randint(0, 30))]
        for tol in (0.0, 0.5, 3.0):
            got = match_events(cand, ref, tolerance_sec=tol, require_overlap=False).pairs
            p, t = as_events(cand), as_events(ref)
            used: set[int] = set()
            want = []
            for pi in sorted(range(len(p)), key=lambda i: (p[i].onset_sec, i)):
                best = None
                for ti in range(len(t)):
                    key = abs(p[pi].onset_sec - t[ti].onset_sec)
                    if ti not in used and key <= tol and (best is None or (key, ti) < best):
                        best = (key, ti)
                if best is not None:
                    used.add(best[1])
                    want.append((pi, best[1]))
            assert got == want


def test_matching_stays_quick_with_many_identical_long_reference_events(
    tmp_path: Path, work: list[int]
) -> None:
    rng = random.Random(4)  # noqa: S311 (test data, not security)
    cand = tmp_path / "cand.csv"
    cand.write_text("".join(f"{rng.uniform(0, 28790):.2f},5\n" for _ in range(20_000)))
    ref = tmp_path / "ref.csv"
    ref.write_text("0,28800\n" * 20_000)
    r = api.compare_events(str(ref), str(cand))
    assert work[0] < WORK_PER_EVENT * 40_000
    assert sum(work[1:]) <= SHUFFLE_WORK
    assert r["matched"] == 20_000


def test_matching_that_would_take_too_long_is_a_plain_error(
    tmp_path: Path, work: list[int]
) -> None:
    """Reference events near every candidate that never overlap it enough: refused, quickly."""
    cand = tmp_path / "cand.csv"
    cand.write_text("10000,5\n" * 20_000)
    ref = tmp_path / "ref.csv"
    ref.write_text(
        "9000,2047\n" + "".join(f"{10187.5 + k * 1e-3:.3f},1025\n" for k in range(20_000))
    )
    with pytest.raises(api.LocalToolError, match="would take too long"):
        api.compare_events(str(ref), str(cand), min_overlap=5)
    assert work == [-1]  # stopped at the budget, and no shuffle was tried


def test_timing_of_matched_pairs_by_hand() -> None:
    ref = as_events([(10, 2), (20, 2), (30, 2)])
    cand = as_events([(11, 2), (20, 4), (29.5, 2), (100, 1)])
    r = timing(cand, ref, match_events(cand, ref).pairs)
    assert r is not None
    assert r["onsetOffsetMedianSec"] == 0.0  # +1, 0, -0.5
    assert r["durationDifferenceMedianSec"] == 0.0  # 0, +2, 0
    # Overlap over union: 1/3, 2/4, 1.5/2.5.
    assert r["overlapMedian"] == pytest.approx(0.5)
    assert r["overlapAtLeastHalfShare"] == pytest.approx(2 / 3)
    assert timing(cand, ref, []) is None


def test_timing_of_zero_length_pairs_has_no_overlap() -> None:
    e = as_events([(10, 0)])
    r = timing(e, e, [(0, 0)])
    assert r is not None and r["onsetOffsetMedianSec"] == 0
    assert r["overlapMedian"] is None and r["overlapAtLeastHalfShare"] is None


def test_by_stage_splits_one_match_and_adds_up() -> None:
    ref = as_events([(5, 2), (29, 4), (65, 2), (95, 1)])
    cand = as_events([(5, 2), (28, 3.5), (40, 1), (200, 1)])
    mr = match_events(cand, ref)
    r = by_stage(cand, ref, mr, np.array([0, 2, 2, -1]), 30.0, ("W", "N1", "N2", "N3", "R"))
    # The pair at 29 s: the candidate's midpoint is in W, the reference's (31 s) in N2.
    assert (r["W"]["matched"], r["W"]["missed"], r["W"]["extra"]) == (1, 0, 0)
    assert (r["N2"]["matched"], r["N2"]["missed"], r["N2"]["extra"]) == (1, 1, 1)
    # In an unscored epoch, and past the end of the hypnogram.
    assert (r["unscored"]["missed"], r["unscored"]["extra"]) == (1, 1)
    assert r["N2"]["falsePositivesPerHour"] == pytest.approx(60.0)  # 1 in one minute
    assert r["R"]["f1"] is None and r["R"]["falsePositivesPerHour"] is None
    for key, total in (("matched", 2), ("missed", len(mr.missed)), ("extra", len(mr.extra))):
        assert sum(int(v[key] or 0) for v in r.values()) == total


def test_event_hypnogram_must_fit_the_recording(tmp_path: Path) -> None:
    ev, hyp = tmp_path / "e.csv", tmp_path / "h.txt"
    ev.write_text("10,1\n500,1\n")
    hyp.write_text("N2\n" * 10)
    with pytest.raises(api.LocalToolError, match="after the end of the hypnogram"):
        api.compare_events(str(ev), str(ev), hypnogram_path=str(hyp))
    with pytest.raises(api.LocalToolError, match="about 120"):
        api.compare_events(str(ev), str(ev), hypnogram_path=str(hyp), recording_hours=1)
    assert "byStage" not in api.compare_events(str(ev), str(ev))


def test_hourly_rate_leaves_out_events_past_the_hypnogram() -> None:
    """Their time is not in the minutes, so counting them would inflate the rate."""
    cand = as_events([(95, 1), (125, 1), (130, 1)])  # one in an unscored epoch, two past the end
    mr = match_events(cand, [])
    r = by_stage(cand, [], mr, np.array([0, 2, 2, -1]), 30.0, ("W", "N1", "N2", "N3", "R"))
    assert r["unscored"]["extra"] == 3 and r["unscored"]["minutes"] == 0.5
    assert r["unscored"]["falsePositivesPerHour"] == pytest.approx(120.0)  # 1 in half a minute


def test_exactly_half_overlap_counts_as_half() -> None:
    ref, cand = as_events([(0.1, 0.3)]), as_events([(0.2, 0.3)])  # 0.2 shared of 0.4
    r = timing(cand, ref, [(0, 0)])
    assert r is not None and r["overlapAtLeastHalfShare"] == 1.0
