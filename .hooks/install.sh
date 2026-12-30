#!/bin/bash
# Install git hooks from .hooks/ into the directory git ACTUALLY reads, then prove they fire.
# Run once after cloning: ./.hooks/install.sh
#
# This is more than a copy: a hook that git never reads looks the same as a working one. So the
# script finds the hooks directory git actually uses, refuses a core.hooksPath that points
# elsewhere, never replaces a hook that is not its own, and ends by proving that both hooks fire.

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
if ! head_commit="$(git rev-parse -q --verify 'HEAD^{commit}')"; then
    echo "🚫 This repository has no commit yet, so the hooks cannot be proven. Commit first, then re-run."
    exit 1
fi

# `git rev-parse --git-path hooks` honours core.hooksPath and worktrees, where .git is a file.
HOOKS_DST="$(git rev-parse --git-path hooks)"
mkdir -p "$HOOKS_DST"

# Look at both hooks before installing either. A hook that is already there is replaced only when
# this project shipped it (.hooks/installed-ids); any other hook is yours, and is left alone. A
# symlink is never written through: that would change the file it points to.
foreign=()
for hook in pre-commit pre-push; do
    dst="$HOOKS_DST/$hook"
    if [ ! -f "$HOOKS_SRC/$hook" ]; then
        echo "🚫 $HOOKS_SRC/$hook is missing — nothing installed."
        exit 1
    fi
    [ -e "$dst" ] || [ -L "$dst" ] || continue
    cmp -s "$HOOKS_SRC/$hook" "$dst" && continue
    if [ -f "$dst" ] && [ ! -L "$dst" ]; then
        id="$(git hash-object --no-filters "$dst")"
        grep -qxF "$hook $id" "$HOOKS_SRC/installed-ids" && continue
    fi
    foreign+=("$dst")
done
if [ ${#foreign[@]} -gt 0 ]; then
    echo ""
    echo "🚫 There is already a different git hook here, so nothing was installed or changed:"
    printf '      %s\n' "${foreign[@]}"
    echo ""
    echo "   Move it out of the hooks directory, then re-run this script."
    echo ""
    exit 1
fi

for hook in pre-commit pre-push; do
    dst="$HOOKS_DST/$hook"
    # The same bytes already (core.hooksPath=.hooks, or a re-run): no copy.
    cmp -s "$HOOKS_SRC/$hook" "$dst" || cp "$HOOKS_SRC/$hook" "$dst"
    chmod +x "$dst"
    echo "  Installed $hook -> $dst"
done

# --- 3. Prove the pre-commit guard actually fires ---------------------------------------------
# "Installed" is not "working". Stage a throwaway .edf against a scratch index and require
# exit 1, a finding. Any other exit (2: the guard could not scan) is not proof that it works.
# The probe has a unique name and exists only in the scratch index, never in your work tree.
scratch="$(mktemp -d "${TMPDIR:-/tmp}/hookprobe.XXXXXX")"
trap 'rm -rf "$scratch"' EXIT
export GIT_INDEX_FILE="$scratch/index"
git read-tree "$head_commit"
blob="$(printf 'probe' | git hash-object -w --stdin)"
git update-index --add --cacheinfo "100644,$blob,.${scratch##*/}.edf"
probe_tree="$(git write-tree)"

"$HOOKS_DST/pre-commit" >/dev/null 2>&1 && rc=0 || rc=$?
unset GIT_INDEX_FILE
if [ "$rc" -eq 1 ]; then
    echo "  Verified: pre-commit rejects a staged .edf (guard is live)."
else
    echo ""
    echo "🚫 pre-commit is installed but did NOT block a staged .edf — the guard is not working."
    echo "   Do not rely on it. Investigate before committing anything."
    echo ""
    exit 1
fi

# --- 4. Prove pre-push fires, and fires on the RIGHT condition -------------------------------
# Both directions, with real commits that no branch points to, and this repository as the remote.
# It must REFUSE a clean commit pushed to main and a commit that adds an .edf pushed to a feature
# branch, and ALLOW the clean commit on a feature branch. Testing one direction alone would let a
# hook that refuses everything, or nothing, pass as a working guard.
zero=0000000000000000000000000000000000000000
probe_commit() {
    git -c user.name=hookprobe -c user.email=hookprobe@example.invalid \
        commit-tree "$1" -p "$head_commit" -m "hook probe"
}
probe_push() { # <commit> <remote ref>
    printf 'refs/heads/x %s %s %s\n' "$1" "$2" "$zero" \
        | "$HOOKS_DST/pre-push" hookprobe "$REPO_ROOT" >/dev/null 2>&1
}
clean="$(probe_commit "$head_commit^{tree}")"
planted="$(probe_commit "$probe_tree")"

probe_push "$clean" refs/heads/main && blocks_main=0 || blocks_main=1
probe_push "$planted" refs/heads/some-feature && blocks_finding=0 || blocks_finding=1
probe_push "$clean" refs/heads/some-feature && allows_feature=1 || allows_feature=0

if [ "$blocks_main$blocks_finding$allows_feature" = 111 ]; then
    echo "  Verified: pre-push refuses main and a commit with an .edf, and allows a clean feature push."
else
    echo ""
    echo "🚫 pre-push is installed but does not discriminate:"
    echo "     refuses main destination  : $blocks_main (want 1)"
    echo "     refuses an added .edf     : $blocks_finding (want 1)"
    echo "     allows feature destination: $allows_feature (want 1)"
    echo "   A guard that blocks everything or nothing is not a guard. Investigate."
    echo ""
    exit 1
fi

echo "  Done. nexus-workbench git hooks are active and verified."
