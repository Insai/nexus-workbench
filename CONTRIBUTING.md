# Contributing

Thanks for helping. Bug reports, fixes and clearer docs are all welcome.

## Set up

You need [uv](https://docs.astral.sh/uv/) and git.

```sh
git clone https://github.com/Insai/nexus-workbench.git
cd nexus-workbench
uv sync
```

`uv sync` creates `.venv` with the package and the dev tools.

Then install the git hooks once:

```sh
.hooks/install.sh
```

This repository is public, so a pushed branch is public at once. The pre-commit hook blocks recordings and other signal files, personal data, and secrets before they reach a commit. The pre-push hook refuses a push to `main` and runs the same guard on every commit you are about to push, including values you have since deleted. The installer never replaces a hook that is not its own: it stops and tells you which file is in the way. CI runs the same guard and a gitleaks scan on every pull request. If a hook blocks you, change the file, and take the value out of the commit that added it. Do not skip the hooks.

## Check your change

Run these from the repository root. All of them must pass before a pull request is
merged.

```sh
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv build
claude plugin validate . --strict
```

The last line needs Claude Code. It checks the plugin and marketplace manifests.

If you change a skill's name or description, or an example prompt in the README, also check
that an agent still loads the right skill. This runs Claude Code on your own account, so CI
does not do it:

```sh
uv run python scripts/check_skill_loading.py            # every prompt in evals/skill_loading.json
uv run python scripts/check_skill_loading.py --crowd 150  # among 150 other skills
```

Tests never contact Workbench. The workspace tools are tested against a fake API in
`tests/fake_api.py`, which implements the contract's version 1.1 rules (scopes, switches,
blinding, caps, `opId`, audit). A change to those rules starts in the contract, then the
fake, then the client.

## Test a wheel before a release

A development build is not on the package index, so `setup` run from it cannot install
it from there. Point uv at the folder that holds the wheel:

```sh
uv build
UV_FIND_LINKS=dist uvx --from dist/nexus_workbench-<version>-py3-none-any.whl nexus-workbench setup
```

Or install the wheel yourself with `uv tool install <path-to-wheel>`, then run
`nexus-workbench setup`.

To keep your own agent config untouched, set `CLAUDE_CONFIG_DIR`, `CODEX_HOME`,
`UV_TOOL_DIR`, `UV_TOOL_BIN_DIR` and `NEXUS_WORKBENCH_CONFIG_DIR` to empty folders
first.

## Testing a branch against a staging server

To try a branch before it is released, install it from that branch:

```sh
uv tool install --force git+https://github.com/Insai/nexus-workbench@<branch>
```

Point it at the server you test against in the shell you use for the rest of these
steps:

```sh
export NEXUS_API_URL=<staging API URL>
```

Sign in with the scopes you want to test. Each `--scope` adds one; `read` is always
included:

```sh
nexus-workbench login --scope detail --scope marks:write --scope tasks:write
```

Then register the MCP server without signing in again:

```sh
nexus-workbench setup --no-login
```

`setup` saves `NEXUS_API_URL` with the server entry, so your agent talks to the same
server. Restart the agent session to pick it up. To go back to the released version, run
`uv tool install --force nexus-workbench`, unset `NEXUS_API_URL`, then run
`nexus-workbench setup` again.

## Rules for changes

- **Contract first.** [docs/contract.md](docs/contract.md) is the source of truth for the
  Workbench API and the error codes. A change to a request, a reply or a code starts as
  an edit to that file. [docs/tools.md](docs/tools.md) does the same for the local tools.
- **Writes are scoped and reviewed.** A tool changes Workbench only with a write scope the
  person chose, and its result is a proposal members review or exactly what the person
  could do from the page (contract section 7). Read tools stay read-only. A local tool
  never changes an existing file; `preprocess`, `stage_sleep`, `detect_spindles` and
  `detect_slow_waves` write only a new one.
- **Privacy.** No tool returns names, paths, EDF header identity fields or raw samples.
  Keep the rules in the README's Privacy section true.
