#!/usr/bin/env bash
# test-scans.sh guard|secrets: prove that a scan fails on planted findings, however the
# change tries to hide them, before CI trusts a pass. Planted values are random and made
# at run time in a scratch repository.
set -euo pipefail

mode="${1:?guard or secrets}"
here="$(cd "$(dirname "$0")" && pwd -P)"
work="$(mktemp -d)"
printf '[extend]\nuseDefault = true\n' > "$work/config.toml"
fail=0

digits() { printf '%04d' "$((RANDOM % 10000))"; }
plant() {
  if [ "$mode" = guard ]; then
    printf 'id: 010190-%s\n' "$(digits)"
  else
    printf 'token = "ghp_%s"\n' "$(LC_ALL=C tr -dc 'A-Za-z0-9' < <(head -c 4096 /dev/urandom) | head -c 36)"
  fi
}
save() { git add -f -A . && git commit -q --no-verify -m x; }
start() {
  git init -q "$work/$1" && cd "$work/$1"
  git config user.email ci@example.invalid
  git config user.name ci
  git config core.hooksPath /dev/null
  echo start > start.txt && save
  base="$(git rev-parse HEAD)"
}
check() { # <name> <wanted exit>
  local rc=0
  if [ "$mode" = guard ]; then
    bash "$here/scan-guard.sh" "$base" HEAD > "$work/log" 2>&1 || rc=$?
  else
    bash "$here/scan-secrets.sh" "$work/config.toml" "$base..HEAD" > "$work/log" 2>&1 || rc=$?
  fi
  if [ "$rc" = "$2" ]; then echo "ok    $1"; else echo "::error::$1: exit $rc, wanted $2"; fail=1; fi
}

start clean;       echo hello > a.txt; save;                                        check "clean change" 0
start plain;       plant > a.txt; save;                                             check "planted finding" 1
start deleted;     plant > a.txt; save; git rm -q a.txt; git commit -q -m x;         check "added, then deleted" 1
start nodiff;      echo '* -diff' > .gitattributes; plant > a.txt; save;             check "-diff attribute" 1
start binary;      echo '*.csv binary' > .gitattributes; plant > a.csv; save;        check "binary attribute" 1
start later;       plant > a.txt; save; echo '* -diff' > .gitattributes; save
                   git rm -q a.txt; git commit -q -m x;                              check "attribute added later" 1
start malformed;   echo '!a.txt diff' > .gitattributes; plant > a.txt; save;         check "malformed attribute" 1
start nul;         { plant; printf '\0\n'; } > a.txt; save;                          check "file with a NUL byte" 1
start merge;       git checkout -q -b side; echo s > s.txt; save; git checkout -q --detach "$base"
                   echo m > m.txt; save; git merge -q --no-ff --no-commit side
                   plant > a.txt; save;                                              check "only in a merge commit" 1
if [ "$mode" = guard ]; then
  start edf;       echo x > night.edf; save; git rm -q night.edf; git commit -q -m x; check "recording, then deleted" 1
  start self;      mkdir .hooks; plant > .hooks/phi-guard.sh; save
                   echo x > .hooks/phi-guard.sh; save;                               check "hidden in the guard's own file" 1
  start updated;   mkdir .hooks; echo v1 > .hooks/phi-guard.sh; save; git branch pr
                   echo v2 > .hooks/phi-guard.sh; save; base="$(git rev-parse HEAD)"
                   git checkout -q pr; echo a > a.txt; save; git merge -q --no-edit "$base"; check "branch updated after a guard change" 0
  start empty;                                                                       check "nothing to scan" 1
else
  start allow;     echo "$(plant) # gitleaks:allow" > a.txt; save;                   check "allow comment" 1
  start ignore;    plant > a.txt; save
                   echo "$(git rev-parse HEAD):a.txt:github-pat:1" > .gitleaksignore; save; check "ignore file" 1
  start rename;    plant > a.pdf; save; git mv a.pdf a.txt; git commit -q -m x;       check "renamed from a skipped type" 1
  start range;     base=0000000000000000000000000000000000000001;                    check "unreadable range" 1
fi

[ "$fail" = 0 ] && echo "$mode scan: every planted case behaves" || exit 1
