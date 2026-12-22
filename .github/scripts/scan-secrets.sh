#!/usr/bin/env bash
# scan-secrets.sh <config> <git log range>: run gitleaks over every commit in the range.
# Exit 0 clean, 1 on a finding or when gitleaks did not finish the scan.
set -euo pipefail

config="${1:?gitleaks config}"
range="${2:?git log range}"

# Nothing in the change may switch the scan off: attributes come from the empty tree,
# allow comments are ignored, and an ignore file is removed.
export GIT_ATTR_SOURCE=4b825dc642cb6eb9a060e54bf8d69288fbee4904
rm -rf .gitleaksignore

log="$(mktemp)"
trap 'rm -f "$log"' EXIT
rc=0
# --no-renames: a renamed file is scanned again under its new name.
# --diff-merges=first-parent: scan what a merge commit itself adds.
gitleaks detect --config "$config" --ignore-gitleaks-allow --redact --verbose --no-color --exit-code 1 \
  --log-opts="--text --no-renames --diff-merges=first-parent $range" > "$log" 2>&1 || rc=$?
cat "$log"
[ "$rc" = 0 ] || exit 1
# gitleaks can print an error, scan only part of the range and still exit 0.
if grep -qE '(^| )(ERR|FTL)( |$)' "$log" || ! grep -qE ' [0-9]+ commits scanned' "$log"; then
  echo "::error::gitleaks did not finish the scan; refusing to pass"
  exit 1
fi
