#!/bin/bash
# Install git hooks from .hooks/ into the directory git ACTUALLY reads, then prove they fire.
# Run once after cloning: ./.hooks/install.sh
#
# Why this is more than a cp loop (INS-1413). The previous version hardcoded
# `$REPO_ROOT/.git/hooks` and ignored `core.hooksPath`. On the primary machine that config pointed
# at a pre-migration path — `~/Desktop/Insai/Code/.../.git/hooks` — which existed but contained no
# pre-commit. So git looked there, found nothing, and ran nothing, while this script copied into a
# directory git never consults and printed "Done. Git hooks are active."
#
# The result: the PHI / secret / binary guard was silently dead for an unknown period. Proven by
# committing a .edf, which sailed through. Only CI (phi-guard.yml) was actually protecting.
#
# So this script now: resolves the real hooks dir, refuses a misconfigured core.hooksPath instead of
# working around it, and ends with a live probe. An installed-but-unreachable hook and a working one
# must not look the same from the terminal.

set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"
HOOKS_SRC="$REPO_ROOT/.hooks"

# --- 1. Refuse a core.hooksPath that points outside this repo --------------------------------
# Not "work around": refuse. A hooksPath aimed elsewhere is how the guard died, and silently
# installing into the right place while git reads the wrong one just recreates the illusion.
configured=$(git config --get core.hooksPath || true)
if [ -n "$configured" ]; then
    case "$configured" in
        /*) abs="$configured" ;;
        *)  abs="$REPO_ROOT/$configured" ;;
    esac
    expected="$(git rev-parse --git-common-dir)/hooks"
    # Compare resolved paths; a stale path may not exist, so fall back to the literal string.
    r_abs="$(cd "$abs" 2>/dev/null && pwd -P || echo "$abs")"
    r_exp="$(cd "$expected" 2>/dev/null && pwd -P || echo "$expected")"
    if [ "$r_abs" != "$r_exp" ] && [ "$configured" != ".hooks" ]; then
        echo ""
        echo "🚫 core.hooksPath points outside this repository's hooks directory:"
        echo "      core.hooksPath = $configured"
        echo "      resolves to    = $r_abs"
        echo "      git reads from = $r_exp"
        echo ""
        echo "   This is exactly how the PHI guard was silently disabled (INS-1413): git reads the"
        echo "   configured path, finds no pre-commit, and runs nothing — no error, no warning."
        echo ""
        echo "   Fix it, then re-run this script:"
        echo "      git config --local --unset core.hooksPath"
        echo ""
        exit 1
    fi
fi

# --- 2. Install into the directory git actually reads ----------------------------------------
# `git rev-parse --git-path hooks` honours core.hooksPath AND worktrees (where .git is a file, so
# the old "$REPO_ROOT/.git/hooks" was simply wrong).
HOOKS_DST="$(git rev-parse --git-path hooks)"
mkdir -p "$HOOKS_DST"

installed=()
for hook in pre-commit pre-push; do
    if [ -f "$HOOKS_SRC/$hook" ]; then
        cp "$HOOKS_SRC/$hook" "$HOOKS_DST/$hook"
        chmod +x "$HOOKS_DST/$hook"
        installed+=("$hook")
        echo "  Installed $hook -> $HOOKS_DST/$hook"
    fi
done

# --- 3. Prove the pre-commit guard actually fires ---------------------------------------------
# "Installed" is not "working". Stage a throwaway .edf against a scratch index and require the hook
# to reject it. .edf is the first pattern the guard blocks, and this is the exact probe that caught
# the dead guard in the first place.
probe_ok=0
if [ -x "$HOOKS_DST/pre-commit" ]; then
    probe=".__hookprobe__.edf"
    idx="$(mktemp -u "${TMPDIR:-/tmp}/hookprobe.XXXXXX")"
    cleanup() { rm -f "$REPO_ROOT/$probe" "$idx"; }
    trap cleanup EXIT

    printf 'probe' > "$REPO_ROOT/$probe"
    if GIT_INDEX_FILE="$idx" git add -f "$probe" 2>/dev/null; then
        # `|| true` so `set -e` doesn't abort on the exit-1 we are hoping for.
        GIT_INDEX_FILE="$idx" "$HOOKS_DST/pre-commit" >/dev/null 2>&1 && rc=0 || rc=$?
        [ "${rc:-0}" -ne 0 ] && probe_ok=1
    fi
    cleanup
    trap - EXIT

    if [ "$probe_ok" = "1" ]; then
        echo "  Verified: pre-commit rejects a staged .edf (guard is live)."
    else
        echo ""
        echo "🚫 pre-commit is installed but did NOT block a staged .edf — the guard is not working."
        echo "   Do not rely on it. Investigate before committing anything with PHI (INS-1413)."
        echo ""
        exit 1
    fi
fi

# --- 4. Prove pre-push fires, and fires on the RIGHT condition -------------------------------
# ⚠ Until 2026-08-24 this script proved only pre-commit. pre-push was installed and never probed,
# and it was measurably backwards for an unknown period: it tested `symbolic-ref HEAD` — the branch
# you were STANDING ON — so `git push origin HEAD:main` from a feature branch, the exact command it
# named, sailed through, while pushing from a branch called `main` to a feature branch was blocked
# with the false message "you're pushing directly to 'main'".
#
# An unprobed guard is indistinguishable from a working one at the terminal — the whole reason this
# script exists (INS-1413). So both directions are asserted: it must REFUSE a main destination and
# must ALLOW a non-main one. One direction alone lets a hook that refuses everything, or nothing,
# pose as a working guard.
if [ -x "$HOOKS_DST/pre-push" ]; then
    ref_line() { printf 'refs/heads/x %s %s %s\n' "$1" "$2" "$3"; }
    zero=0000000000000000000000000000000000000000
    fake=1111111111111111111111111111111111111111

    ref_line "$fake" "refs/heads/main" "$zero" | "$HOOKS_DST/pre-push" >/dev/null 2>&1 && blocks_main=0 || blocks_main=1
    ref_line "$fake" "refs/heads/some-feature" "$zero" | "$HOOKS_DST/pre-push" >/dev/null 2>&1 && allows_feature=1 || allows_feature=0

    if [ "$blocks_main" = "1" ] && [ "$allows_feature" = "1" ]; then
        echo "  Verified: pre-push refuses a main destination and allows a feature one (both directions)."
    else
        echo ""
        echo "🚫 pre-push is installed but does not discriminate:"
        echo "     refuses main destination : $blocks_main (want 1)"
        echo "     allows feature destination: $allows_feature (want 1)"
        echo "   A guard that blocks everything or nothing is not a guard. Investigate (INS-1743)."
        echo ""
        exit 1
    fi
fi

if [ ${#installed[@]} -eq 0 ]; then
    echo "  No hooks found in $HOOKS_SRC — nothing installed."
    exit 1
fi

echo "  Done. nexus-workbench git hooks are active and verified."
