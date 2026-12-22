"""Check that Claude Code loads the right skill for the prompts in evals/skill_loading.json.

Usage:
    python scripts/check_skill_loading.py                   every case, once
    python scripts/check_skill_loading.py --readme          only the README's example prompts
    python scripts/check_skill_loading.py --crowd 150       among 150 made-up other skills
    python scripts/check_skill_loading.py --model <id> --jobs 2 --runs 3

It needs Claude Code, signed in, and it uses your plan or API credit, so CI does not run it.
Each case runs `claude -p` in a temporary project that holds this checkout's skills and a
sample night. Your own settings and skills are not read. The agent may use this package's
tools, which work on the sample night; Claude Code keeps its own state as usual. A run is
stopped as soon as a skill loads. Exit code 1 when a case fails.

It cannot see one cause of a skill not loading: a setting on your own computer that hides it.
`nexus-workbench doctor` reports that.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "evals" / "skill_loading.json"
#: Agent turns allowed before a case counts as "no skill loaded".
MAX_TURNS = 4
TIMEOUT_SECONDS = 150


def make_project(folder: Path, crowd: int) -> None:
    from nexus_workbench.local.sample import make_sample_night

    skills = folder / ".claude" / "skills"
    shutil.copytree(ROOT / "skills", skills)
    for k in range(crowd):
        name = f"team-helper-{k:03d}"
        (skills / name).mkdir()
        (skills / name / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Prepare internal document type {k} for the office "
            "team, with its cover page, routing list, archive label and approval steps. Use when "
            f'someone asks for "document type {k}", "form {k}" or "the office template {k}".\n'
            f"---\n\n# Document type {k}\n",
            encoding="utf-8",
        )
    make_sample_night(str(folder / "nexus-sample"), hours=1)
    server = {
        "command": sys.executable,
        "args": ["-m", "nexus_workbench", "mcp"],
        "env": {
            "NEXUS_WORKBENCH_CONFIG_DIR": str(folder / "config"),
            "NEXUS_WORKBENCH_NO_UPDATE_CHECK": "1",
        },
    }
    (folder / "mcp.json").write_text(json.dumps({"mcpServers": {"nexus": server}}))


def loaded_skill(folder: Path, prompt: str, model: str | None) -> tuple[str | None, str | None]:
    """``(first skill loaded or None, problem or None)`` for one prompt."""
    command = [
        "claude", "-p", prompt, "--setting-sources", "project", "--strict-mcp-config",
        "--mcp-config", str(folder / "mcp.json"), "--output-format", "stream-json", "--verbose",
        "--max-turns", str(MAX_TURNS), "--no-session-persistence",
        "--allowedTools", "Skill,ToolSearch,mcp__nexus",
    ]  # fmt: skip
    if model:
        command += ["--model", model]
    process = subprocess.Popen(  # noqa: S603  (our own command; the prompts are in this repo)
        command,
        cwd=folder,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )
    timer = threading.Timer(TIMEOUT_SECONDS, process.kill)
    timer.start()
    finished = False
    asked: dict[str, str] = {}  # tool call id -> the skill it asked for
    try:
        assert process.stdout is not None
        for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "result":
                finished = True
                if event.get("is_error") and event.get("subtype") != "error_max_turns":
                    return None, str(event.get("result") or event.get("subtype"))[:120]
            if event.get("type") not in ("assistant", "user"):
                continue
            content = event["message"]["content"]
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "tool_use" and block.get("name") == "Skill":
                    asked[block["id"]] = str(block["input"].get("skill"))
                # Asking for a skill is not loading it: wait for the answer to the call.
                if block.get("type") == "tool_result" and block.get("tool_use_id") in asked:
                    name = asked[block["tool_use_id"]]
                    if block.get("is_error"):
                        return None, f"{name} was asked for but did not load"
                    return name, None
    finally:
        timer.cancel()
        process.kill()
        process.wait()
    return None, None if finished else "claude stopped or timed out before an answer"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--readme", action="store_true", help="only the README's prompts")
    parser.add_argument("--crowd", type=int, default=0, help="add this many made-up skills")
    parser.add_argument("--model", help="model id for claude (default: your default)")
    parser.add_argument("--jobs", type=int, default=2, help="agents at once (default 2)")
    parser.add_argument("--runs", type=int, default=1, help="runs per case (default 1)")
    args = parser.parse_args(argv)
    if not shutil.which("claude"):
        print("claude was not found on PATH. Install Claude Code first.", file=sys.stderr)
        return 2
    cases: list[dict[str, Any]] = json.loads(CASES.read_text(encoding="utf-8"))["cases"]
    cases = [c for c in cases if c.get("readme") or not args.readme]
    todo = [c for c in cases for _ in range(args.runs)]
    failed = 0
    with tempfile.TemporaryDirectory(prefix="nexus-skills-") as tmp:
        folder = Path(tmp).resolve()
        make_project(folder, args.crowd)
        with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
            results = pool.map(lambda c: loaded_skill(folder, c["prompt"], args.model), todo)
            for case, (got, problem) in zip(todo, results, strict=True):
                ok = problem is None and got == case["skill"]
                failed += not ok
                saw = problem or got or "no skill"
                want = case["skill"] or "no skill"
                detail = "" if ok else f" (wanted {want})"
                print(f"{'ok  ' if ok else 'FAIL'} {saw}{detail}: {case['prompt']}", flush=True)
    print(f"{len(todo) - failed} of {len(todo)} loaded the right skill.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
