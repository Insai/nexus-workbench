from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from nexus_workbench import __version__, auth, setup_cmd
from nexus_workbench.client import PRODUCTION_API_BASE
from tests.fake_api import make_token

FAKE_CLAUDE = r"""
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps(["claude", *sys.argv[1:]]) + "\n")
cfg = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], ".claude.json")
data = json.load(open(cfg)) if os.path.exists(cfg) else {}
servers = data.setdefault("mcpServers", {})
args = sys.argv[1:]
if args[:2] == ["mcp", "add"]:
    rest = args[2:]
    sep = rest.index("--")
    opts, command = rest[:sep], rest[sep + 1:]
    scope = opts[opts.index("--scope") + 1]
    assert scope == "user", scope
    env = {}
    names = []
    i = 0
    while i < len(opts):
        if opts[i] == "--scope":
            i += 2
            continue
        if opts[i] == "-e":
            k, v = opts[i + 1].split("=", 1)
            env[k] = v
            i += 2
            continue
        names.append(opts[i])
        i += 1
    name = names[0]
    if name in servers:
        print(f"MCP server {name} already exists in user config", file=sys.stderr)
        sys.exit(1)
    servers[name] = {"type": "stdio", "command": command[0], "args": command[1:], "env": env}
elif args[:2] == ["mcp", "remove"]:
    servers.pop(args[-1], None)
else:
    sys.exit(2)
os.makedirs(os.path.dirname(cfg), exist_ok=True)
json.dump(data, open(cfg, "w"))
"""

FAKE_CODEX = r"""
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps(["codex", *sys.argv[1:]]) + "\n")
state = os.path.join(os.environ["CODEX_HOME"], "fake-mcp.json")
data = json.load(open(state)) if os.path.exists(state) else {}
args = sys.argv[1:]
if args[:2] == ["mcp", "get"]:
    entry = data.get(args[2])
    if entry is None:
        print(f"Error: No MCP server named '{args[2]}' found.", file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"name": args[2], "transport": entry}))
elif args[:2] == ["mcp", "add"]:
    rest = args[2:]
    sep = rest.index("--")
    opts, command = rest[:sep], rest[sep + 1:]
    env = {}
    for i, opt in enumerate(opts):
        if opt == "--env":
            k, v = opts[i + 1].split("=", 1)
            env[k] = v
    data[opts[0]] = {"type": "stdio", "command": command[0], "args": command[1:],
                     "env": env or None}
    os.makedirs(os.environ["CODEX_HOME"], exist_ok=True)
    json.dump(data, open(state, "w"))
    print(f"Added global MCP server '{opts[0]}'.")
else:
    sys.exit(2)
"""

FAKE_UV = r"""
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps(["uv", *sys.argv[1:]]) + "\n")
args = sys.argv[1:]
if args == ["cache", "dir"]:
    print(os.environ["FAKE_UV_CACHE"])
elif args == ["tool", "dir", "--bin"]:
    print(os.environ["FAKE_UV_BIN"])
elif args[:2] == ["tool", "install"]:
    os.makedirs(os.environ["FAKE_UV_BIN"], exist_ok=True)
    exe = os.path.join(os.environ["FAKE_UV_BIN"], "nexus-workbench")
    open(exe, "w").write("#!/bin/sh\n")
    os.chmod(exe, 0o755)
    print("Installed 2 executables: nexus, nexus-workbench")
else:
    sys.exit(2)
"""


