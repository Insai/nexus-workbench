"""``nexus-workbench setup``: install, register the MCP server, install skills, sign in.

After ``uvx nexus-workbench setup`` both agents start the server from an
absolute path, so it keeps working in new terminals and when the agent starts
it without the user's shell PATH.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import Any, TextIO

from . import __version__, auth
from . import scopes as sc
from .client import (
    ENV_ALLOW_INSECURE_LOCAL,
    ENV_API_URL,
    WorkbenchClient,
    WorkbenchError,
    safe_text,
)

PACKAGE = "nexus-workbench"
SERVER_NAME = "nexus"
MARKER = ".nexus-workbench"
AGENTS = ("claude", "codex")
AGENT_LABELS = {"claude": "Claude Code", "codex": "Codex"}
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
COMMAND_TIMEOUT = 300
#: The login callback returns this when no token was given (cancelled, or no input).
#: That is a skipped step, not a failure.
LOGIN_SKIPPED = 3
#: The first thing to ask the agent when there is no sign-in yet.
LOCAL_PROMPT = "Check the signal quality of ./nexus-sample/sample_night.edf"
FAILURE_LINES = 5
FAILURE_TEXT_LIMIT = 600
_FAILURE_MARKERS = ("error", "not found", "×", "unsatisfiable", "no solution")
_LINE_DECORATION = " \t×│╰├─▶┬┴"


class SetupError(Exception):
    """A setup step failed. The message says what to do next."""


# ---------------------------------------------------------------------------
# Running commands
# ---------------------------------------------------------------------------


@dataclass
class Runner:
    """Runs external commands, or only prints them in a dry run."""

    dry_run: bool
    out: TextIO = field(default_factory=lambda: sys.stdout)

    def query(self, argv: list[str]) -> subprocess.CompletedProcess[str] | None:
        """A read-only command. Runs even in a dry run. Returns None if it cannot start."""
        try:
            return self._run(argv)
        except (OSError, subprocess.SubprocessError):
            return None

    def change(self, argv: list[str]) -> subprocess.CompletedProcess[str] | None:
        """A command that changes something. Printed, not run, in a dry run.

        Returns None only in a dry run. Raises SetupError when the command cannot start or
        does not finish in time.
        """
        if self.dry_run:
            print(f"  would run: {shlex.join(argv)}", file=self.out)
            return None
        try:
            return self._run(argv)
        except subprocess.TimeoutExpired:
            why = f"did not finish within {COMMAND_TIMEOUT} seconds"
        except (OSError, subprocess.SubprocessError):
            why = "could not be started"
        raise SetupError(
            f"`{shlex.join(argv)}` {why}. Run it yourself to see why, then run setup again."
        )

    def _run(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - argv is built here, never from a shell string
            argv, capture_output=True, text=True, timeout=COMMAND_TIMEOUT, check=False
        )

    def say(self, text: str) -> None:
        print(text, file=self.out)


def _uv_executable() -> str | None:
    """uv sets ``UV`` to its own path for processes it starts; else look on PATH."""
    candidate = os.environ.get("UV")
    if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
        return candidate
    return shutil.which("uv")


def home_as_tilde(text: str) -> str:
    """``text`` with the home folder written as ``~``, so messages do not name the user."""
    homes: set[str] = set()
    try:
        home = Path.home()
    except (RuntimeError, OSError):
        return text
    for candidate in (str(home), os.path.realpath(home)):
        if candidate and candidate not in ("/", "\\"):
            homes.add(candidate.rstrip("/\\"))
    for candidate in sorted(homes, key=len, reverse=True):
        text = re.sub(re.escape(candidate) + r"(?![\w.-])", "~", text)
    return text


def _failure_text(result: subprocess.CompletedProcess[str] | None) -> str:
    """Exit code plus the lines of the tool's output that say what went wrong, on one line.

    Tools such as uv wrap one message over several lines and end with a fragment like
    "unsatisfiable.", so the last line alone says nothing. This keeps the lines from the
    first one that looks like an error (or the last few), joins them, and caps the length.
    """
    if result is None:
        return "it could not be started"
    output = result.stderr.strip() if result.stderr and result.stderr.strip() else result.stdout
    lines = [line.strip(_LINE_DECORATION) for line in (output or "").splitlines()]
    lines = [line for line in lines if line]
    start = next(
        (
            i
            for i, line in enumerate(lines)
            if any(marker in line.lower() for marker in _FAILURE_MARKERS)
        ),
        max(0, len(lines) - FAILURE_LINES),
    )
    detail = " ".join(" ".join(lines[start : start + FAILURE_LINES]).split())
    detail = safe_text(home_as_tilde(detail), limit=None)
    if len(detail) > FAILURE_TEXT_LIMIT:
        detail = detail[: FAILURE_TEXT_LIMIT - 1].rstrip() + "…"
    return f"exit code {result.returncode}" + (f": {detail}" if detail else "")


# ---------------------------------------------------------------------------
# Step 1: a persistent install
# ---------------------------------------------------------------------------


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def uv_cache_dir(runner: Runner, uv: str | None) -> Path | None:
    configured = os.environ.get("UV_CACHE_DIR")
    if configured:
        return Path(configured).expanduser()
    if not uv:
        return None
    result = runner.query([uv, "cache", "dir"])
    if result is None or result.returncode != 0 or not result.stdout.strip():
        return None
    return Path(result.stdout.strip().splitlines()[-1])


def is_ephemeral(prefix: str, cache_dir: Path | None) -> bool:
    """True when this copy runs from uv's cache (``uvx`` / ``uv tool run``), which uv may delete."""
    resolved = Path(prefix).resolve()
    if cache_dir is not None and _is_relative_to(resolved, cache_dir.expanduser().resolve()):
        return True
    # uvx environments live in <cache>/archive-v0/<hash>.
    return "archive-v0" in resolved.parts