- **Plain language.** Short sentences. Say what happened and what to do next. No hype
  words. Keep the research-use notice where it is.
- **Tests.** Every change in behaviour comes with a test. Update tests that assert text
  you changed.
- **Changelog.** Add a line under the unreleased version in
  [CHANGELOG.md](CHANGELOG.md).

## Releasing

Maintainers prepare changes in a private source and copy them into this repository for
release. Every release is reviewed before its pull request is opened here. Outside fixes
and pull requests are welcome here, and merged changes are copied back.

Pushing a tag like `v1.2.3` runs [.github/workflows/release.yml](.github/workflows/release.yml).
It checks that the tag matches the version in the package, runs the checks, builds,
publishes to PyPI and creates a GitHub release with the changelog section as notes and
the built files attached.

The version is written in five places: `pyproject.toml`,
`src/nexus_workbench/__init__.py`, `.claude-plugin/plugin.json`,
`.codex-plugin/plugin.json` and `server.json` (the MCP Registry entry, twice).
`scripts/bump_version.py` sets them all, and a test fails if they differ.

1. Set the version:

   ```sh
   python scripts/bump_version.py 1.2.3
   ```

2. In [CHANGELOG.md](CHANGELOG.md), replace `unreleased` in the `## [1.2.3]` heading
   with today's date, like `## [1.2.3] – 2030-01-31`.
3. Check that the release will be accepted, then run the checks above:

   ```sh
   python scripts/bump_version.py --check v1.2.3
   ```

4. Open a pull request with the change. `main` takes no direct pushes.
5. Once it is merged, tag the merge commit and push the tag:

   ```sh
   git fetch origin
   git tag v1.2.3 <merge commit sha>
   git push origin v1.2.3
   ```

6. Approve the `pypi` deployment in the Actions run, if the environment asks for it.
7. After the release, set the next development version, like
   `python scripts/bump_version.py 1.2.4.dev0`, and add a new unreleased section to the
   changelog. In the same commit, set `ref` in `.claude-plugin/marketplace.json` to the new
   tag. Plugin users get the skills of that tag, and their server comes from PyPI, so moving
   it before the release would give them skills for tools they do not have yet.

The release stops before publishing if any of the versions differs from the tag,
if a version contains `dev`, or if the changelog section is missing or still says
unreleased.

To try the build without publishing, run the Release workflow by hand from the Actions
tab. It builds and uploads `dist/` as an artifact, and skips PyPI and the GitHub
release.

### One-time setup

PyPI uses trusted publishing, so there is no token to store.

1. On PyPI, open Your account, then Publishing, and add a pending publisher under
   GitHub (it turns into a normal trusted publisher on the first upload):
   - PyPI project name: `nexus-workbench`
   - Owner: `Insai`
   - Repository name: `nexus-workbench`
   - Workflow name: `release.yml`
   - Environment name: `pypi`
2. On GitHub, open the repository's Settings, then Environments, and create an
   environment named `pypi`:
   - Required reviewers: add at least one maintainer, so every upload waits for a
     person to approve it.
   - Deployment branches and tags: choose selected branches and tags, and add the tag
     rules `v*.*.*` and `insai-v*.*.*`.

### The `insai` package

`packages/insai` is a small package that installs `nexus-workbench` and adds the `insai`
command (the same CLI). Pushing a tag like `insai-v0.0.1` runs
[.github/workflows/release-insai.yml](.github/workflows/release-insai.yml), which builds it,
checks the `insai` command runs, and publishes it through the same `pypi` environment.

- Its version lives only in `packages/insai/pyproject.toml` and
  `packages/insai/src/insai/__init__.py`.
- Publish `nexus-workbench` first: `insai` depends on it, and the release checks the
  command runs against the version on PyPI.
- PyPI needs a second trusted publisher: project `insai`, owner `Insai`, repository
  `nexus-workbench`, workflow `release-insai.yml`, environment `pypi`.

## Report a problem

Open an issue with the bug report or feature request form. For a security problem, see
[SECURITY.md](SECURITY.md) instead.
