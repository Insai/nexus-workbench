#!/usr/bin/env bash
# scan-guard.sh <base> <head>: run .hooks/phi-guard.sh over the tree of every commit
# that <head> adds to <base>, not only the last one. A file added in one commit and
# deleted in the next stays public in history. Exit 0 clean, 1 on any finding or error.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd -P)"
guard="$here/../../.hooks/phi-guard.sh"
base="${1:?base commit}"
head="${2:?head commit}"

# The change's own .gitattributes must not decide what is scanned: read attributes from
# the empty tree, and treat every file as text.
attrs="$(mktemp)"
trap 'rm -f "$attrs"' EXIT
echo '* diff' > "$attrs"
export GIT_ATTR_SOURCE=4b825dc642cb6eb9a060e54bf8d69288fbee4904
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.attributesFile GIT_CONFIG_VALUE_0="$attrs"

mb="$(git merge-base "$base" "$head")"
commits="$(git rev-list --reverse "$mb..$head")"
if [ -z "$commits" ]; then
  echo "::error::no commits between $mb and $head; refusing to pass without scanning"
  exit 1
fi

blob() { git rev-parse -q --verify "$1:.hooks/phi-guard.sh" || echo none; }
new="$(blob "$head")"
fail=0
for c in $commits; do
  echo "scanning $mb..$c"
  bash "$guard" --range "$mb" "$c" || fail=1
  # The guard skips some rules on its own file, so that file may only ever be the
  # version this commit forked from or the pinned one at the head.
  old="$(blob "$(git merge-base "$c" "$base")")"
  b="$(blob "$c")"
  if [ "$b" != "$old" ] && [ "$b" != "$new" ]; then
    echo "::error::$c holds a version of .hooks/phi-guard.sh that is neither the one it forked from nor the head's"
    fail=1
  fi
done
exit "$fail"