def running_entry_point() -> tuple[str, list[str]]:
    """The absolute command that starts this copy's MCP server."""
    argv0 = sys.argv[0] if sys.argv else ""
    names = {f"{PACKAGE}{EXE_SUFFIX}", f"nexus{EXE_SUFFIX}"}
    if argv0 and Path(argv0).name in names:
        found = Path(argv0) if Path(argv0).exists() else Path(shutil.which(argv0) or argv0)
        if found.exists():
            sibling = found.parent / f"{PACKAGE}{EXE_SUFFIX}"
            path = sibling if sibling.exists() else found
            return os.path.abspath(path), ["mcp"]
    script = Path(sys.executable).parent / f"{PACKAGE}{EXE_SUFFIX}"
    if script.exists():
        return str(script.absolute()), ["mcp"]
    return os.path.abspath(sys.executable), ["-m", "nexus_workbench", "mcp"]


@dataclass
class ServerCommand:
    command: str
    args: list[str]
    note: str


def running_version() -> str:
    """The version of the copy that is running, from the installed package's metadata."""
    try:
        return metadata.version(PACKAGE)
    except metadata.PackageNotFoundError:
        return __version__


def is_local_build(version: str) -> bool:
    """True for a development or local build (``.dev``, ``+local``) that no index publishes."""
    return ".dev" in version or "+" in version


def install_spec(version: str | None = None) -> str:
    """The requirement uv installs: this exact version, so setup installs what is running."""
    return f"{PACKAGE}=={version or running_version()}"


def ensure_persistent_install(runner: Runner, *, prefix: str | None = None) -> ServerCommand:
    uv = _uv_executable()
    cache = uv_cache_dir(runner, uv)
    if not is_ephemeral(prefix or sys.prefix, cache):
        command, args = running_entry_point()
        return ServerCommand(command, args, "already installed")

    if not uv:
        uvx = shutil.which("uvx")
        if uvx:
            return ServerCommand(
                os.path.abspath(uvx),
                [PACKAGE, "mcp"],
                "uv was not found, so the server will start through uvx each time",
            )
        raise SetupError(
            "This copy is temporary and uv was not found to install it. "
            f"Install uv, then run: uv tool install {PACKAGE}"
        )

    version = running_version()
    spec = install_spec(version)
    result = runner.change([uv, "tool", "install", "--upgrade", spec])
    if result is not None and result.returncode != 0:
        if is_local_build(version):
            raise SetupError(
                f"Installing {spec} with uv failed ({_failure_text(result)}). "
                f"This is a development build ({version}), and package indexes do not have "
                "development builds. Install it from the wheel file instead: "
                "`uv tool install <path-to-wheel>`, then run `nexus-workbench setup`. "
                "Or point uv at the folder holding the wheel with UV_FIND_LINKS=<folder>."
            )
        raise SetupError(
            f"Installing {spec} with uv failed ({_failure_text(result)}). "
            f"Run `uv tool install {spec}` yourself to see why, then run setup again."
        )
    bin_result = runner.query([uv, "tool", "dir", "--bin"])
    if bin_result is None or bin_result.returncode != 0 or not bin_result.stdout.strip():
        raise SetupError(
            "Could not find where uv puts installed commands. Run `uv tool dir --bin` to check."
        )
    exe = Path(bin_result.stdout.strip().splitlines()[-1]) / f"{PACKAGE}{EXE_SUFFIX}"
    if not runner.dry_run and not exe.exists():
        raise SetupError(
            f"uv reported success, but {exe} does not exist. "
            "Run `uv tool list` to check the install."
        )
    return ServerCommand(str(exe), ["mcp"], "installed with uv tool")


