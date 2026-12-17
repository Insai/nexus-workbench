"""Stages as a list (INS-4644) and clean stretches of one stage (INS-4652)."""

from __future__ import annotations

import json
from typing import Any

import anyio
import pytest
from mcp import Client

from nexus_workbench import bridge, stretches
from nexus_workbench import scopes as sc
from tests.fake_api import FakeAPI, sample_data_v11
from tests.test_mcp_server import server_for, text_of

ALL = list(sc.ALL)
GOOD = frozenset("g")


def staged(codes: list[str], **extra: Any) -> dict[str, Any]:
    return {
        "source": "machine",
        "available": True,
        "epochSec": 30,
        "nEpochs": len(codes),
        "stages": "".join(codes),
        **extra,
    }


def graded(letters: str, epoch: float = 30) -> dict[str, Any]:
    return {"available": True, "epochSec": epoch, "perEpoch": letters}


# -- stages as a list ------------------------------------------------------------------------


def test_stage_list_length_is_the_epoch_count_with_every_code() -> None:
    codes = ["W", "N1", "N2", "N3", "R", "?", "N2", "N1", "W", "R", "N3", "N3"]
    out = bridge.with_stage_list(staged(codes))
    assert out["stagesList"] == codes
    assert len(out["stagesList"]) == out["nEpochs"] == 12
    assert len(out["stages"]) != out["nEpochs"]  # the string alone misleads a char count
    assert out["stageCounts"] == {"W": 2, "N1": 2, "N2": 2, "N3": 3, "R": 2, "?": 1}
    assert out["stageMinutes"]["N3"] == 1.5 and out["stageMinutes"]["?"] == 0.5
    assert sum(out["stageCounts"].values()) == out["nEpochs"]


def test_stage_list_leaves_hidden_and_unavailable_alone() -> None:
    hidden = {"source": "machine", "hidden": "blind"}
    assert bridge.with_stage_list(hidden) == hidden
    none = {"source": "mine", "available": False}
    assert bridge.with_stage_list(none) == none


def test_stage_list_of_an_empty_night() -> None:
    out = bridge.with_stage_list(staged([]))
    assert out["stagesList"] == [] and out["nEpochs"] == 0
    assert set(out["stageCounts"].values()) == {0}


@pytest.mark.parametrize(
    "result",
    [
        staged(["W", "N2"]) | {"nEpochs": 3},  # count disagrees
        staged(["W"]) | {"stages": "WX"},  # not a stage code
    ],
)
def test_stage_list_refuses_a_reply_it_does_not_understand(result: dict[str, Any]) -> None:
    with pytest.raises(bridge.BridgeError) as err:
        bridge.with_stage_list(result)
    assert err.value.code == "unexpected_response"


# -- run detection ---------------------------------------------------------------------------


def test_runs_at_the_start_and_end_of_the_night() -> None:
    codes = ["N2", "N2", "W", "N2", "N2", "N2"]
    assert stretches.find_runs(codes, "N2", "g" * 6, GOOD) == [(0, 1), (3, 5)]


def test_one_bad_epoch_splits_a_run() -> None:
    codes = ["N2"] * 7
    assert stretches.find_runs(codes, "N2", "gggbggg", GOOD) == [(0, 2), (4, 6)]
    # marginal accepts m but not b; any ignores the grade
    assert stretches.find_runs(codes, "N2", "ggmmggg", frozenset("gm")) == [(0, 6)]
    assert stretches.find_runs(codes, "N2", "gggbggg", None) == [(0, 6)]


def test_one_epoch_of_another_stage_splits_a_run() -> None:
    codes = ["N2", "N2", "N1", "N2", "N2"]
    assert stretches.find_runs(codes, "N2", "", None) == [(0, 1), (3, 4)]


def test_two_character_codes_are_one_epoch_each() -> None:
    codes = bridge.split_stages("N1N2N2N3N2R")
    assert codes == ["N1", "N2", "N2", "N3", "N2", "R"]
    assert stretches.find_runs(codes, "N2", "g" * 6, GOOD) == [(1, 2), (4, 4)]
    assert stretches.find_runs(codes, "N1", "g" * 6, GOOD) == [(0, 0)]


