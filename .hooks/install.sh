#!/bin/bash
# Install git hooks from .hooks/ into the directory git ACTUALLY reads, then prove they fire.
# Run once after cloning: ./.hooks/install.sh
#
# This is more than a copy: a hook that git never reads looks the same as a working one. So the
# script finds the hooks directory git actually uses, refuses a core.hooksPath that points
# elsewhere, and ends by proving that both hooks fire.

set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"
HOOKS_SRC="$REPO_ROOT/.hooks"

# --- 1. Refuse a core.hooksPath that points outside this repo --------------------------------
# Refuse, do not work around: installing into the right place while git reads another one would
# only look like it worked.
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
        echo "   git reads the configured path, finds no pre-commit there, and runs nothing, with no"
        echo "   error and no warning."
        echo ""
        echo "   Fix it, then re-run this script:"
        echo "      git config --local --unset core.hooksPath"
        echo ""
        exit 1
    fi
fi

# --- 2. Install into the directory git actually reads ----------------------------------------
# `git rev-parse --git-path hooks` honours core.hooksPath and worktrees, where .git is a file.
HOOKS_DST="$(git rev-parse --git-path hooks)"
mkdir -p "$HOOKS_DST"

# With core.hooksPath=.hooks git reads the source directory itself, so there is nothing to copy.
in_place=0
[ "$(cd "$HOOKS_DST" && pwd -P)" = "$(cd "$HOOKS_SRC" && pwd -P)" ] && in_place=1

installed=()
for hook in pre-commit pre-push; do
    if [ -f "$HOOKS_SRC/$hook" ]; then
        [ "$in_place" = 1 ] || cp "$HOOKS_SRC/$hook" "$HOOKS_DST/$hook"
        chmod +x "$HOOKS_DST/$hook"
        installed+=("$hook")
        echo "  Installed $hook -> $HOOKS_DST/$hook"
    fi
done

# --- 3. Prove the pre-commit guard actually fires ---------------------------------------------
# "Installed" is not "working". Stage a throwaway .edf against a scratch index and require
# exit 1, a finding. Any other exit (2: the guard could not scan) is not proof that it works.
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
        [ "${rc:-0}" -eq 1 ] && probe_ok=1
    fi
    cleanup
    trap - EXIT

    if [ "$probe_ok" = "1" ]; then
        echo "  Verified: pre-commit rejects a staged .edf (guard is live)."
    else
        echo ""
        echo "🚫 pre-commit is installed but did NOT block a staged .edf — the guard is not working."
        echo "   Do not rely on it. Investigate before committing anything."
        echo ""
        exit 1
    fi
fi

# --- 4. Prove pre-push fires, and fires on the RIGHT condition -------------------------------
# Both directions: it must REFUSE a push to main and ALLOW one to a feature branch. Testing one
# direction alone would let a hook that refuses everything, or nothing, pass as a working guard.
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
        echo "   A guard that blocks everything or nothing is not a guard. Investigate."
        echo ""
        exit 1
    fi
fi

if [ ${#installed[@]} -eq 0 ]; then
    echo "  No hooks found in $HOOKS_SRC — nothing installed."
    exit 1
fi

echo "  Done. nexus-workbench git hooks are active and verified."
