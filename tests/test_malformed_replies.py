"""Every detail tool answers a malformed server reply with a clean ``unexpected_response``.

A reply this version does not understand (a null field, a float where the contract says
integer, a missing key, per-epoch quality longer than the stages) must never surface as an
exception or as a result built from a guess (INS-4750).
"""

from __future__ import annotations

import copy
from typing import Any

import anyio
import pytest
from mcp import Client

from nexus_workbench import client as c
from nexus_workbench import mcp_server
from nexus_workbench import scopes as sc
from tests.fake_api import API_BASE
from tests.test_mcp_server import error_of, text_of

#: Synthetic, well-formed replies; each case breaks one thing in one of them.
STAGES = {
    "source": "machine",
    "available": True,
    "model": "usleep",
    "epochSec": 30,
    "nEpochs": 4,
    "stages": "WN2N2N2",
}
QUALITY = {
    "available": True,
    "grade": "good",
    "score": 0.9,
    "epochSec": 30,
    "perEpoch": "gggg",
    "channels": [{"index": 1, "grade": "good", "score": 0.9}],
}
EVENTS = {
    "available": True,
    "kinds": ["spindle"],
    "events": [{"onsetSec": 300.0, "durationSec": 1.0, "kind": "spindle", "channel": 1}],
    "nextCursor": None,
}
MARKS = {
    "marks": [
        {
            "id": "m1",
            "origin": "machine",
            "source": "analysis:x",
            "kind": "spindle",
            "t0": 1.0,
            "t1": 2.0,
            "verdicts": {"agree": 1, "disagree": 0},
        }
    ],
    "nextCursor": None,
}
REPLIES = {"get_stages": STAGES, "get_quality": QUALITY, "get_events": EVENTS, "list_marks": MARKS}
ARGS = {
    "get_events": {"id": "e_1"},
    "get_quality": {"id": "e_1"},
    "get_stages": {"id": "e_1"},
    "list_marks": {"id": "e_1"},
    "find_stretches": {"id": "e_1", "stage": "N2", "min_epochs": 2},
}
DROP = object()


def broken(action: str, path: tuple[Any, ...], value: Any) -> dict[str, dict[str, Any]]:
    """The good replies, with ``REPLIES[action]`` at ``path`` set to ``value`` (or removed)."""
    replies = copy.deepcopy(REPLIES)
    node: Any = replies[action]
    for key in path[:-1]:
        node = node[key]
    if value is DROP:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return replies


CASES = [
    # get_events
    ("get_events", "null onsetSec", broken("get_events", ("events", 0, "onsetSec"), None)),
    ("get_events", "float channel", broken("get_events", ("events", 0, "channel"), 1.5)),
    ("get_events", "missing kind", broken("get_events", ("events", 0, "kind"), DROP)),
    # get_quality
    ("get_quality", "null perEpoch", broken("get_quality", ("perEpoch",), None)),
    ("get_quality", "float index", broken("get_quality", ("channels", 0, "index"), 1.5)),
    ("get_quality", "missing available", broken("get_quality", ("available",), DROP)),
    # get_stages
    ("get_stages", "null epochSec", broken("get_stages", ("epochSec",), None)),
    ("get_stages", "null nEpochs", broken("get_stages", ("nEpochs",), None)),
    ("get_stages", "float nEpochs", broken("get_stages", ("nEpochs",), 4.0)),
    ("get_stages", "float nEpochs, wrong count", broken("get_stages", ("nEpochs",), 5.0)),
    ("get_stages", "missing source", broken("get_stages", ("source",), DROP)),
    ("get_stages", "missing stages", broken("get_stages", ("stages",), DROP)),
    # list_marks
    ("list_marks", "null id", broken("list_marks", ("marks", 0, "id"), None)),
    ("list_marks", "float verdicts", broken("list_marks", ("marks", 0, "verdicts", "agree"), 1.5)),
    ("list_marks", "missing origin", broken("list_marks", ("marks", 0, "origin"), DROP)),
    # find_stretches: both replies it reads
    ("find_stretches", "null stages epochSec", broken("get_stages", ("epochSec",), None)),
    ("find_stretches", "null nEpochs", broken("get_stages", ("nEpochs",), None)),
    ("find_stretches", "float nEpochs", broken("get_stages", ("nEpochs",), 4.0)),
    ("find_stretches", "float nEpochs, wrong count", broken("get_stages", ("nEpochs",), 5.0)),
    ("find_stretches", "missing stages", broken("get_stages", ("stages",), DROP)),
    ("find_stretches", "null quality epochSec", broken("get_quality", ("epochSec",), None)),
    ("find_stretches", "null perEpoch", broken("get_quality", ("perEpoch",), None)),
    ("find_stretches", "missing quality available", broken("get_quality", ("available",), DROP)),
    ("find_stretches", "perEpoch past the stages", broken("get_quality", ("perEpoch",), "ggggg")),
]


def server_with(replies: dict[str, dict[str, Any]]) -> Any:
    class Canned(c.WorkbenchClient):
        def call(self, action: str, **args: Any) -> dict[str, Any]:
            return copy.deepcopy(replies[action])

    return mcp_server.build_server(
        lambda: Canned(api_base=API_BASE, token="t_synthetic"), scopes=list(sc.ALL)
    )


def call(server: Any, name: str, args: dict[str, Any]) -> Any:
    async def go() -> Any:
        async with Client(server, mode="legacy") as client:
            return await client.call_tool(name, args)

    return anyio.run(go)


def test_every_detail_tool_has_a_case() -> None:
    assert {tool for tool, _, _ in CASES} == mcp_server.DETAIL_TOOLS


@pytest.mark.parametrize("tool", sorted(mcp_server.DETAIL_TOOLS))
def test_the_good_replies_are_understood(tool: str) -> None:
    """The baseline: without the break, each tool answers. Else the cases measure nothing."""
    result = call(server_with(REPLIES), tool, ARGS[tool])
    assert result.is_error is False, text_of(result)


@pytest.mark.parametrize(
    ("tool", "replies"),
    [pytest.param(tool, replies, id=f"{tool}: {what}") for tool, what, replies in CASES],
)
def test_a_malformed_reply_is_a_clean_unexpected_response(
    tool: str, replies: dict[str, dict[str, Any]]
) -> None:
    result = call(server_with(replies), tool, ARGS[tool])
    assert result.is_error is True, result.structured_content
    assert error_of(result)["code"] == "unexpected_response"
    text = text_of(result)
    assert "Traceback" not in text and "Error executing" not in text
    assert "update" in text.lower() or "cannot be matched" in text
