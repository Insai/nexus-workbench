"""The packaged skills agree with the server: folder names, front matter and tool names."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from nexus_workbench import mcp_server

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "skills"
SKILL_DIRS = sorted(p for p in SKILLS.iterdir() if p.is_dir() and not p.name.startswith("."))

#: A backticked word that looks like a tool name.
TOOL_LIKE = re.compile(
    r"`((?:whoami|list|get|inspect|check|compute|compare|propose|withdraw|create|request"
    r"|preprocess)(?:_[a-z]+)*|stage_sleep|sleep_statistics)`"
)
RESEARCH_USE = "For research use only. Not for clinical decision-making."


def tool_names() -> set[str]:
    return {s.name for s in mcp_server.all_tools(mcp_server.default_client_factory)}


def front_matter(text: str) -> dict[str, str]:
    match = re.match(r"---\n(.*?)\n---\n", text, flags=re.DOTALL)
    assert match, "SKILL.md must start with front matter"
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields


def test_fourteen_skills_and_twenty_five_tools() -> None:
    assert len(SKILL_DIRS) == 14
    assert len(tool_names()) == 25


@pytest.mark.parametrize("skill", SKILL_DIRS, ids=lambda p: p.name)
def test_skill_structure(skill: Path) -> None:
    """Every skill: the research-use line under the title, handling rules, and a report."""
    text = (skill / "SKILL.md").read_text(encoding="utf-8")
    body = text.split("---\n", 2)[2]
    lines = [line for line in body.splitlines() if line.strip()]
    assert lines[0].startswith("# ")
    assert lines[1] == RESEARCH_USE
    assert "\n## Handling rules\n" in body
    assert "\n## Report\n" in body
    assert "\u2014" not in text  # no em dashes


@pytest.mark.parametrize("skill", SKILL_DIRS, ids=lambda p: p.name)
def test_skill_front_matter_names_its_folder(skill: Path) -> None:
    fields = front_matter((skill / "SKILL.md").read_text(encoding="utf-8"))
    assert fields.get("name") == skill.name
    assert "Use when" in fields.get("description", "") or "Use before" in fields.get(
        "description", ""
    )


@pytest.mark.parametrize("skill", SKILL_DIRS, ids=lambda p: p.name)
def test_skill_names_only_real_tools(skill: Path) -> None:
    text = (skill / "SKILL.md").read_text(encoding="utf-8")
    unknown = set(TOOL_LIKE.findall(text)) - tool_names()
    assert not unknown, f"{skill.name} names tools the server does not have: {sorted(unknown)}"


def test_plugin_manifests_name_the_package_and_find_the_skills() -> None:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^name = "([^"]+)"$', text, flags=re.MULTILINE)
    assert match
    for manifest in (".claude-plugin/plugin.json", ".codex-plugin/plugin.json"):
        data = json.loads((ROOT / manifest).read_text(encoding="utf-8"))
        assert data["name"] == match.group(1)
    codex = json.loads((ROOT / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
    assert (ROOT / codex["skills"]).resolve() == SKILLS
    mcp = json.loads((ROOT / ".mcp.json").read_text(encoding="utf-8"))
    assert mcp_server.SERVER_NAME in mcp["mcpServers"]


LOADING = json.loads((ROOT / "evals" / "skill_loading.json").read_text(encoding="utf-8"))["cases"]


def test_every_skill_has_a_loading_case() -> None:
    """scripts/check_skill_loading.py runs these against a real agent."""
    assert {c["skill"] for c in LOADING} == {p.name for p in SKILL_DIRS} | {None}


def test_the_readme_example_prompts_are_loading_cases() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    section = text.split("\n## Try it in 60 seconds", 1)[1].split("\n## ", 1)[0]
    asked = {line[2:] for line in section.splitlines() if line.startswith("> ")}
    assert asked and asked == {c["prompt"] for c in LOADING if c.get("readme")}


@pytest.mark.parametrize("skill", SKILL_DIRS, ids=lambda p: p.name)
def test_skill_description_survives_a_crowded_listing(skill: Path) -> None:
    """Agents cut descriptions when many skills are installed, so what the skill does comes
    first and the whole text stays under the Agent Skills limit of 1,024 characters."""
    text = front_matter((skill / "SKILL.md").read_text(encoding="utf-8"))["description"]
    assert len(text) <= 1024
    assert not text.startswith(("Use when", "Use before", "This skill"))


@pytest.mark.parametrize("skill", SKILL_DIRS, ids=lambda p: p.name)
def test_skill_answers_briefly_by_default(skill: Path) -> None:
    report = (skill / "SKILL.md").read_text(encoding="utf-8").split("\n## Report\n")[1]
    short, full = report.split("Full report, only when the researcher asks")
    assert "Give the short answer by default" in short
    assert "Caveat:" in short and "Next:" in short
    assert "```" in full


@pytest.mark.parametrize(
    ("skill", "key"),
    [
        ("band-power-by-stage", "epochs"),
        ("event-detector-eval", "timing"),
        ("scorer-agreement", "alignment"),
    ],
)
def test_skill_notices_a_server_that_ignores_the_new_arguments(skill: str, key: str) -> None:
    """0.2.2 ignores arguments it does not know, without an error."""
    text = (ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    assert f"If the result has no `{key}`, the installed nexus-workbench is older than" in text