class Env:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.bin = root / "fakebin"
        self.bin.mkdir()
        self.log = root / "calls.jsonl"
        self.log.touch()
        self.uv_cache = root / "uv-cache"
        self.uv_bin = root / "uv-bin"
        self.skills = root / "pkg-skills"
        self.skills.mkdir()
        self.monkeypatch = monkeypatch
        monkeypatch.setenv("FAKE_LOG", str(self.log))
        monkeypatch.setenv("FAKE_UV_CACHE", str(self.uv_cache))
        monkeypatch.setenv("FAKE_UV_BIN", str(self.uv_bin))
        monkeypatch.setenv("PATH", str(self.bin))
        monkeypatch.setattr(setup_cmd, "packaged_skills_dir", lambda: self.skills)

    def add(self, name: str, script: str) -> None:
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\n{script}")
        path.chmod(0o755)

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def changing_calls(self) -> list[list[str]]:
        return [
            c
            for c in self.calls()
            if c[1:3] in (["mcp", "add"], ["mcp", "remove"], ["tool", "install"])
        ]

    def skill(self, name: str, body: str = "Do the thing.") -> Path:
        directory = self.skills / name
        directory.mkdir()
        (directory / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test\n---\n{body}\n")
        (directory / "notes.txt").write_text("extra")
        return directory

    def claude_config(self) -> dict[str, Any]:
        cfg = Path(setup_cmd.claude_config_file())
        return json.loads(cfg.read_text()) if cfg.exists() else {}

    def codex_state(self) -> dict[str, Any]:
        state = self.root / "codex-home" / "fake-mcp.json"
        return json.loads(state.read_text()) if state.exists() else {}


@pytest.fixture
def env(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(isolated, monkeypatch)


def run(
    *,
    agent: str = "all",
    no_login: bool = True,
    dry_run: bool = False,
    prefix: str | None = None,
    login: Any = None,
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = setup_cmd.run_setup(
        setup_cmd.SetupOptions(agent=agent, no_login=no_login, dry_run=dry_run, yes=True),
        login=login or (lambda client, scopes: pytest.fail("login should not run")),
        out=out,
        err=err,
        prefix=prefix or sys.prefix,
    )
    return code, out.getvalue(), err.getvalue()


#: The sign-in setup recommends: the review-flow scopes. A bare `login` asks for read only
#: and replaces the saved token, so neither setup nor the skill may recommend it.
BARE_LOGIN = "`nexus-workbench login`"
REVIEW_LOGIN = setup_cmd.sc.login_command(setup_cmd.REVIEW_SCOPES)


def persistent_command() -> str:
    return setup_cmd.running_entry_point()[0]


# -- detection -------------------------------------------------------------------------


def test_is_ephemeral(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    assert setup_cmd.is_ephemeral(str(cache / "archive-v0" / "abc"), cache)
    assert setup_cmd.is_ephemeral(str(tmp_path / "x" / "archive-v0" / "abc"), None)
    assert not setup_cmd.is_ephemeral(str(tmp_path / "tools" / "nexus-workbench"), cache)
    assert not setup_cmd.is_ephemeral(sys.prefix, cache)


def test_running_entry_point_is_absolute() -> None:
    command, args = setup_cmd.running_entry_point()
    assert Path(command).is_absolute()
    assert args[-1] == "mcp"


def test_running_entry_point_prefers_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "bin" / "nexus"
    script.parent.mkdir()
    script.write_text("")
    (tmp_path / "bin" / "nexus-workbench").write_text("")
    monkeypatch.setattr(sys, "argv", [str(script), "setup"])
    assert setup_cmd.running_entry_point() == (str(tmp_path / "bin" / "nexus-workbench"), ["mcp"])


# -- runs ---------------------------------------------------------------------------------


def test_dry_run_changes_nothing(env: Env) -> None:
    env.add("claude", FAKE_CLAUDE)
    env.add("codex", FAKE_CODEX)
    env.skill("workbench-review")
    code, out, _ = run(dry_run=True, no_login=False)
    assert code == 0
    assert "Dry run" in out
    assert "would run: " in out and "claude mcp add --scope user nexus --" in out
    assert "codex mcp add nexus --" in out
    assert "would write: " in out and "workbench-review" in out
    assert "would run: nexus-workbench login" in out
    assert "Claude Code: would be registered" in out
    assert env.changing_calls() == []
    assert env.claude_config() == {}
    assert env.codex_state() == {}
    assert not setup_cmd.claude_skills_dir().exists()
    assert not setup_cmd.codex_skills_dir().exists()


def test_persistent_install_registers_absolute_path(env: Env) -> None:
    env.add("claude", FAKE_CLAUDE)
    env.add("codex", FAKE_CODEX)
    code, out, err = run()
    assert code == 0, err
    command = persistent_command()
    assert Path(command).is_absolute()
    entry = env.claude_config()["mcpServers"]["nexus"]
    assert entry == {"type": "stdio", "command": command, "args": ["mcp"], "env": {}}
    codex_entry = env.codex_state()["nexus"]
    assert codex_entry["command"] == command and codex_entry["args"] == ["mcp"]
    assert not any(c[0] == "uv" and c[1:3] == ["tool", "install"] for c in env.calls())
    assert "no skills packaged" in out
    assert f"run `{REVIEW_LOGIN}` to sign in" in out
    # Signed out, the last line points at the local tools, which work without a token.
    assert "list my Workbench recordings" not in out
    assert "`nexus-workbench sample`" in out
    assert setup_cmd.LOCAL_PROMPT in out


def test_idempotent(env: Env) -> None:
    env.add("claude", FAKE_CLAUDE)
    env.add("codex", FAKE_CODEX)
    env.skill("workbench-review")
    assert run()[0] == 0
    first = len(env.changing_calls())
    claude_cfg = env.claude_config()
    skill_dir = setup_cmd.claude_skills_dir() / "workbench-review"
    mtime = (skill_dir / "SKILL.md").stat().st_mtime_ns
    code, out, _ = run()
    assert code == 0
    assert len(env.changing_calls()) == first  # nothing new
    assert env.claude_config() == claude_cfg
    assert (skill_dir / "SKILL.md").stat().st_mtime_ns == mtime
    assert "Claude Code: already registered" in out
    assert "Codex: already registered" in out
    assert "1 unchanged" in out


def test_replaces_a_different_claude_entry(env: Env) -> None:
    env.add("claude", FAKE_CLAUDE)
    cfg = setup_cmd.claude_config_file()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        json.dumps({"mcpServers": {"nexus": {"type": "stdio", "command": "uvx", "args": []}}})
    )
    code, out, _ = run(agent="claude")
    assert code == 0
    changing = env.changing_calls()
    assert changing[0][:3] == ["claude", "mcp", "remove"]
    assert changing[1][:3] == ["claude", "mcp", "add"]
    assert env.claude_config()["mcpServers"]["nexus"]["command"] == persistent_command()
    assert "updated" in out


def test_api_url_is_passed_to_the_server(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.add("claude", FAKE_CLAUDE)
    env.add("codex", FAKE_CODEX)
    monkeypatch.setenv("NEXUS_API_URL", "https://staging.test.invalid")
    monkeypatch.setenv("NEXUS_TOKEN", make_token())
    assert run()[0] == 0
    entry = env.claude_config()["mcpServers"]["nexus"]
    assert entry["env"] == {"NEXUS_API_URL": "https://staging.test.invalid"}
    assert env.codex_state()["nexus"]["env"] == {"NEXUS_API_URL": "https://staging.test.invalid"}
    # Second run is still a no-op with env in the comparison.
    before = len(env.changing_calls())
    assert run()[0] == 0
    assert len(env.changing_calls()) == before


def test_ephemeral_run_installs_with_uv(env: Env) -> None:
    env.add("uv", FAKE_UV)
    env.add("claude", FAKE_CLAUDE)
    prefix = env.uv_cache / "archive-v0" / "abc123"
    code, out, err = run(agent="claude", prefix=str(prefix))
    assert code == 0, err
    assert ["uv", "tool", "install", "--upgrade", setup_cmd.install_spec()] in env.calls()
    assert ["uv", "tool", "dir", "--bin"] in env.calls()
    exe = str(env.uv_bin / "nexus-workbench")
    assert env.claude_config()["mcpServers"]["nexus"]["command"] == exe
    assert "installed with uv tool" in out


def test_ephemeral_dry_run_does_not_install(env: Env) -> None:
    env.add("uv", FAKE_UV)
    env.add("claude", FAKE_CLAUDE)
    prefix = env.uv_cache / "archive-v0" / "abc123"
    code, out, _ = run(agent="claude", prefix=str(prefix), dry_run=True)
    assert code == 0
    assert "would run: " in out and "tool install --upgrade nexus-workbench" in out
    assert env.changing_calls() == []
    assert not env.uv_bin.exists()


def test_ephemeral_install_failure_is_explained(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_cmd, "running_version", lambda: "1.2.3")
    env.add("uv", "import sys\nprint('boom', file=sys.stderr)\nsys.exit(1)\n")
    env.add("claude", FAKE_CLAUDE)
    code, _, err = run(prefix=str(env.root / "c" / "archive-v0" / "x"))
    assert code == 1
    assert "uv tool install nexus-workbench==1.2.3" in err
    assert "boom" in err
    assert "development build" not in err


def test_install_pins_the_running_version(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_cmd, "running_version", lambda: "1.2.3")
    env.add("uv", FAKE_UV)
    env.add("claude", FAKE_CLAUDE)
    code, _, err = run(agent="claude", prefix=str(env.uv_cache / "archive-v0" / "p"))
    assert code == 0, err
    installs = [c for c in env.calls() if c[1:3] == ["tool", "install"]]
    assert installs == [["uv", "tool", "install", "--upgrade", "nexus-workbench==1.2.3"]]


def test_running_version_comes_from_package_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_cmd.metadata, "version", lambda name: "9.8.7")
    assert setup_cmd.running_version() == "9.8.7"
    assert setup_cmd.install_spec() == "nexus-workbench==9.8.7"

    def missing(name: str) -> str:
        raise setup_cmd.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(setup_cmd.metadata, "version", missing)
    assert setup_cmd.running_version() == __version__


@pytest.mark.parametrize(
    ("version", "local"),
    [("0.1.0.dev0", True), ("1.0.0+abc", True), ("1.0.0", False), ("1.0.0rc1", False)],
)
def test_is_local_build(version: str, local: bool) -> None:
    assert setup_cmd.is_local_build(version) is local


UV_UNSATISFIABLE = r"""
import sys
err = sys.stderr
print("Resolved 0 packages in 12ms", file=err)
print("  × No solution found when resolving dependencies:", file=err)
print("  ╰─▶ Because nexus-workbench was not found in the package registry and you", file=err)
print("      require nexus-workbench==0.1.0.dev0, we can conclude that your", file=err)
print("      requirements are unsatisfiable.", file=err)
sys.exit(1)
"""


def test_dev_build_install_failure_says_to_use_the_wheel(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(setup_cmd, "running_version", lambda: "0.1.0.dev0")
    env.add("uv", UV_UNSATISFIABLE)
    env.add("claude", FAKE_CLAUDE)
    code, _, err = run(prefix=str(env.root / "c" / "archive-v0" / "x"))
    assert code == 1
    assert "development build (0.1.0.dev0)" in err
    assert "uv tool install <path-to-wheel>" in err
    assert "nexus-workbench setup" in err
    assert "UV_FIND_LINKS" in err
    # The whole uv message, not only its last line.
    assert "No solution found" in err
    assert "we can conclude that your requirements are unsatisfiable." in err


# -- failure text ----------------------------------------------------------------------


def _done(stderr: str = "", stdout: str = "", code: int = 1) -> Any:
    import subprocess

    return subprocess.CompletedProcess(["x"], code, stdout=stdout, stderr=stderr)


def test_failure_text_keeps_the_error_lines() -> None:
    text = setup_cmd._failure_text(
        _done("noise 1\nnoise 2\nerror: thing went wrong\n  because of this\nand that.\n")
    )
    assert text == "exit code 1: error: thing went wrong because of this and that."


def test_failure_text_without_markers_keeps_the_last_lines() -> None:
    lines = "\n".join(f"line {i}" for i in range(10))
    text = setup_cmd._failure_text(_done(lines))
    assert text == "exit code 1: line 5 line 6 line 7 line 8 line 9"


def test_failure_text_is_capped_and_one_line() -> None:
    text = setup_cmd._failure_text(_done("error: " + "x" * 5000 + "\n\x1b[31mred\n"))
    assert len(text) <= setup_cmd.FAILURE_TEXT_LIMIT + len("exit code 1: ")
    assert text.endswith("…")
    assert "\n" not in text and "\x1b" not in text


def test_failure_text_shows_home_as_tilde(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "someone"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    text = setup_cmd._failure_text(_done(f"error: no file {home}/dist/x.whl\nnot {home}else/y\n"))
    assert str(home) + "/" not in text
    assert "~/dist/x.whl" in text
    assert f"{home}else/y" in text  # a different folder that only starts the same


def test_failure_text_falls_back_to_stdout_and_says_when_not_started() -> None:
    assert setup_cmd._failure_text(_done(stdout="error: on stdout")) == (
        "exit code 1: error: on stdout"
    )
    assert setup_cmd._failure_text(_done()) == "exit code 1"
    assert setup_cmd._failure_text(None) == "it could not be started"


def _fail_on(
    monkeypatch: pytest.MonkeyPatch, words: tuple[str, ...], error: type[Exception]
) -> None:
    """Commands holding ``words`` time out or cannot start; the others run."""
    real = subprocess.run

    def fake(argv: list[str], **kw: Any) -> Any:
        if words == tuple(argv[1 : 1 + len(words)]):
            raise error(argv, kw["timeout"]) if error is subprocess.TimeoutExpired else error()
        return real(argv, **kw)

    monkeypatch.setattr(setup_cmd.subprocess, "run", fake)


@pytest.mark.parametrize(
    ("error", "why"),
    [
        (subprocess.TimeoutExpired, "did not finish within 300 seconds"),
        (PermissionError, "could not be started"),
    ],
)
@pytest.mark.parametrize(
    ("agent", "words"),
    [
        ("claude", ("tool", "install")),  # uv
        ("claude", ("mcp", "add")),
        ("claude", ("mcp", "remove")),
        ("codex", ("mcp", "add")),
    ],
)
def test_a_command_that_never_ran_makes_setup_fail(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    words: tuple[str, ...],
    error: type[Exception],
    why: str,
) -> None:
    env.add("uv", FAKE_UV)
    env.add("claude", FAKE_CLAUDE)
    env.add("codex", FAKE_CODEX)
    prefix = str(env.uv_cache / "archive-v0" / "abc123") if words[0] == "tool" else None
    if words == ("mcp", "remove"):  # only run when an older entry is there
        config = setup_cmd.claude_config_file()
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"mcpServers": {"nexus": {"command": "/old"}}}))
    if words[0] == "tool":  # an earlier install is there, so only the exit code can tell
        env.uv_bin.mkdir()
        (env.uv_bin / "nexus-workbench").write_text("old")
    _fail_on(monkeypatch, words, error)

    code, out, err = run(agent=agent, prefix=prefix, dry_run=True)
    assert code == 0, err
    assert " ".join(words) in out

    code, out, err = run(agent=agent, prefix=prefix)
    assert code == 1
    program = "uv" if words[0] == "tool" else agent
    assert f"{env.bin / program} {' '.join(words)}" in err
    assert why in err
    assert "registered (user scope)" not in out


def test_uses_uv_from_env_var(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    hidden = env.root / "hidden"
    hidden.mkdir()
    (hidden / "uv").write_text(f"#!{sys.executable}\n{FAKE_UV}")
    (hidden / "uv").chmod(0o755)
    monkeypatch.setenv("UV", str(hidden / "uv"))
    env.add("claude", FAKE_CLAUDE)
    code, _, err = run(agent="claude", prefix=str(env.uv_cache / "archive-v0" / "z"))
    assert code == 0, err
    assert ["uv", "tool", "install", "--upgrade", setup_cmd.install_spec()] in env.calls()


def test_missing_agent_is_skipped(env: Env) -> None:
    env.add("codex", FAKE_CODEX)
    code, out, _ = run()
    assert code == 0
    assert "Claude Code: not installed, skipped" in out
    assert "nexus" in env.codex_state()


def test_no_agents_fails(env: Env) -> None:
    code, _, err = run()
    assert code == 1
    assert "was not found" in err


def test_skills_installed_with_marker(env: Env) -> None:
    env.add("claude", FAKE_CLAUDE)
    env.add("codex", FAKE_CODEX)
    env.skill("workbench-review")
    code, out, _ = run()
    assert code == 0
    for root in (setup_cmd.claude_skills_dir(), setup_cmd.codex_skills_dir()):
        target = root / "workbench-review"
        assert (target / "SKILL.md").is_file()
        assert (target / "notes.txt").read_text() == "extra"
        assert (target / ".nexus-workbench").read_text().strip() == __version__
    assert setup_cmd.codex_skills_dir() == env.root / "codex-home" / "skills"
    assert setup_cmd.claude_skills_dir() == env.root / "claude-config" / "skills"


def test_skill_update_replaces_our_own(env: Env) -> None:
    env.add("claude", FAKE_CLAUDE)
    source = env.skill("workbench-review", "v1")
    assert run(agent="claude")[0] == 0
    (source / "SKILL.md").write_text("---\nname: workbench-review\ndescription: t\n---\nv2\n")
    (source / "notes.txt").unlink()
    code, out, _ = run(agent="claude")
    assert code == 0
    target = setup_cmd.claude_skills_dir() / "workbench-review"
    assert "v2" in (target / "SKILL.md").read_text()
    assert not (target / "notes.txt").exists()
    assert "1 updated" in out


def test_skill_collision_is_skipped(env: Env) -> None:
    env.add("claude", FAKE_CLAUDE)
    env.skill("workbench-review")
    env.skill("workbench-other")
    theirs = setup_cmd.claude_skills_dir() / "workbench-review"
    theirs.mkdir(parents=True)
    (theirs / "SKILL.md").write_text("somebody else's skill")
    code, out, err = run(agent="claude")
    assert code == 0
    assert (theirs / "SKILL.md").read_text() == "somebody else's skill"
    assert not (theirs / ".nexus-workbench").exists()
    assert "skipped skill `workbench-review`" in err
    assert "not installed by nexus-workbench" in err
    assert (setup_cmd.claude_skills_dir() / "workbench-other" / "SKILL.md").exists()
    assert "1 collision" in out and "1 installed" in out


def test_empty_packaged_skills_dir(tmp_path: Path) -> None:
    empty = tmp_path / "_skills"
    empty.mkdir()
    (empty / ".gitkeep").write_text("")
    assert setup_cmd.list_skills(empty) == []
    assert setup_cmd.list_skills(None) == []
    assert setup_cmd.list_skills(tmp_path / "missing") == []


def test_source_checkout_skills_dir_exists() -> None:
    found = setup_cmd.packaged_skills_dir()
    assert found is not None and found.is_dir()


# -- login step ------------------------------------------------------------------------------


def test_login_runs_when_signed_out(env: Env) -> None:
    env.add("claude", FAKE_CLAUDE)
    calls: list[Any] = []
    code, out, _ = run(
        agent="claude",
        no_login=False,
        login=lambda client, scopes: calls.append((client, scopes)) or 0,
    )
    assert code == 0
    assert len(calls) == 1
    assert calls[0][0].api_base == PRODUCTION_API_BASE
    assert calls[0][1] == setup_cmd.REVIEW_SCOPES
    assert "Signed in to Workbench" in out
    assert "nexus-workbench login" not in out.split("Summary")[1]
    assert "list my Workbench recordings" in out
    assert setup_cmd.LOCAL_PROMPT not in out


def test_login_failure_makes_setup_fail(env: Env) -> None:
    env.add("claude", FAKE_CLAUDE)
    code, out, _ = run(agent="claude", no_login=False, login=lambda client, scopes: 1)
    assert code == 1
    assert "did not finish" in out


def test_no_token_is_a_skipped_step_not_a_failure(env: Env) -> None:
    env.add("claude", FAKE_CLAUDE)
    code, out, err = run(
        agent="claude", no_login=False, login=lambda client, scopes: setup_cmd.LOGIN_SKIPPED
    )
    assert code == 0, err
    assert "did not finish" not in out
    assert "skipped: no token was given" in out
    assert f"run `{REVIEW_LOGIN}` to sign in" in out
    assert out.rstrip().splitlines()[-2].startswith("Next: try the local tools")


def test_noninteractive_setup_without_token_exits_0(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real login callback, no terminal and nothing on stdin: install and register
    succeed, sign-in is skipped, and setup exits 0."""
    from nexus_workbench import cli
    from nexus_workbench.client import LoginNotAvailable

    env.add("claude", FAKE_CLAUDE)

    def unavailable(self: Any, **kwargs: Any) -> Any:
        raise LoginNotAvailable("not yet")

    monkeypatch.setattr(setup_cmd.WorkbenchClient, "cli_login_start", unavailable)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert cli.main(["setup", "--agent", "claude"]) == 0


def test_errors_come_after_buffered_output(env: Env) -> None:
    """Piped, stdout is buffered: an error must not jump ahead of the steps before it."""
    order: list[str] = []

    class Buffered(io.StringIO):
        pending = ""

        def write(self, text: str) -> int:
            self.pending += text
            return len(text)

        def flush(self) -> None:
            order.extend(line for line in self.pending.splitlines() if line.strip())
            self.pending = ""

    class Unbuffered(io.StringIO):
        def write(self, text: str) -> int:
            order.extend(line for line in text.splitlines() if line.strip())
            return len(text)

    code = setup_cmd.run_setup(
        setup_cmd.SetupOptions(agent="claude", no_login=True, yes=True),
        login=lambda client, scopes: pytest.fail("login should not run"),
        out=Buffered(),
        err=Unbuffered(),
        prefix=sys.prefix,
    )
    assert code == 1
    assert order.index("1. Install") < order.index("2. Register the MCP server")
    assert "was not found on this computer" in order[-1]


class _TTY(io.StringIO):
    """A terminal that fails the test if anything reads from it."""

    def isatty(self) -> bool:
        return True

    def read(self, *args: Any) -> str:
        pytest.fail("setup read from stdin")

    def readline(self, *args: Any) -> str:
        pytest.fail("setup read from stdin")


def test_setup_asks_nothing_before_step_1(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """Running setup is the consent: in a terminal, without --yes, nothing is read before the
    first step. (The old "Continue? [Y/n]" prompt turns this red.)"""
    env.add("claude", FAKE_CLAUDE)
    asked: list[str] = []

    def no_input(text: str = "") -> str:
        asked.append(text)
        raise EOFError

    monkeypatch.setattr("builtins.input", no_input)
    out, err = io.StringIO(), io.StringIO()
    code = setup_cmd.run_setup(
        setup_cmd.SetupOptions(agent="claude", no_login=True, yes=False),
        login=lambda client, scopes: pytest.fail("login should not run"),
        out=out,
        err=err,
        stdin=_TTY(),
        prefix=sys.prefix,
    )
    assert asked == []
    assert code == 0, err.getvalue()
    lines = out.getvalue().splitlines()
    assert lines[0].startswith("Setup adds the Workbench MCP server")
    assert lines[1] == "1. Install"
    assert "cancelled" not in err.getvalue()


def test_yes_is_still_accepted(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    from nexus_workbench import cli

    env.add("claude", FAKE_CLAUDE)
    assert cli.main(["setup", "--agent", "claude", "--yes", "--no-login", "--dry-run"]) == 0
    assert cli.main(["setup", "--agent", "claude", "-y", "--no-login", "--dry-run"]) == 0
    assert env.changing_calls() == []


def test_cli_setup_signs_in_with_the_review_scopes(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_workbench import cli
    from nexus_workbench import scopes as sc

    env.add("claude", FAKE_CLAUDE)
    asked: list[tuple[str, ...]] = []

    def fake_login(client: Any, **kwargs: Any) -> int:
        asked.append(kwargs["scopes"])
        return setup_cmd.LOGIN_SKIPPED

    monkeypatch.setattr(cli, "do_login", fake_login)
    assert cli.main(["setup", "--agent", "claude"]) == 0
    assert asked == [(sc.READ, sc.DETAIL, sc.MARKS_WRITE, sc.TASKS_WRITE)]
    assert asked[0] == setup_cmd.REVIEW_SCOPES


def test_cli_login_without_scope_still_asks_for_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus_workbench import cli
    from nexus_workbench import scopes as sc

    asked: list[tuple[str, ...]] = []

    def fake_login(client: Any, **kwargs: Any) -> int:
        asked.append(kwargs["scopes"])
        return 0

    monkeypatch.setattr(cli, "do_login", fake_login)
    assert cli.main(["login"]) == 0
    assert asked == [(sc.READ,)]


def _login_granting(granted: list[str]) -> Any:
    def login(client: Any, scopes: tuple[str, ...]) -> int:
        auth.save_token(client.api_base, make_token(), scopes=granted)
        return 0

    return login


def test_narrowed_grant_says_what_the_agent_cannot_do(env: Env) -> None:
    env.add("claude", FAKE_CLAUDE)
    code, out, err = run(agent="claude", no_login=False, login=_login_granting(["read", "detail"]))
    assert code == 0, err
    assert (
        "This token cannot propose or withdraw marks or give review tasks: this workspace may "
        "not take agent writes yet, or they were unticked on the approve page." in out
    )
    assert "did not finish" not in out
    assert "Signed in without: marks:write, tasks:write" in out


def test_full_grant_prints_no_cannot_sentence(env: Env) -> None:
    env.add("claude", FAKE_CLAUDE)
    code, out, _ = run(
        agent="claude", no_login=False, login=_login_granting(list(setup_cmd.REVIEW_SCOPES))
    )
    assert code == 0
    assert "cannot" not in out


def test_cannot_sentence_without_detail_names_no_write_reason() -> None:
    assert setup_cmd.cannot_sentence(["detail"]) == (
        "This token cannot read per-epoch and per-event detail."
    )


def _run_signed_in(
    env: Env, monkeypatch: pytest.MonkeyPatch, *, answer: str | None, stdin: Any
) -> tuple[int, str, list[str], list[tuple[str, ...]]]:
    env.add("claude", FAKE_CLAUDE)
    auth.save_token(PRODUCTION_API_BASE, make_token(), scopes=["read"])
    prompts: list[str] = []
    logins: list[tuple[str, ...]] = []

    def fake_input(text: str = "") -> str:
        prompts.append(text)
        if answer is None:
            pytest.fail("setup asked without a terminal")
        return answer

    def login(client: Any, scopes: tuple[str, ...]) -> int:
        logins.append(scopes)
        return 0

    monkeypatch.setattr("builtins.input", fake_input)
    out, err = io.StringIO(), io.StringIO()
    code = setup_cmd.run_setup(
        setup_cmd.SetupOptions(agent="claude"),
        login=login,
        out=out,
        err=err,
        stdin=stdin,
        prefix=sys.prefix,
    )
    return code, out.getvalue(), prompts, logins


def test_read_only_token_leads_to_a_sign_in_again_offer(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, out, prompts, logins = _run_signed_in(env, monkeypatch, answer="", stdin=_TTY())
    assert code == 0
    assert len(prompts) == 1
    assert "This token cannot" in prompts[0]
    assert prompts[0].endswith("Sign in again to ask for it? [Y/n] ")
    assert logins == [setup_cmd.REVIEW_SCOPES]
    assert "already signed in" not in out


def test_declined_offer_keeps_the_token(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    code, out, prompts, logins = _run_signed_in(env, monkeypatch, answer="n", stdin=_TTY())
    assert code == 0
    assert len(prompts) == 1
    assert logins == []
    assert "already signed in. This token cannot" in out
    assert "nexus-workbench login --scope detail --scope marks:write --scope tasks:write" in out


def test_no_terminal_skips_the_offer(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    code, out, prompts, logins = _run_signed_in(
        env, monkeypatch, answer=None, stdin=io.StringIO("")
    )
    assert code == 0
    assert prompts == [] and logins == []
    assert "already signed in. This token cannot" in out


def test_signed_in_with_review_scopes_is_not_offered(env: Env) -> None:
    env.add("claude", FAKE_CLAUDE)
    auth.save_token(PRODUCTION_API_BASE, make_token(), scopes=list(setup_cmd.REVIEW_SCOPES))
    code, out, _ = run(agent="claude", no_login=False)
    assert code == 0
    assert "already signed in" in out
    assert "cannot" not in out


def test_config_dir_override_reaches_the_server(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.add("claude", FAKE_CLAUDE)
    monkeypatch.setenv("NEXUS_WORKBENCH_CONFIG_DIR", "/somewhere/creds")
    assert run(agent="claude")[0] == 0
    entry = env.claude_config()["mcpServers"]["nexus"]
    assert entry["env"] == {"NEXUS_WORKBENCH_CONFIG_DIR": "/somewhere/creds"}


def test_login_skipped_when_signed_in(env: Env) -> None:
    env.add("claude", FAKE_CLAUDE)
    auth.save_token(PRODUCTION_API_BASE, make_token())
    code, out, _ = run(agent="claude", no_login=False)
    assert code == 0
    assert "already signed in" in out


def test_cli_setup_entry(env: Env, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from nexus_workbench import cli

    env.add("codex", FAKE_CODEX)
    assert cli.main(["setup", "--agent", "codex", "--no-login", "--dry-run"]) == 0
    assert "codex mcp add nexus" in capsys.readouterr().out
    assert env.changing_calls() == []


# -- no bare login after setup -------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "hint"),
    [
        ({"no_login": True}, True),
        ({"no_login": False, "login": lambda client, scopes: setup_cmd.LOGIN_SKIPPED}, True),
        ({"no_login": False, "dry_run": True}, True),
        ({"no_login": False, "login": _login_granting(["read", "detail"])}, False),
    ],
    ids=["no-login", "no-token", "dry-run", "narrowed"],
)
def test_setup_hints_never_recommend_a_bare_login(
    env: Env, kwargs: dict[str, Any], hint: bool
) -> None:
    env.add("claude", FAKE_CLAUDE)
    code, out, err = run(agent="claude", **kwargs)
    assert code == 0, err
    assert "nexus-workbench login`" not in out + err
    assert (REVIEW_LOGIN in out) is hint


def test_connect_skill_never_recommends_a_bare_login() -> None:
    skill = Path(__file__).resolve().parents[1] / "skills" / "connect-workbench" / "SKILL.md"
    text = skill.read_text()
    assert BARE_LOGIN not in text
    assert REVIEW_LOGIN in text


def test_unreadable_token_after_login_is_reported(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.add("claude", FAKE_CLAUDE)
    answers = iter([(None, None), (None, "could not read the saved token")])
    monkeypatch.setattr(setup_cmd, "_stored", lambda api_base: next(answers))
    code, out, err = run(agent="claude", no_login=False, login=lambda client, scopes: 0)
    assert code == 0, err
    assert "could not read the saved token" in err


# -- skills a setting hides, and stale copies ---------------------------------------------


def _install_skills(root: Path) -> list[str]:
    runner = setup_cmd.Runner(dry_run=False, out=io.StringIO())
    skills = setup_cmd.list_skills(setup_cmd.packaged_skills_dir())
    for skill in skills:
        setup_cmd.install_skill(runner, skill, root)
    return [s.name for s in skills]


def _overrides(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"skillOverrides": value}))


def test_report_names_the_skills_a_setting_hides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    root = setup_cmd.claude_skills_dir()
    names = _install_skills(root)
    assert setup_cmd.skills_report("claude") == [f"Skills: {len(names)} of {len(names)} in {root}"]
    settings = root.parent / "settings.json"
    _overrides(
        settings,
        {
            "signal-qc": "off",
            "scorer-agreement": "user-invocable-only",
            "prereg": "name-only",
            "someone-elses": "off",
        },
    )
    line = setup_cmd.skills_report("claude")[-1]
    assert f"2 of {len(names)} skills are hidden" in line and str(settings) in line
    assert "scorer-agreement, signal-qc" in line
    assert "prereg" not in line and "someone-elses" not in line
    # A project setting is stronger than the user's.
    _overrides(tmp_path / ".claude" / "settings.json", {"signal-qc": "on"})
    assert "1 of" in setup_cmd.skills_report("claude")[-1]


@pytest.mark.parametrize("text", ["not json", "[]", '{"skillOverrides": ["signal-qc"]}'])
def test_odd_settings_are_ignored(text: str) -> None:
    path = setup_cmd.claude_skills_dir().parent / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    assert setup_cmd.hidden_claude_skills(["signal-qc"]) == {}


def test_report_says_when_skill_copies_are_old_or_absent() -> None:
    root = setup_cmd.claude_skills_dir()
    assert "none from setup" in setup_cmd.skills_report("claude")[0]
    _install_skills(root)
    (root / "signal-qc" / setup_cmd.MARKER).write_text("0.1.0\n")
    assert "from version 0.1.0" in setup_cmd.skills_report("claude")[1]


def test_update_command_is_not_the_one_a_pinned_install_ignores() -> None:
    """setup installs ``nexus-workbench==X``; ``uv tool upgrade`` keeps that pin forever."""
    root = Path(__file__).resolve().parents[1]
    files = [
        root / "README.md",
        root / "SECURITY.md",
        root / "llms-install.md",
        *root.glob("docs/**/*.md"),
        *root.glob("src/**/*.py"),
        *root.glob("skills/*/SKILL.md"),
    ]
    for path in files:
        assert "uv tool upgrade nexus-workbench" not in path.read_text(encoding="utf-8"), path