def test_epochs_past_the_grades_are_not_graded() -> None:
    assert stretches.find_runs(["N2"] * 4, "N2", "gg", GOOD) == [(0, 1)]
    assert stretches.find_runs(["N2"] * 4, "N2", "gg", None) == [(0, 3)]


def test_empty_night_has_no_runs() -> None:
    assert stretches.find_runs([], "N2", "", GOOD) == []


def test_min_epochs_rounds_minutes_up() -> None:
    assert stretches.min_epochs_for(10, 30) == 20
    assert stretches.min_epochs_for(10.1, 30) == 21
    assert stretches.min_epochs_for(0.1, 30) == 1
    assert stretches.elapsed(3600 + 23 * 60 + 30) == "1:23:30"


# -- find ------------------------------------------------------------------------------------


def test_find_sorts_longest_first_caps_and_reports_times() -> None:
    codes = ["N2"] * 3 + ["W"] + ["N2"] * 5 + ["W"] + ["N2"] * 4
    out = stretches.find(staged(codes), graded("g" * 14), stage="N2", min_epochs=3, max_count=2)
    assert out["found"] == 3 and out["truncated"] is True
    first, second = out["stretches"]
    assert first == {
        "startEpoch": 4,
        "endEpoch": 8,
        "epochs": 5,
        "minutes": 2.5,
        "startSec": 120.0,
        "endSec": 270.0,
        "startElapsed": "0:02:00",
        "endElapsed": "0:04:30",
        "qualitySummary": {"good": 5, "marginal": 0, "bad": 0, "notGraded": 0},
    }
    assert (second["startEpoch"], second["epochs"]) == (10, 4)
    assert out["minEpochs"] == 3 and out["nEpochs"] == 14


def test_find_ties_go_earliest_first() -> None:
    codes = ["N3", "N3", "W", "N3", "N3"]
    out = stretches.find(staged(codes), graded("ggggg"), stage="N3", min_epochs=2)
    assert [s["startEpoch"] for s in out["stretches"]] == [0, 3]


def test_find_with_nothing_qualifying_says_why() -> None:
    codes = ["N2"] * 5
    out = stretches.find(staged(codes), graded("ggbgg"), stage="N2", min_minutes=10)
    assert out["stretches"] == [] and out["found"] == 0
    assert out["longestEpochs"] == 2 and out["minEpochs"] == 20
    assert "lasts 20 epochs; the longest lasts 2" in out["reason"]
    none = stretches.find(staged(codes), graded("ggggg"), stage="R", min_epochs=1)
    assert none["reason"] == "No epoch is R with good signal on every epoch."


def test_find_on_an_empty_night() -> None:
    out = stretches.find(staged([]), graded(""), stage="N2")
    assert out["stretches"] == [] and out["nEpochs"] == 0
    assert out["reason"] == "The night has no epochs."


def test_find_blinded_returns_hidden_only() -> None:
    hidden = {"source": "machine", "hidden": "blind"}
    out = stretches.find(hidden, graded("g" * 10), stage="N2")
    assert out == {"source": "machine", "hidden": "blind"}


def test_find_without_stages_or_grades() -> None:
    out = stretches.find({"source": "machine", "available": False}, None, stage="N2")
    assert out["available"] is False and "no machine staging" in out["reason"]
    codes = ["N2"] * 30
    ungraded = stretches.find(staged(codes), {"available": False}, stage="N2")
    assert ungraded["stretches"] == [] and ungraded["qualityAvailable"] is False
    assert "quality=any" in ungraded["reason"]
    # The same keys as a graded night where nothing qualified: a stable shape (INS-4750).
    assert ungraded["longestEpochs"] == 0
    none_clean = stretches.find(staged(codes), graded("b" * 30), stage="N2")
    assert set(ungraded) == set(none_clean)
    anyq = stretches.find(staged(codes), {"available": False}, stage="N2", threshold="any")
    assert anyq["stretches"][0]["epochs"] == 30
    assert "qualitySummary" not in anyq["stretches"][0]


