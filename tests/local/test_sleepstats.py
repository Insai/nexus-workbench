"""Sleep statistics, checked by hand on short hypnograms."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from nexus_workbench.local import api
from nexus_workbench.local.sleepstats import sleep_statistics

W, N1, N2, N3, R, U = 0, 1, 2, 3, 4, -1


def test_a_short_night_by_hand() -> None:
    #   lights off ............................................ lights on
    x = [W, W, N1, N2, N2, W, W, N3, N2, R, W, N1, W, W, W]
    r = sleep_statistics(np.array(x), 60.0)
    assert r["timeInBedMin"] == 15
    assert r["totalSleepMin"] == 7
    assert r["sleepPeriodMin"] == 10
    assert r["sleepOnsetLatencyMin"] == 2
    assert r["remLatencyMin"] == 7  # from sleep onset, not from lights off
    assert r["wasoMin"] == 3  # inside the sleep period only
    assert r["wakeAfterFinalAwakeningMin"] == 3
    assert r["awakenings"] == 2
    assert r["stageShifts"] == 7
    assert r["sleepEfficiencyPct"] == pytest.approx(100 * 7 / 15)
    assert r["sleepMaintenancePct"] == pytest.approx(70)
    assert r["stages"]["N2"] == {
        "minutes": 3,
        "pctOfSleep": pytest.approx(300 / 7),
        "latencyMin": 3,
    }
    assert "W" not in r["stages"]


def test_the_parts_add_up_to_the_time_in_bed() -> None:
    rng = np.random.default_rng(0)
    for _ in range(50):
        x = rng.integers(-1, 5, 200)
        r = sleep_statistics(x, 30.0)
        before = (x[: int(np.flatnonzero(x > 0)[0])] == W).sum() / 2
        parts = (
            before
            + r["totalSleepMin"]
            + r["wasoMin"]
            + r["wakeAfterFinalAwakeningMin"]
            + r["unscored"]["totalMin"]
        )
        assert parts == pytest.approx(r["timeInBedMin"])
        assert sum(s["pctOfSleep"] for s in r["stages"].values()) == pytest.approx(100)


def test_no_sleep_and_no_rem_give_none_not_zero() -> None:
    r = sleep_statistics(np.array([W, W, U]), 30.0)
    assert r["totalSleepMin"] == 0 and r["sleepEfficiencyPct"] == 0
    for key in ("sleepOnsetLatencyMin", "remLatencyMin", "wasoMin", "sleepMaintenancePct"):
        assert r[key] is None
    assert r["stages"]["N2"] == {"minutes": 0, "pctOfSleep": None, "latencyMin": None}
    assert sleep_statistics(np.array([W, N2]), 30.0)["remLatencyMin"] is None


def test_unscored_epochs_are_neither_sleep_nor_wake() -> None:
    r = sleep_statistics(np.array([U, W, N2, U, N2, W]), 60.0)
    assert r["totalSleepMin"] == 2 and r["wasoMin"] == 0 and r["stageShifts"] == 0
    assert r["unscored"] == {"totalMin": 2, "beforeOnsetMin": 1, "inSleepPeriodMin": 1}


def test_lights_off_and_on_change_efficiency_and_latency(tmp_path: Path) -> None:
    p = tmp_path / "h.txt"
    p.write_text("W\n" * 20 + "N2\n" * 60 + "W\n" * 20)
    whole = api.sleep_statistics(str(p))
    bed = api.sleep_statistics(str(p), lights_off_sec=300, lights_on_sec=2700)
    assert whole["inBed"] == {"fromSec": 0, "toSec": 3000, "epochs": 100, "wholeFile": True}
    assert bed["inBed"] == {"fromSec": 300, "toSec": 2700, "epochs": 80, "wholeFile": False}
    assert (whole["sleepOnsetLatencyMin"], bed["sleepOnsetLatencyMin"]) == (10, 5)
    assert (whole["sleepEfficiencyPct"], bed["sleepEfficiencyPct"]) == (60, 75)
    # An epoch cut by lights off is left out: only whole epochs in bed count.
    assert api.sleep_statistics(str(p), lights_off_sec=301)["inBed"]["fromSec"] == 330


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"lights_on_sec": 9999}, "hypnogram ends at 300 s"),
        ({"lights_off_sec": 200, "lights_on_sec": 100}, "must be the later one"),
        ({"lights_off_sec": -1}, "lights_off_sec"),
    ],
)
def test_impossible_lights_are_plain_errors(
    tmp_path: Path, args: dict[str, float], message: str
) -> None:
    p = tmp_path / "h.txt"
    p.write_text("N2\n" * 10)
    with pytest.raises(api.LocalToolError, match=message):
        api.sleep_statistics(str(p), **args)


def test_lights_that_fall_inside_an_epoch_leave_it_out(tmp_path: Path) -> None:
    """Only epochs wholly between the lights count, at both ends."""
    p = tmp_path / "h.txt"
    p.write_text("\n".join(["W", "N2", "N2", "N2", "W"]))
    r = api.sleep_statistics(str(p), lights_off_sec=31, lights_on_sec=119)
    assert r["inBed"] == {"fromSec": 60, "toSec": 90, "epochs": 1, "wholeFile": False}