# ---------------------------------------------------------------------------
# Step 2: register the MCP server
# ---------------------------------------------------------------------------


def server_env() -> dict[str, str]:
    """Settings the server needs that the agent would not pass on. Never the token."""
    env: dict[str, str] = {}
    for key in (ENV_API_URL, ENV_ALLOW_INSECURE_LOCAL, auth.ENV_CONFIG_DIR):
        value = os.environ.get(key)
        if value:
            env[key] = value
    return env


def claude_config_file() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else Path.home()) / ".claude.json"


def claude_skills_dir() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else Path.home() / ".claude") / "skills"


def codex_skills_dir() -> Path:
    base = os.environ.get("CODEX_HOME")
    return (Path(base).expanduser() if base else Path.home() / ".codex") / "skills"


def claude_registration() -> dict[str, Any] | None:
    """The user-scope ``nexus`` entry Claude Code holds, read from its config file."""
    path = claude_config_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    entry = servers.get(SERVER_NAME) if isinstance(servers, dict) else None
    return entry if isinstance(entry, dict) else None


def codex_registration(runner: Runner, codex: str) -> dict[str, Any] | None:
    result = runner.query([codex, "mcp", "get", SERVER_NAME, "--json"])
    if result is None or result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return None
    transport = data.get("transport") if isinstance(data, dict) else None
    if not isinstance(transport, dict):
        return None
    return {
        "type": transport.get("type"),
        "command": transport.get("command"),
        "args": transport.get("args") or [],
        "env": transport.get("env") or {},
    }


def matches(entry: dict[str, Any] | None, cmd: ServerCommand, env: dict[str, str]) -> bool:
    if not entry:
        return False
    return (
        entry.get("type", "stdio") == "stdio"
        and entry.get("command") == cmd.command
        and list(entry.get("args") or []) == cmd.args
        and dict(entry.get("env") or {}) == env
    )


def register_claude(runner: Runner, claude: str, cmd: ServerCommand) -> str:
    env = server_env()
    existing = claude_registration()
    if matches(existing, cmd, env):
        return "already registered"
    env_args = [arg for key, value in env.items() for arg in ("-e", f"{key}={value}")]
    add = [
        claude,
        "mcp",
        "add",
        "--scope",
        "user",
        SERVER_NAME,
        *env_args,
        "--",
        cmd.command,
        *cmd.args,
    ]
    remove = [claude, "mcp", "remove", "--scope", "user", SERVER_NAME]
    if existing is not None:
        result = runner.change(remove)
        if result is not None and result.returncode != 0:
            raise SetupError(
                f"Could not replace the old `{SERVER_NAME}` entry in Claude Code "
                f"({_failure_text(result)}). Run `{shlex.join(remove)}`, then run setup again."
            )
    result = runner.change(add)
    if result is not None and result.returncode != 0:
        if "already exists" in (result.stderr + result.stdout):
            runner.change(remove)
            result = runner.change(add)
        if result is not None and result.returncode != 0:
            raise SetupError(
                f"Claude Code did not accept the server ({_failure_text(result)}). "
                f"Run `{shlex.join(add)}` to see why."
            )
    return "updated" if existing is not None else "registered"


def register_codex(runner: Runner, codex: str, cmd: ServerCommand) -> str:
    env = server_env()
    existing = codex_registration(runner, codex)
    if matches(existing, cmd, env):
        return "already registered"
    env_args = [arg for key, value in env.items() for arg in ("--env", f"{key}={value}")]
    # `codex mcp add` replaces an entry with the same name.
    add = [codex, "mcp", "add", SERVER_NAME, *env_args, "--", cmd.command, *cmd.args]
    result = runner.change(add)
    if result is not None and result.returncode != 0:
        raise SetupError(
            f"Codex did not accept the server ({_failure_text(result)}). "
            f"Run `{shlex.join(add)}` to see why."
        )
    return "updated" if existing is not None else "registered"


# ---------------------------------------------------------------------------
# Step 3: skills
# ---------------------------------------------------------------------------