def test_find_mine_breaks_runs_on_no_signal_epochs() -> None:
    codes = ["N2"] * 6
    mine = staged(codes, source="mine", noSignal=[2])
    out = stretches.find(mine, graded("g" * 6), stage="N2", min_epochs=1)
    assert [(s["startEpoch"], s["endEpoch"]) for s in out["stretches"]] == [(3, 5), (0, 1)]


def test_find_refuses_more_grades_than_epochs() -> None:
    with pytest.raises(bridge.BridgeError) as err:
        stretches.find(staged(["N2"] * 4), graded("ggggg"), stage="N2")
    assert err.value.code == "unexpected_response"
    assert "cannot be matched" in str(err.value)
    fewer = stretches.find(staged(["N2"] * 4), graded("gg"), stage="N2", min_epochs=1)
    # Fewer letters than epochs is allowed: the epochs past the end are not graded.
    assert [(r["startEpoch"], r["endEpoch"]) for r in fewer["stretches"]] == [(0, 1)]


def test_find_refuses_grades_on_another_epoch_length() -> None:
    with pytest.raises(bridge.BridgeError) as err:
        stretches.find(staged(["N2"] * 4), graded("gggg", epoch=20), stage="N2")
    assert "cannot be matched" in str(err.value)


# -- through the MCP server and the CLI ------------------------------------------------------


@pytest.fixture
def api() -> FakeAPI:
    fake = FakeAPI()
    sample_data_v11(fake)
    return fake


def calls(server: Any, *pairs: tuple[str, dict[str, Any]]) -> list[Any]:
    async def go() -> list[Any]:
        async with Client(server, mode="legacy") as client:
            return [await client.call_tool(name, args) for name, args in pairs]

    return anyio.run(go)


def test_tools_through_the_server(api: FakeAPI) -> None:
    server = server_for(api, api.add_token(scopes=ALL), scopes=ALL)
    stages, mine, found, held, short, both = calls(
        server,
        ("get_stages", {"id": "e_1"}),
        ("get_stages", {"id": "e_1", "source": "mine"}),
        ("find_stretches", {"id": "e_1", "stage": "N2", "min_minutes": 5}),
        ("find_stretches", {"id": "e_2", "stage": "N2"}),
        ("find_stretches", {"id": "e_1", "stage": "N2"}),
        ("find_stretches", {"id": "e_1", "stage": "N2", "min_minutes": 5, "min_epochs": 2}),
    )
    for result in (stages, mine, found, held, short):
        assert result.is_error is False, text_of(result)
        assert json.loads(text_of(result)) == result.structured_content
    st = stages.structured_content
    assert len(st["stagesList"]) == st["nEpochs"] == 30
    assert st["stageCounts"]["N2"] == 10 and st["stageMinutes"]["N2"] == 5.0
    assert len(mine.structured_content["stagesList"]) == 30
    (run,) = found.structured_content["stretches"]
    assert (run["startEpoch"], run["endEpoch"], run["epochs"]) == (6, 15, 10)
    assert (run["startSec"], run["endSec"]) == (180.0, 480.0)
    assert held.structured_content == {"source": "machine", "hidden": "blind"}
    assert short.structured_content["stretches"] == []
    assert short.structured_content["longestEpochs"] == 10
    assert both.is_error is True and "not both" in text_of(both)


def test_blinded_find_never_reads_quality(api: FakeAPI) -> None:
    server = server_for(api, api.add_token(scopes=ALL), scopes=ALL)
    api.requests.clear()
    calls(server, ("find_stretches", {"id": "e_2", "stage": "N2"}))
    actions = [json.loads(r.content).get("action") for r in api.requests]
    assert "get_stages" in actions and "get_quality" not in actions