def packaged_skills_dir() -> Path | None:
    """Skills in the wheel (``nexus_workbench/_skills``), else a source checkout's ``skills/``."""
    here = Path(__file__).resolve().parent
    packaged = here / "_skills"
    if packaged.is_dir():
        return packaged
    repo = here.parent.parent
    if (repo / "pyproject.toml").is_file() and (repo / "skills").is_dir():
        return repo / "skills"
    return None


def list_skills(source: Path | None) -> list[Path]:
    if source is None or not source.is_dir():
        return []
    return sorted(
        p
        for p in source.iterdir()
        if p.is_dir() and not p.name.startswith(".") and (p / "SKILL.md").is_file()
    )


def _tree(root: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.name != MARKER and "__pycache__" not in path.parts:
            files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def _marker_version(directory: Path) -> str | None:
    marker = directory / MARKER
    if not marker.is_file():
        return None
    try:
        return marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def install_skill(runner: Runner, source: Path, target_root: Path) -> str:
    """Copy one skill directory. Returns "installed", "updated", "unchanged" or "collision"."""
    target = target_root / source.name
    existing_version: str | None = None
    if target.exists():
        existing_version = _marker_version(target)
        if existing_version is None:
            return "collision"
        if existing_version == __version__ and _tree(target) == _tree(source):
            return "unchanged"
    if runner.dry_run:
        runner.say(f"  would write: {target}/ (from {source.name}, with {MARKER})")
        return "updated" if existing_version is not None else "installed"
    target_root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{source.name}-", dir=target_root))
    try:
        shutil.copytree(
            source, staging, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__")
        )
        (staging / MARKER).write_text(__version__ + "\n", encoding="utf-8")
        if target.exists():
            shutil.rmtree(target)
        os.replace(staging, target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return "updated" if existing_version is not None else "installed"


#: ``skillOverrides`` values that keep Claude Code from loading a skill by itself.
HIDDEN_OVERRIDES = {
    "off": "switched off",
    "user-invocable-only": "hidden from the agent",
}


def claude_settings_files() -> list[Path]:
    """Claude Code settings that can hide a skill here, the strongest last."""
    folder = Path.cwd() / ".claude"
    return [
        claude_skills_dir().parent / "settings.json",
        folder / "settings.json",
        folder / "settings.local.json",
    ]


def hidden_claude_skills(names: list[str]) -> dict[str, tuple[str, Path]]:
    """Our skills that Claude Code settings hide: name to (what the setting does, the file).

    A hidden skill fails silently: the agent never sees it and works without its rules.
    """
    found: dict[str, tuple[str, Path]] = {}
    for path in claude_settings_files():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        overrides = data.get("skillOverrides") if isinstance(data, dict) else None
        if not isinstance(overrides, dict):
            continue
        for name in names:
            value = overrides.get(name)
            if not isinstance(value, str):
                continue
            if value in HIDDEN_OVERRIDES:
                found[name] = (HIDDEN_OVERRIDES[value], path)
            else:
                found.pop(name, None)
    return found


def hidden_skills_warning(names: list[str]) -> list[str]:
    """One line per settings file that hides some of our skills, with the fix."""
    by_file: dict[Path, list[str]] = {}
    for name, (_, path) in hidden_claude_skills(names).items():
        by_file.setdefault(path, []).append(name)
    return [
        f"{len(hidden)} of {len(names)} skills are hidden from Claude Code by skillOverrides in "
        f"{path}: {', '.join(sorted(hidden))}. Remove those entries to use them."
        for path, hidden in by_file.items()
    ]


def skills_report(agent: str) -> list[str]:
    """What ``doctor`` says about the skill copies of ``agent``."""
    names = [s.name for s in list_skills(packaged_skills_dir())]
    if not names:
        return []
    root = claude_skills_dir() if agent == "claude" else codex_skills_dir()
    versions = {n: _marker_version(root / n) for n in names}
    ours = [n for n in names if versions[n] is not None]
    if not ours:
        return [
            f"Skills: none from setup in {root}. Run `nexus-workbench setup`, unless you "
            "installed the plugin, which brings its own."
        ]
    lines = [f"Skills: {len(ours)} of {len(names)} in {root}"]
    old = sorted({str(versions[n]) for n in ours if versions[n] != __version__})
    if old or len(ours) < len(names):
        why = f"from version {', '.join(old)}" if old else "not all installed"
        lines.append(
            f"Skills are {why}; this is {__version__}. Run `nexus-workbench setup --no-login`."
        )
    if agent == "claude":
        lines += hidden_skills_warning(ours)
    return lines


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


@dataclass
class SetupOptions:
    agent: str = "all"
    no_login: bool = False
    dry_run: bool = False
    #: Accepted and ignored: setup no longer asks before it starts.
    yes: bool = False


#: What setup signs in with: everything the agent review flow needs, in one approval.
REVIEW_SCOPES: tuple[str, ...] = (sc.READ, sc.DETAIL, sc.MARKS_WRITE, sc.TASKS_WRITE)

#: Called with the client and the scopes to ask for. Returns 0, LOGIN_SKIPPED or a failure.
LoginCallback = Callable[[WorkbenchClient, tuple[str, ...]], int]

INTRO = (
    "Setup adds the Workbench MCP server and skills to your coding agents "
    "and may install nexus-workbench with uv"
)


def _stored(api_base: str) -> tuple[auth.StoredToken | None, str | None]:
    try:
        return auth.load_token(api_base), None
    except (auth.CredentialsError, auth.InvalidTokenError) as exc:
        return None, str(exc)


def missing_review_scopes(granted: tuple[str, ...] | None) -> list[str]:
    """The review-flow scopes ``granted`` lacks; none when the scopes are not known."""
    if granted is None:
        return []
    return [s for s in REVIEW_SCOPES if s not in granted]


def cannot_sentence(missing: list[str]) -> str:
    """What a token without ``missing`` cannot do, as one sentence (from ``scopes.cannot``)."""
    prefix = "This token cannot "
    parts = [sc.cannot(s).removeprefix(prefix).rstrip(".") for s in missing]
    if len(parts) > 1:
        parts = [", ".join(parts[:-1]) + " or " + parts[-1]]
    sentence = prefix + parts[0]
    if all(s in sc.WRITE for s in missing):
        sentence += (
            ": this workspace may not take agent writes yet, or they were unticked on the "
            "approve page"
        )
    return sentence + "."


def _is_terminal(stdin: TextIO) -> bool:
    try:
        return bool(stdin.isatty())
    except (AttributeError, ValueError):
        return False


def _offer_sign_in_again(out: TextIO, stdin: TextIO, missing: list[str]) -> bool:
    """Ask once whether to sign in again for the missing scopes. No terminal: no."""
    if not _is_terminal(stdin):
        return False
    out.flush()
    try:
        answer = input(f"  {cannot_sentence(missing)} Sign in again to ask for it? [Y/n] ")
    except (EOFError, KeyboardInterrupt):
        print(file=out)
        return False
    return answer.strip().lower() in ("", "y", "yes")


@dataclass
class _AfterOut:
    """Writes to ``err`` only after flushing ``out``, so a piped run keeps its order."""

    out: TextIO
    err: TextIO

    def write(self, text: str) -> int:
        self.out.flush()
        return self.err.write(text)

    def flush(self) -> None:
        self.err.flush()


def run_setup(
    options: SetupOptions,
    *,
    login: LoginCallback,
    out: TextIO | None = None,
    err: TextIO | None = None,
    stdin: TextIO | None = None,
    prefix: str | None = None,
) -> int:
    out = out or sys.stdout
    err = _AfterOut(out, err or sys.stderr)
    stdin = stdin or sys.stdin
    runner = Runner(dry_run=options.dry_run, out=out)
    selected = list(AGENTS) if options.agent == "all" else [options.agent]
    summary: list[str] = []
    failed = False

    # Running setup is the consent: say what it does, then do it. Nothing is read first.
    runner.say(INTRO + ("." if options.no_login else ", then signs you in once."))
    if options.dry_run:
        runner.say("Dry run: nothing will be changed.")

    # Step 1
    runner.say("1. Install")
    try:
        cmd = ensure_persistent_install(runner, prefix=prefix)
    except SetupError as exc:
        print(str(exc), file=err)
        return 1
    runner.say(f"  server command: {shlex.join([cmd.command, *cmd.args])} ({cmd.note})")

    # Step 2
    runner.say("2. Register the MCP server")
    available: list[str] = []
    for agent in selected:
        label = AGENT_LABELS[agent]
        exe = shutil.which(agent)
        if not exe:
            runner.say(f"  {label}: not installed, skipped")
            summary.append(f"{label}: not found, skipped")
            continue
        available.append(agent)
        try:
            if agent == "claude":
                state = register_claude(runner, exe, cmd)
            else:
                state = register_codex(runner, exe, cmd)
        except SetupError as exc:
            print(f"  {label}: {exc}", file=err)
            summary.append(f"{label}: MCP server NOT registered")
            failed = True
            continue
        if options.dry_run and state != "already registered":
            state = f"would be {state}"
        runner.say(f"  {label}: {state}")
        summary.append(f"{label}: MCP server `{SERVER_NAME}` {state} (user scope)")

    if not available:
        names = " or ".join(AGENT_LABELS[a] for a in selected)
        print(
            f"{names} was not found on this computer. Install it, then run setup again.", file=err
        )
        return 1

    # Step 3
    runner.say("3. Install skills")
    skills = list_skills(packaged_skills_dir())
    if not skills:
        runner.say("  no skills packaged")
    for agent in available:
        if not skills:
            break
        label = AGENT_LABELS[agent]
        root = claude_skills_dir() if agent == "claude" else codex_skills_dir()
        counts: dict[str, list[str]] = {}
        for skill in skills:
            try:
                state = install_skill(runner, skill, root)
            except OSError as exc:
                print(
                    f"  {label}: could not install skill {skill.name}: {exc.strerror or exc}",
                    file=err,
                )
                failed = True
                continue
            counts.setdefault(state, []).append(skill.name)
            if state == "collision":
                print(
                    f"  {label}: skipped skill `{skill.name}`: {root / skill.name} already exists "
                    "and was not installed by nexus-workbench. Rename or remove it to get ours.",
                    file=err,
                )
        done = [f"{len(v)} {k}" for k, v in sorted(counts.items())]
        runner.say(f"  {label}: {', '.join(done) or 'nothing to do'} in {root}")
        summary.append(f"{label}: skills in {root} ({', '.join(done)})")
        if agent == "claude":
            for line in hidden_skills_warning([s.name for s in skills]):
                print(f"  {label}: {line}", file=err)
                summary.append(f"{label}: {line}")

    # Step 4
    runner.say("4. Sign in")
    signed_in = False
    try:
        client = WorkbenchClient()
    except WorkbenchError as exc:
        print(str(exc), file=err)
        return 1
    try:
        stored, problem = _stored(client.api_base)
        signed_in = stored is not None and stored.token is not None
        missing = missing_review_scopes(stored.scopes) if signed_in and stored else []
        if problem:
            print(f"  {problem}", file=err)
            failed = True
        elif options.no_login:
            runner.say("  skipped (--no-login)")
        elif signed_in and not missing:
            runner.say("  already signed in")
        elif signed_in and options.dry_run:
            runner.say(f"  signed in; would offer to sign in again: {cannot_sentence(missing)}")
        elif signed_in and not _offer_sign_in_again(out, stdin, missing):
            runner.say(f"  already signed in. {cannot_sentence(missing)}")
            runner.say(f"  To ask for it later: {sc.login_command(REVIEW_SCOPES)}")
        elif options.dry_run:
            runner.say(f"  would run: {sc.login_command(REVIEW_SCOPES)}")
        else:
            out.flush()  # the login flow writes to the real stderr
            status = login(client, REVIEW_SCOPES)
            if status == LOGIN_SKIPPED:
                runner.say("  skipped: no token was given")
                if not signed_in:
                    summary.append("Not signed in (no token was given)")
            elif status != 0:
                failed = True
            else:
                signed_in = True
                summary.append("Signed in to Workbench")
                after, reread = _stored(client.api_base)
                if reread:
                    print(f"  {reread}", file=err)
                narrower = missing_review_scopes(after.scopes if after else None)
                if narrower:
                    runner.say(f"  {cannot_sentence(narrower)}")
                    summary.append(f"Signed in without: {', '.join(narrower)}")
    finally:
        client.close()

    runner.say("")
    runner.say("Summary")
    for line in summary:
        runner.say(f"  {line}")
    if options.dry_run:
        runner.say("Dry run finished. Run without --dry-run to do this.")
    elif failed:
        runner.say("Some steps did not finish. Fix the problems above, then run setup again.")
    else:
        first = "Claude Code" if "claude" in available else "Codex"
        if signed_in:
            runner.say(f"Next: open {first} and ask: 'list my Workbench recordings'")
        else:
            runner.say(
                "Next: try the local tools, no account needed. Run `nexus-workbench sample`, "
                f"then open {first} and ask: '{LOCAL_PROMPT}'"
            )
            runner.say(
                f"For the workspace tools, run `{sc.login_command(REVIEW_SCOPES)}` to sign in."
            )
    return 1 if failed else 0
