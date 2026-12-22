#!/usr/bin/env bash
# PHI / secret / binary guard: the ONE shared copy (INS-4713).
#
# THE CANONICAL SOURCE is biomarker-portal (the umbrella),
# scripts/phi-guard/phi-guard.sh. Every repo carries a byte-identical copy at
# .hooks/phi-guard.sh, written by the umbrella's scripts/phi-guard/vendor.sh
# together with .hooks/phi-guard.pin (version + sha256). Never edit a vendored
# copy: `phi-guard.sh --check-sync` fails in CI when one byte differs from the
# pin. Fix a rule in the umbrella, release it (RELEASES), and vendor it into
# every repo, so a fix made for one repo reaches all of them.
#
# What differs per repo is DATA, not code, and lives in .hooks/phi-guard.conf
# (read from the change's BASE, never from the change; see "Per-repo config"
# below): the guard's
# own test files, the binaries and uid-holding files a repo keeps by design.
# A repo may also keep .hooks/blocked-id-hashes.txt (sha256 of identifiers,
# kinds `name` and `uid`); the guard reads it when present, and a repo whose
# conf says `require blocked-id-hashes` fails closed without it.
#
# ONE implementation, three callers per repo:
#   .hooks/pre-commit                → phi-guard.sh --staged
#   .github/workflows/phi-guard.yml  → phi-guard.sh --range <base> <head>
#                                      and phi-guard.sh --check-sync
# so the hook and CI cannot drift apart. The hook is never bypassed, and CI
# runs the same script on the PR diff.
#
# History: nexus-cloud's guard (INS-1426, INS-4518), nexus-portal's (INS-4516)
# and the umbrella's inline hook (INS-1197, INS-1759) drifted apart; a fix in
# one never reached the others (INS-4521). This is nexus-cloud's guard as of
# b0ecf740, which already carried every portal fix, plus the umbrella's rules
# (the hashed identifier table, the sntryu_ secret, any path component), plus a
# rule for file names that are not valid UTF-8. scripts/phi-guard/tests checks
# that it flags at least everything each of the three old guards flagged.
# Version 4 (INS-4770) closes two misses found by the review of the portal's
# vendoring PR: a diff driver's binary flag set by `git -c` (the old portal
# guard blocked it, v3 did not) and a C-quoted file name holding a space.
# Version 5 (INS-5087) closes three: a change could exempt its own file (the
# conf was read from the scanned tree, so a PR adding `self <file>` exempted
# <file> in the same PR); a path holding a blocked name was printed in full;
# and a bad conf line was echoed. The conf now comes from the base, a blocked
# name is shown as a redacted path component, and no message echoes a value.
# Version 6 (INS-5173) removes the built-in participant-name hash from the
# canonical script so it can be vendored safely into public repos. Name hashes
# are read only from the repo's own .hooks/blocked-id-hashes.txt (plus the
# test-only PHI_GUARD_EXTRA_NAME_HASHES). `require blocked-id-hashes` now needs
# at least one `name` row in that file. Without the require, a file that is
# absent or has no `name` row makes the guard print "no name hashes configured"
# once to stderr and run all other rules.
#
# Exit 0 clean, 1 on any violation, 2 when the guard could not scan (fail
# closed). Path findings print the path; content findings print path:line and
# the rule ONLY, never the matched value, so the guard's own output (a CI log)
# cannot leak what it found. A path component that matches a blocked name is
# printed as `<redacted: blocked name>` wherever the path is printed (every
# path list and every path:line), and no error message echoes a value read
# from the conf, the table or the pin. Genuine false positive? Fix the pattern in the
# canonical copy, never bypass, and never edit a vendored copy.

set -uo pipefail
# Byte semantics everywhere: in a UTF-8 locale, macOS `tr`, `grep` and `sed`
# die or misread on a file name that is not valid UTF-8, and a tool that died
# mid-pipeline silently shortened the file list. Under C every byte is just a
# byte; the Danish DOB patterns below are byte sequences, so they match the
# same under C.
export LC_ALL=C

# Whitespace, in bytes (INS-4518 review round 4). The guard on staging matched
# its date-of-birth key with `grep -i '…\s*[:=]'` in the caller's locale, and
# in a UTF-8 locale `\s` also matches Unicode spaces (a no-break space before
# the colon is what Word, PDF and web copy-paste produce). Under C, perl's `\s`
# is ASCII only, so every rule that allows whitespace around a key or a
# separator uses this instead: ASCII whitespace, the UTF-8 encoding of each
# Unicode space character (U+0085, U+00A0, U+1680, U+2000-U+200A, U+2028,
# U+2029, U+202F, U+205F, U+3000) and the Latin-1 bytes 0x85 and 0xA0. It is
# set here, so the caller cannot change it.
PHI_GUARD_SP='(?:[\t\n\x0b\x0c\r \x85\xa0]|\xc2[\x85\xa0]|\xe1\x9a\x80|\xe2\x80[\x80-\x8a\xa8\xa9\xaf]|\xe2\x81\x9f|\xe3\x80\x80)'
export PHI_GUARD_SP
# GNU grep -i in a UTF-8 locale also folds U+017F (long s) to s and U+0131
# (dotless i) to i; older versions lowercased the text, which also takes
# U+0130 (dotted capital I) to i and U+212A (Kelvin sign) to k. The rules the
# old guard ran with `grep -i` (date-of-birth keys, binary extensions, PHI
# paths, the participant segment) match these letters too.

# Fail closed: a git call or a pipeline stage that fails must never read as
# "clean". Any such failure exits 2 with a message; the hook and CI both treat
# a non-zero exit as a block.
die() { echo "phi-guard: ERROR: $* (failing closed: the change was NOT scanned)" >&2; exit 2; }

MODE="${1:-}"
case "$MODE" in
  --staged) ;;
  --range) BASE="${2:?base sha}"; HEAD="${3:?head sha}" ;;
  --check-sync) ;;
  *) echo "usage: $0 --staged | --range <base> <head> | --check-sync" >&2; exit 2 ;;
esac

ROOT=$(git rev-parse --show-toplevel) || die "not inside a git work tree"

# --check-sync: the vendored copy must be byte-identical to the version it is
# pinned to. .hooks/phi-guard.pin holds `version <v>` and `sha256 <hex>`,
# written by the umbrella's scripts/phi-guard/vendor.sh. A hand edit to the
# copy, even one byte of a comment, turns this red: fix the canonical copy and
# vendor it again. Exit 0 in sync, 1 out of sync, 2 when it could not check.
if [ "$MODE" = "--check-sync" ]; then
  pin="$ROOT/.hooks/phi-guard.pin"
  copy="$ROOT/.hooks/phi-guard.sh"
  # Messages name the repo-relative paths, never $ROOT (a personal path), and
  # never echo a value read from the pin: the version is printed only once it
  # is known to be a plain number.
  [ -f "$pin" ] || die "no .hooks/phi-guard.pin: this repo's guard is not pinned (vendor it with the umbrella's scripts/phi-guard/vendor.sh)"
  [ -f "$copy" ] || die "no .hooks/phi-guard.sh"
  want_ver=$(awk '$1 == "version" { print $2 }' "$pin") || die "could not read .hooks/phi-guard.pin"
  want=$(awk '$1 == "sha256" { print $2 }' "$pin") || die "could not read .hooks/phi-guard.pin"
  case "$want" in
    [0-9a-f]*) [ "${#want}" -eq 64 ] || die ".hooks/phi-guard.pin: sha256 is not 64 hex digits" ;;
    *) die ".hooks/phi-guard.pin: no sha256 line" ;;
  esac
  case "$want_ver" in
    '') die ".hooks/phi-guard.pin: no version line" ;;
    *[!0-9]*) die ".hooks/phi-guard.pin: the version is not a plain number" ;;
  esac
  have=$(perl -MDigest::SHA -e 'my $d = Digest::SHA->new(256); $d->addfile($ARGV[0], "b") or exit 3; print $d->hexdigest' "$copy") \
    || die "could not hash .hooks/phi-guard.sh"
  if [ "$have" != "$want" ]; then
    echo "🚫 phi-guard out of sync: .hooks/phi-guard.sh does not match .hooks/phi-guard.pin (version $want_ver)." >&2
    echo "   The vendored guard was edited by hand, or the pin was. Never edit either here:" >&2
    echo "   change the canonical guard in biomarker-portal scripts/phi-guard/ and vendor it again." >&2
    exit 1
  fi
  echo "phi-guard: in sync (version $want_ver)."
  exit 0
fi

# Every git call goes through g(): core.quotePath=false, or git C-quotes a path
# holding a non-ASCII byte (`"m\303\245ling.edf"`, quotes included) and that
# path then slips past every rule (a Danish file name passed as clean).
# --literal-pathspecs keeps a `*` or `?` in a name from acting as a glob (no
# pathspec is passed today; this keeps it that way if one is added).
#
# core.bigFileThreshold set low makes git call every file binary, and a
# `diff=<driver>` attribute with diff.<driver>.binary=true does the same for
# that driver's files; either would hide content from the line rules. The
# threshold is raised to 1g and every configured diff.<driver>.binary is set
# to false, for the guard's own git calls only.
#
# Which override wins (INS-4770). git reads config in this order, and a later
# value wins: files, then GIT_CONFIG_COUNT / GIT_CONFIG_KEY_n, then
# GIT_CONFIG_PARAMETERS, whose entries are in order: those inherited from the
# caller first, then each `-c` of the call itself. `git -c
# diff.<driver>.binary=true commit` hands that setting to this hook through
# GIT_CONFIG_PARAMETERS, so v3's override through GIT_CONFIG_COUNT LOST to it
# and the driver's files read as binary (the old portal guard used `-c` and
# blocked it). So each override now goes LAST in GIT_CONFIG_PARAMETERS:
#   - a driver name without `=`: `-c diff.<driver>.binary=false` on every git
#     call (git appends it after the inherited entries);
#   - a driver name holding `=` (`-c` splits at the first `=`, so it cannot
#     name one): appended to GIT_CONFIG_PARAMETERS here as `'<key>'='false'`,
#     the quoted form git's own `-c` writes, which keeps the `=` in the key.
#     It is also set through GIT_CONFIG_COUNT, as v3 did.
# The driver list itself is read with the caller's GIT_CONFIG_PARAMETERS in
# effect, so a driver set only there is listed and overridden.
# (A `-diff` or `binary` attribute, a NUL byte and UTF-16 text still read as
# binary: a known limit.)
TMP=$(mktemp -d "${TMPDIR:-/tmp}/phi-guard.XXXXXX") || die "mktemp failed"
trap 'rm -f "$TMP/drivers" "$TMP/names" "$TMP/paths" "$TMP/diff"; rmdir "$TMP" 2>/dev/null' EXIT
GC=(-c core.quotePath=false -c core.bigFileThreshold=1g)
git config -z --name-only --get-regexp '^diff\..+\.binary$' > "$TMP/drivers"; rc=$?
[ "$rc" -le 1 ] || die "git config --get-regexp failed"
n="${GIT_CONFIG_COUNT:-0}"
case "$n" in ''|*[!0-9]*) die "GIT_CONFIG_COUNT is not a number" ;; esac
params="${GIT_CONFIG_PARAMETERS:-}"
# sq_quote: sets SQ to $1 with each `'` written `'\''`, as git's own quoting
# does (a variable, not $(...), which would drop trailing newlines). A
# plain split loop, NOT `${k//\'/...}`: bash 3.2 (macOS /bin/bash, which runs
# the hook) keeps the replacement's backslashes where bash >= 4.3 removes them,
# and the malformed entry made every git call fail (INS-4770 review).
sq_quote() {
  local rest="$1" out="" sq="'"
  while :; do
    case "$rest" in
      *"$sq"*) out="$out${rest%%"$sq"*}'\\''"; rest="${rest#*"$sq"}" ;;
      *) break ;;
    esac
  done
  SQ="$out$rest"
}
while IFS= read -r -d '' k; do
  case "$k" in
    *=*)
      export "GIT_CONFIG_KEY_$n=$k" "GIT_CONFIG_VALUE_$n=false"
      n=$((n + 1))
      sq_quote "$k"
      params="${params:+$params }'$SQ'='false'" ;;
    *) GC+=(-c "$k=false") ;;
  esac
done < "$TMP/drivers"
export GIT_CONFIG_COUNT="$n"
[ -n "$params" ] && export GIT_CONFIG_PARAMETERS="$params"
g() { git "${GC[@]}" --literal-pathspecs "$@"; }

# A committer's git config must not change what the guard reads: no colour
# codes, no external diff driver or textconv filter, no config-chosen prefixes
# (diff.noprefix / diff.mnemonicPrefix would break the `+++ b/` header), paths
# from the repo root (diff.relative), and no context lines merged between
# hunks (diff.interHunkContext would shift line numbers).
# --no-renames: with git's default rename detection a `git mv` is status R,
# which the filter drops, and even with R its moved lines are not `+` lines.
# Without renames a moved or copied file is a delete plus an ADD, so its whole
# content is scanned at its new path (INS-4502: a uid-holding file moved out of
# the by-design list below is blocked). T (type change, e.g. a symlink
# replaced by a file) is scanned like an add.
DIFF_OPTS=(--no-renames --diff-filter=ACMT --no-color --no-ext-diff --no-textconv --no-relative)
PATCH_OPTS=(-U0 --inter-hunk-context=0 --src-prefix=a/ --dst-prefix=b/)
# One name listing and ONE patch of every added line, each written to a file
# and its status checked. Names are listed NUL-separated (-z) and read
# NUL-separated into a bash array, never turned into lines, so a name holding
# a newline or any other byte stays one name. No pathspecs are passed, so no
# number of files can overflow the argument list; the perl readers skip
# excluded files by exact name.
if [ "$MODE" = "--staged" ]; then
  g diff --cached --name-only -z "${DIFF_OPTS[@]}" > "$TMP/names" \
    || die "git diff --cached --name-only failed"
  g diff --cached "${PATCH_OPTS[@]}" "${DIFF_OPTS[@]}" > "$TMP/diff" \
    || die "git diff --cached failed"
else
  g diff --name-only -z "${DIFF_OPTS[@]}" "$BASE" "$HEAD" > "$TMP/names" \
    || die "git diff --name-only $BASE $HEAD failed"
  g diff "${PATCH_OPTS[@]}" "${DIFF_OPTS[@]}" "$BASE" "$HEAD" > "$TMP/diff" \
    || die "git diff $BASE $HEAD failed"
fi

# Per-repo config: .hooks/phi-guard.conf and .hooks/blocked-id-hashes.txt.
#
# WHERE THEY ARE READ FROM (INS-5087). The conf comes from the change's BASE,
# never from the change itself: <base> for --range, HEAD for --staged (no
# conf in a repo with no commits yet). v4 read it from the scanned tree (the
# index, or <head>), so a PR that added `self <file>` or `uid-by-design
# <file>` exempted <file> in the same PR. Now an exemption must be on the base
# before it exempts anything: it lands in a change of its own, which this
# guard scans without it and a reviewer reads. The change's own conf is still
# parsed and validated (a typo in it fails closed in that change), and an
# entry exempts only when it is on the base AND still in the change, so a
# change that removes an exemption is scanned without it at once: the
# exemptions are the intersection, never more than either side allows. A
# `require` on either side applies. The working tree is never read.
# The table's hashes are the UNION of the base's table and the scanned tree's:
# a change cannot drop a hash it is scanned against, and a hash it adds counts
# at once (adding can only block more). Every row of both is checked.
#
# A missing phi-guard.conf means no exemptions. A missing table means no
# hashed rules, which is the WEAKEST setting for those rules, so a repo that
# keeps a table sets `require blocked-id-hashes` and then a change that
# deletes or empties the table, or drops its last `name` row, fails closed (exit 2; the old umbrella check
# raised on a missing table). phi-guard.conf holds one `<key> <value>` per
# line (`#` starts a comment line); an unknown key fails closed, on the base
# and in the change alike, so a typo never drops a rule. An error names which
# conf (on the base, in the change) and its line number, never its text.
#   require blocked-id-hashes   .hooks/blocked-id-hashes.txt must exist in the
#                               scanned tree and list at least one `name`
#                               hash (since v6 none is built in); a table of
#                               `uid` rows alone is not enough. Otherwise
#                               exit 2.
#   self <path>                 a file of the guard itself (the canonical
#                               copy, its tests), which legitimately holds the
#                               DOB, CPR and uid shapes below. Skips the path
#                               rules (a, b, f, g) and the content rules (c)
#                               and (e) ONLY: the secret rule (d) and
#                               the hashed-identifier rule (h) run on it like
#                               any file, as the old umbrella hook ran its
#                               secret scan over every added line (INS-4713
#                               review round 2). Exact path.
#   bin-by-design <regex>       a binary the repo ships by design (bash ERE,
#                               matched against the whole name, case-
#                               sensitive). Skips rules (a) and (b)'s path
#                               patterns; the hashed-name rule still runs.
#   phi-path-by-design <regex>  a path that rule (b)'s path patterns would
#                               flag but the repo keeps by design (a public
#                               dataset's hypnograms/ folder). Same matching.
#   uid-by-design <path>        a file that holds real uids because its
#                               behaviour needs them. Skips rule (e) only.
#                               Exact path. These lists ONLY SHRINK: never add
#                               a file to make a check go green.
# .hooks/phi-guard.sh is always `self`.
if [ "$MODE" = "--staged" ]; then
  if g rev-parse -q --verify 'HEAD^{commit}' > /dev/null; then CFG_REV=HEAD; else CFG_REV=""; fi
  SCAN_SPEC=":"
else
  g rev-parse -q --verify "$BASE^{commit}" > /dev/null || die "the base is not a commit"
  g rev-parse -q --verify "$HEAD^{commit}" > /dev/null || die "the head is not a commit"
  CFG_REV="$BASE"
  SCAN_SPEC="$HEAD:"
fi
blob_at() {
  # $1 = object-name prefix (`<rev>:` or `:` for the index; empty = no tree),
  # $2 = repo path. Prints the file, nothing if it is absent.
  [ -n "$1" ] || return 0
  if g cat-file -e "$1$2" 2>/dev/null; then
    g cat-file -p "$1$2" || die "could not read $2"
  fi
}
CFG_SPEC="${CFG_REV:+$CFG_REV:}"
CONF_BASE=$(blob_at "$CFG_SPEC" .hooks/phi-guard.conf) || exit 2
CONF_SCAN=$(blob_at "$SCAN_SPEC" .hooks/phi-guard.conf) || exit 2
SELF=(.hooks/phi-guard.sh)
UID_BY_DESIGN=()
REQUIRE_TABLE=""
BIN_BY_DESIGN=""
PATH_BY_DESIGN=""
# The change's conf is PARSED AND VALIDATED as strictly as the base's (INS-5087
# review): a typo it brings in fails closed now, in the change that brings it,
# not in every later change once it is on the base (which would hold the
# required check red for every PR, the fix included). It adds no exemption:
# an entry exempts only when the SAME `<key> <value>` line is in both the
# base's conf and the change's, so a change can remove an exemption for
# itself (stricter) but never add one. A `require` in either applies.
# conf_parse <text> <where> <mode>: dies on a bad line, naming <where> and the
# line number, never the line's text. Mode `check` only validates; `collect`
# (the change) fills CONF_SCAN_ENTRIES, one `<key> <value>` per line; `apply`
# (the base) fills the lists above, keeping only entries in CONF_SCAN_ENTRIES.
# The base is checked first, so a bad base line is reported as on the base.
CONF_SCAN_ENTRIES=""
NL=$'\n'
conf_parse() {
  local text="$1" where="$2" mode="$3" line key val cline=0
  while IFS= read -r line || [ -n "$line" ]; do
    cline=$((cline + 1))
    line="${line%$'\r'}"
    case "$line" in ''|'#'*) continue ;; esac
    key="${line%% *}"; val="${line#* }"
    [ "$key" != "$line" ] && [ -n "$val" ] || die ".hooks/phi-guard.conf ($where) line $cline: malformed (want '<key> <value>'; the line is not shown)"
    case "$key" in
      self|uid-by-design|bin-by-design|phi-path-by-design) ;;
      require)
        [ "$val" = "blocked-id-hashes" ] || die ".hooks/phi-guard.conf ($where) line $cline: unknown require (the only one is blocked-id-hashes; the value is not shown)"
        REQUIRE_TABLE=1; continue ;;
      *) die ".hooks/phi-guard.conf ($where) line $cline: unknown key (the key is not shown)" ;;
    esac
    case "$mode" in
      check) continue ;;
      collect) CONF_SCAN_ENTRIES="$CONF_SCAN_ENTRIES$key $val$NL"; continue ;;
    esac
    case "$NL$CONF_SCAN_ENTRIES" in
      *"$NL$key $val$NL"*) ;;
      *) continue ;;  # removed (or changed) in the change: no longer exempts it
    esac
    case "$key" in
      self) SELF+=("$val") ;;
      uid-by-design) UID_BY_DESIGN+=("$val") ;;
      bin-by-design) BIN_BY_DESIGN="${BIN_BY_DESIGN:+$BIN_BY_DESIGN|}($val)" ;;
      phi-path-by-design) PATH_BY_DESIGN="${PATH_BY_DESIGN:+$PATH_BY_DESIGN|}($val)" ;;
    esac
  done <<< "$text"
}
conf_parse "$CONF_BASE" "on the base" check
conf_parse "$CONF_SCAN" "in the change" collect
conf_parse "$CONF_BASE" "on the base" apply
[ -n "$BIN_BY_DESIGN" ] && BIN_BY_DESIGN="^($BIN_BY_DESIGN)$"
[ -n "$PATH_BY_DESIGN" ] && PATH_BY_DESIGN="^($PATH_BY_DESIGN)$"
is_self() {
  local p
  for p in "${SELF[@]}"; do [ "$1" = "$p" ] && return 0; done
  return 1
}
# Hashed identifiers: sha256 of a lowercased participant name (kind `name`,
# matched against path components) or of a Firebase uid (kind `uid`, matched
# against every 28-character token in added lines). The table never holds a
# value, only its hash. PHI_GUARD_EXTRA_NAME_HASHES and
# PHI_GUARD_EXTRA_UID_HASHES (whitespace-separated) can only add; tests use
# them.
# A table saved with CRLF line ends still matches: each line's trailing CR is
# dropped before the kind is compared (the old Python split() ignored it).
TABLE_BASE=$(blob_at "$CFG_SPEC" .hooks/blocked-id-hashes.txt) || exit 2
TABLE_SCAN=$(blob_at "$SCAN_SPEC" .hooks/blocked-id-hashes.txt) || exit 2
# Every row that is not blank or a comment must be `<64 hex> <kind>` with a
# known kind (name, uid, or word, which only scripts/build_pages_site.py
# reads). A malformed row (a hash with no kind, a typo in the kind) would
# otherwise be dropped in silence, and the old umbrella check raised on it, so
# it fails closed (INS-4713 review round 2). Each table is checked whenever it
# exists, whether or not the conf requires it. Only the count is printed.
table_rows_ok() {
  # $1 = table text, $2 = where it was read from (for the message)
  [ -n "$1" ] || return 0
  local bad_rows
  # shellcheck disable=SC2016  # perl code: $ is perl's, not the shell's
  bad_rows=$(printf '%s\n' "$1" | perl -ne '
    s/\r?\n\z//; @w = split " ";
    next if !@w || $w[0] =~ /^#/;
    $bad++ unless @w == 2 && $w[0] =~ /\A[0-9a-fA-F]{64}\z/ && $w[1] =~ /\A(?:name|uid|word)\z/;
    END { print $bad // 0 }') || die "table check (perl) failed"
  [ "$bad_rows" = 0 ] || die ".hooks/blocked-id-hashes.txt ($2) has $bad_rows malformed row(s): each must be '<64 hex> name|uid|word'"
}
table_rows_ok "$TABLE_BASE" "on the base"
table_rows_ok "$TABLE_SCAN" "in the change"
TABLE=$(printf '%s\n%s\n' "$TABLE_BASE" "$TABLE_SCAN")
TABLE_NAMES=$(printf '%s\n' "$TABLE" | awk '{ sub(/\r$/, "") } $1 !~ /^#/ && $2 == "name" { print $1 }') || die "awk failed"
TABLE_UIDS=$(printf '%s\n' "$TABLE" | awk '{ sub(/\r$/, "") } $1 !~ /^#/ && $2 == "uid" { print $1 }') || die "awk failed"
if [ -n "$REQUIRE_TABLE" ]; then
  # Checked on the scanned tree: a change that deletes or empties the table
  # fails closed, even though the base's hashes still apply to it.
  [ -n "$TABLE_SCAN" ] || die ".hooks/blocked-id-hashes.txt is missing from the scanned tree, and .hooks/phi-guard.conf requires it"
  scan_kinds=$(printf '%s\n' "$TABLE_SCAN" | awk '{ sub(/\r$/, "") } $1 !~ /^#/ && ($2 == "name" || $2 == "uid") { n++ } END { print n + 0 }') || die "awk failed"
  [ "$scan_kinds" -gt 0 ] || die ".hooks/blocked-id-hashes.txt lists no name or uid hash, and .hooks/phi-guard.conf requires it"
  # Since v6 no name hash is built in, so a table of uid rows alone would turn
  # name blocking and name redaction off in silence (INS-5173 review).
  scan_names=$(printf '%s\n' "$TABLE_SCAN" | awk '{ sub(/\r$/, "") } $1 !~ /^#/ && $2 == "name" { n++ } END { print n + 0 }') || die "awk failed"
  [ "$scan_names" -gt 0 ] || die ".hooks/blocked-id-hashes.txt lists no name hash, and .hooks/phi-guard.conf requires it (at least one 'name' row)"
fi
# sha256 of a lowercased participant name, one per line or space: the table's
# `name` kind and the test-only extras (no built-in hashes since v6, INS-5173).
# Every perl pass reads it (PHI_GUARD_NAME_HASHES), so a path is redacted the
# same way in every list it is printed in.
export PHI_GUARD_NAME_HASHES="$TABLE_NAMES ${PHI_GUARD_EXTRA_NAME_HASHES:-}"
# Tested on the hashes in force, not on the file: a table with no `name` row
# blocks no name either.
case "$PHI_GUARD_NAME_HASHES" in
  *[0-9a-fA-F]*) ;;
  *) echo "phi-guard: no name hashes configured (.hooks/blocked-id-hashes.txt is missing or has no name row); other rules still run." >&2 ;;
esac

files=()
while IFS= read -r -d '' f; do
  is_self "$f" || files+=("$f")
done < "$TMP/names"

# A name is printed with each control character (newline, tab) shown as `?`,
# so one finding is one line.
show() { printf '%s' "${1//[[:cntrl:]]/?}"; }

violations=""
add() { violations="${violations}
  [$1]
$(printf '%s\n' "$2" | sed 's/^/    /')
"; }

# NAMED: the hashed-name test, ONE copy, which every perl pass below starts
# with (INS-5087). phi_named_show(<path>) returns the path for printing with
# every `/` component that holds a blocked name replaced by
# `<redacted: blocked name>` (other control characters shown as `?`), or undef
# when no component holds one. The name pass (rule b) flags a path exactly
# when it is defined, and PARSE prints a content finding's path through it, so
# a blocked name is never printed in ANY list: v4 printed the whole path, name
# included, into the CI log. A component is tested as rule (b) describes: its
# whole text when it is a directory, its part before the first `_`, and each
# piece between `_ . -` and space; each lowercased three ways (ASCII, the grep
# -i folds, and Unicode when the component is valid UTF-8). Control
# characters are removed before hashing, as the path rules see the name, and
# the component is tested a second time with each one read as a space.
# shellcheck disable=SC2016  # perl code: $ is perl's, not the shell's
NAMED='
    use Digest::SHA ();
    BEGIN { %PHI_NH = map { lc($_) => 1 } split " ", ($ENV{PHI_GUARD_NAME_HASHES} // "") }
    sub phi_nh { return length($_[0]) && $PHI_NH{Digest::SHA::sha256_hex($_[0])} }
    sub phi_named_seg {
      my ($seg0, $dir) = @_;
      my @v;
      # control characters removed (as the path rules see the name), and
      # also read as separators, so `<name><TAB>x` cannot hide the name
      for my $seg (map { (my $x = $seg0) =~ s/[\x00-\x1f\x7f]/$_/g; $x } "", " ") {
        my $s = lc $seg;
        (my $t = $s) =~ s/\xc5\xbf/s/g; $t =~ s/\xc4[\xb0\xb1]/i/g; $t =~ s/\xe2\x84\xaa/k/g;
        push @v, $s, $t;
        my $u = $seg;
        if (utf8::decode($u)) { $u = lc $u; utf8::encode($u); push @v, $u }
      }
      for my $x (@v) {
        return 1 if $dir && phi_nh($x);
        return 1 if $x =~ /^([^_]*)_/ && phi_nh($1);
        for my $c (split m{[_.\- ]}, $x) { return 1 if phi_nh($c) }
      }
      return 0;
    }
    sub phi_named_show {
      my @p = split m{/}, $_[0], -1;
      my $hit = 0;
      for my $k (0 .. $#p) {
        if (phi_named_seg($p[$k], $k < $#p)) { $p[$k] = "<redacted: blocked name>"; $hit = 1 }
        else { $p[$k] =~ s/[\x00-\x1f\x7f]/?/g }
      }
      return $hit ? join("/", @p) : undef;
    }
'

# PARSE: the patch reader every content pass starts with (after NAMED). It tracks each hunk's
# remaining old and new line counts from `@@ -a,b +c,d @@` (a count left out is
# 1) and reads `diff --git`, `---`, `+++` and `@@` as headers ONLY when both
# counts are 0. Inside a hunk every line is content: an added line whose own
# text is `++ b/<name>` shows as `+++ b/<name>`, and a reader that matched
# headers by regex alone took it for a new file (the old reader skipped every
# added line starting `++`). `\ No newline at end of file` counts for neither
# side. Any other line inside a hunk, or a patch that ends inside one, is an
# error (fail closed).
# Header: git writes `+++ b/<name>`, or `+++ "b/<C-quoted name>"` for a name
# with a quote, backslash or control character, either one followed by a tab
# when the name holds a space. v3 accepted that tab only after an unquoted
# name, so `my "notes".json` (quoted AND holding a space) matched no header,
# and its lines were read as a skipped file's (INS-4770). Any other `+++ `
# header line (not /dev/null) is now an error: fail closed, never skip. The
# quoted name is unquoted with every escape git writes (\a \b \t \n \v \f \r,
# \" \\ and \ooo octal); a file named in PHI_GUARD_SKIP
# (newline-separated exact names) is skipped; then each control character is
# printed as `?`, as show() does for paths. For each added line of a scanned
# file, the rule code after PARSE sees $f (path), $ln (line number), $l
# (the text after the `+`) and $self (1 when the file is named in
# PHI_GUARD_SELF, newline-separated exact names). A file name that matches the
# secret pattern (PHI_GUARD_SECRET_RE, with control characters removed, as
# the path rules see it) is never printed: $f is then a fixed placeholder, so
# no content list (DOB, CPR, secret, uid) can carry the name to a CI log.
# Otherwise a component holding a blocked name is redacted (NAMED, above).
# shellcheck disable=SC2016  # perl code: $ is perl's, not the shell's
PARSE="$NAMED"'
    BEGIN { %CE = (a => "\a", b => "\b", t => "\t", n => "\n", v => "\x0b", f => "\f", r => "\r"); %S = map { $_ => 1 } split /\n/, ($ENV{PHI_GUARD_SKIP} // ""); %SF = map { $_ => 1 } split /\n/, ($ENV{PHI_GUARD_SELF} // ""); $ho = $hn = 0; die "phi-guard: PHI_GUARD_SP unset\n" unless length($ENV{PHI_GUARD_SP} // ""); $SP = qr/$ENV{PHI_GUARD_SP}/; die "phi-guard: PHI_GUARD_SECRET_RE unset\n" unless length($ENV{PHI_GUARD_SECRET_RE} // ""); $SEC = qr/$ENV{PHI_GUARD_SECRET_RE}/ }
    END { if ($ho > 0 || $hn > 0) { print STDERR "phi-guard: patch ended inside a hunk\n"; $? = 3 } }
    if ($ho <= 0 && $hn <= 0) {
      if (/^diff --git /) { $f = ""; $skip = 1; next }
      if (/^\+\+\+ (?:"b\/(.*)"|b\/(.*?))\t?$/) { ($f, $q) = defined $1 ? ($1, 1) : ($2, 0); $f =~ s/\\([0-7]{3}|.)/length($1) == 3 ? chr(oct($1)) : exists $CE{$1} ? $CE{$1} : $1/ge if $q; $skip = $S{$f} ? 1 : 0; $self = $SF{$f} ? 1 : 0; ($fs = $f) =~ s/[\x00-\x1f\x7f]//g; if ($fs =~ $SEC) { $f = "(a file name redacted: it matches a secret pattern)" } elsif (defined($r = phi_named_show($f))) { $f = $r } else { $f =~ s/[\x00-\x1f\x7f]/?/g } next }
      die "phi-guard: unreadable +++ header in the patch\n" if /^\+\+\+ / && !/^\+\+\+ \/dev\/null$/;
      if (/^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/) { $ho = defined $1 ? $1 : 1; $n = $2; $hn = defined $3 ? $3 : 1; next }
      next;
    }
    next if /^\\/;
    $c = substr($_, 0, 1);
    if ($c eq "-") { $ho--; next }
    if ($c eq " ") { $ho--; $hn--; $n++; next }
    die "phi-guard: unexpected line inside a hunk\n" unless $c eq "+";
    $hn--;
    $ln = $n++;
    next if $skip;
    $l = substr($_, 1);
'

# The secret pattern, ONE copy: bash matches file names with it (rule a-g
# block), perl matches added lines with it (rule d) and redacts names in
# PARSE. Valid as both a bash ERE and a perl regex. Set here, so the caller
# cannot change it.
SECRET_RE='(sntryu_[a-f0-9]{16,}|AKIA[0-9A-Z]{16}|sk-[a-zA-Z0-9]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|xox[baprs]-[0-9a-zA-Z-]{10,}|pypi-AgE[A-Za-z0-9_-]{20,})'
export PHI_GUARD_SECRET_RE="$SECRET_RE"
SELF_LIST=$(printf '%s\n' "${SELF[@]}")

if [ "${#files[@]}" -gt 0 ]; then
  # a. Signal / model binaries by extension — belong on GCS / Modal, never git.
  # b. PHI-shaped PATHS: production pulls, per-recording / per-epoch exports,
  #    hypnogram dumps, and a path segment that names an external participant.
  #    That last rule matches by hash, so no name is written here: each path
  #    is lowercased, cut into components, and each component hashed (sha256);
  #    a hit on the table's `name` kind or
  #    PHI_GUARD_EXTRA_NAME_HASHES flags the path. The components are: every
  #    whole directory name; the part of any `/` segment before its first `_`
  #    (as `<name>/` and `<name>_` did in nexus-cloud's pattern); and every
  #    piece of the path split at `/ _ . - ` and space (the umbrella's
  #    id-hash-check.py). The path is lowercased three ways: ASCII only, with
  #    the grep -i folds (see PHI_GUARD_SP), and, when it is valid UTF-8, with
  #    Unicode lowercasing (Ø to ø), as Python's str.lower() did.
  # f. A name holding ANY control character (newline, CR, tab, …) is a
  #    violation by itself: bash's `$` does not match before a trailing
  #    newline, so `night.edf<NL>` would pass rule (a). Rules (a) and (b) then
  #    match the name with its control characters removed, so the report still
  #    says what the name looks like.
  # g. A name that is not valid UTF-8 is a violation by itself (INS-4713): the
  #    umbrella's old Python check failed closed on one in a UTF-8 locale, and
  #    no tool can show such a name reliably. Rename it.
  #    All of them match each name in bash, one array element at a time (the
  #    hashed components and UTF-8 validity are found by one perl pass first).
  BIN_RE='\.(edf|rec|fif|pt|pth|ckpt|onnx|joblib|pkl|npz|npy|h5|hdf5)$'
  PHI_RE='((^|/)production_[^/]*\.json$|(^|/)hypnograms/|_perepoch|per_epoch|_served_hypnograms|_quality\.json$)'
  # One perl pass prints `n<TAB><index><TAB><redacted name>` for each name
  # with a hashed component (NAMED decides, and builds the name to print) and
  # `u<TAB><index>` for each name that is not valid UTF-8. It sees the name
  # with control characters removed, as rules (a) and (b) do. The redacted
  # name holds no tab or newline (control characters are shown as `?`).
  printf '%s\0' "${files[@]}" > "$TMP/paths" || die "could not write the name list"
  # shellcheck disable=SC2016  # perl code: $ is perl's, not the shell's
  named_idx=$(perl -0 -ne "$NAMED"'
      BEGIN { $i = -1 }
      $i++; chomp;
      ($raw = $_) =~ s/[\x00-\x1f\x7f]//g;
      print "u\t$i\n" unless utf8::decode(my $u = $raw);
      print "n\t$i\t$r\n" if defined($r = phi_named_show($_));
    ' "$TMP/paths") || die "name-segment scan (perl) failed"
  named=(); badutf=(); named_show=()
  while IFS=$'\t' read -r kind i shown; do
    case "$kind" in n) named[i]=1; named_show[i]="$shown" ;; u) badutf[i]=1 ;; esac
  done <<< "$named_idx"
  # A secret in a file NAME: the umbrella's old scan read every `+` line of
  # the patch, the `+++ b/<name>` header included, so it caught one there.
  # SECRET_RE is set once, below PARSE, for names and content alike.
  # A name that matches a secret pattern is never printed, in ANY list: it is
  # shown as a fixed placeholder wherever another rule also flags it, so the
  # secret cannot reach a CI log through the binary or PHI-path list.
  bin=""; phi=""; ctl=""; enc=""; snm=0
  for i in "${!files[@]}"; do
    f="${files[i]}"
    s="${f//[[:cntrl:]]/}"
    # the same name with the grep -i letter folds applied (see PHI_GUARD_SP)
    sf="${s//$'\xc5\xbf'/s}"; sf="${sf//$'\xc4\xb1'/i}"; sf="${sf//$'\xc4\xb0'/i}"; sf="${sf//$'\xe2\x84\xaa'/k}"
    if [[ $s =~ $SECRET_RE ]]; then
      snm=$((snm + 1)); d="(a file name redacted: it matches a secret pattern)"
    elif [ -n "${named[i]:-}" ]; then
      # a blocked name is never printed, in ANY list (INS-5087)
      d="${named_show[i]}"
    else
      d=$(show "$f")
    fi
    [ "$s" != "$f" ] && ctl="${ctl}${d}"$'\n'
    [ -n "${badutf[i]:-}" ] && enc="${enc}${d}"$'\n'
    [ -n "${named[i]:-}" ] && phi="${phi}${d}"$'\n'
    [ "$s" = "$f" ] && [ -n "$BIN_BY_DESIGN" ] && [[ $f =~ $BIN_BY_DESIGN ]] && continue
    shopt -s nocasematch
    if [[ $s =~ $BIN_RE ]] || [[ $sf =~ $BIN_RE ]]; then bin="${bin}${d}"$'\n'; fi
    if [ -z "${named[i]:-}" ] && { [[ $s =~ $PHI_RE ]] || [[ $sf =~ $PHI_RE ]]; }; then
      shopt -u nocasematch
      if ! { [ "$s" = "$f" ] && [ -n "$PATH_BY_DESIGN" ] && [[ $f =~ $PATH_BY_DESIGN ]]; }; then
        phi="${phi}${d}"$'\n'
      fi
    fi
    shopt -u nocasematch
  done
  [ -n "$enc" ] && add "file name is not valid UTF-8 — rename it" "${enc%$'\n'}"
  [ "$snm" -gt 0 ] && add "secret pattern in a file name — rename it" "$snm file name(s) (redacted: the name is the secret)"
  [ -n "$ctl" ] && add "file name contains a control character (shown as ?) — rename it" "${ctl%$'\n'}"
  [ -n "$bin" ] && add "signal/model binary — store on GCS/Modal, not git" "${bin%$'\n'}"
  [ -n "$phi" ] && add "PHI-shaped path — production pull / per-recording export / named participant" "${phi%$'\n'}"
fi

if [ -s "$TMP/names" ]; then
  # c. PHI-shaped CONTENT in the added lines: date-of-birth keys and Danish CPR
  #    numbers. Deliberately NOT names/emails — lib/nexus_cloud/identities.py and
  #    firestore.rules carry those by design; a DOB or a CPR never belongs here.
  # d. Secrets (a coarse net; gitleaks in secret-scan.yml is the real tool).
  #    Reported as path:line per rule (INS-4518: this used to print the
  #    matched DOB/CPR line itself); a value is never echoed.
  #    perl reads bytes, so `/i` folds ASCII only: the Danish key's ø is listed
  #    in both cases, UTF-8 and Latin-1, and s and i also match the grep -i
  #    folds (see PHI_GUARD_SP). Whitespace before the `:` or `=` is $SP.
  #    perl reads the saved patch; its own status is checked. Both perl passes
  #    start with the same patch reader, PARSE (above).
  #    This block runs outside the non-`self` one: (c) skips `self` files, but
  #    (d) reads every file, the guard's own included (none of them holds a
  #    secret, and the old umbrella hook scanned them; INS-4713 review round
  #    2). A test that needs a key-shaped string builds it at runtime.
  content=$(PHI_GUARD_SKIP="" PHI_GUARD_SELF="$SELF_LIST" perl -ne "$PARSE"'
    BEGIN { $S1 = qr/(?:s|\xc5\xbf)/i; $I1 = qr/(?:i|\xc4[\xb0\xb1])/i }
    $at = "$f:$ln";
    print "secret\t$at\n" if $l =~ $SEC;
    next if $self;
    print "dob\t$at\n" if $l =~ /["\x27]?(dob|date_of_b${I1}rth|b${I1}rth_date|b${I1}rthdate|fod${S1}el${S1}dato|f(?:\xc3\xb8|\xc3\x98|\xf8|\xd8)d${S1}el${S1}dato)["\x27]?$SP*[:=]/i;
    print "cpr\t$at\n" if $l =~ /\b[0-3][0-9][01][0-9][0-9]{2}-[0-9]{4}\b/;
  ' "$TMP/diff") || die "content scan (perl) failed"
  pick() { printf '%s\n' "$content" | awk -F '\t' -v r="$1" '$1 == r { print $2 }'; }
  dob=$(pick dob) || die "awk failed"
  cpr=$(pick cpr) || die "awk failed"
  sec=$(pick secret) || die "awk failed"
  [ -n "$dob" ] && add "date-of-birth field in added content" "$dob"
  [ -n "$cpr" ] && add "Danish CPR-shaped number (DDMMYY-SSSS) in added content" "$cpr"
  [ -n "$sec" ] && add "secret pattern in added content — token/key/credential (match redacted)" "$sec"
fi

if [ "${#files[@]}" -gt 0 ]; then

  # e. Firebase-uid-shaped tokens: 28 alphanumerics with a letter and a digit,
  #    bounded by anything but an alphanumeric (so `_` and `-` are boundaries:
  #    `{wid}__{uid}` composites and `export-<uid>.json` are caught; INS-4518).
  #    INS-4502: a participant's uid sat in ~30 tracked files. A token counts
  #    when ANY of these holds:
  #      - the line names a uid context: uid, user_id, userId, users/, owner,
  #        scorer, local_id;
  #      - the token is a path segment: `/` right before or after it (gs://,
  #        Firestore paths such as user_recordings/, access/, researchers/),
  #        or the second half of a `{a}__{b}` composite doc id;
  #      - the token is a whole `backtick` span (wrapped prose lines);
  #      - the token is a bare mapping key: the first thing on the line
  #        (after indent and an optional `- `), optionally quoted, followed by
  #        `:` and a space or the line end (a YAML or JSON key; INS-4518);
  #        or a double-quoted key anywhere on the line, `"<token>":` with or
  #        without a space (`{"<uid>":1}`);
  #      - the line is a Markdown table row (uid columns are labelled only in
  #        the header row, which the diff may not include);
  #      - the line carries an email address (uid/email pairs in sets, maps).
  #    Before matching, the diff's own leading `+` is stripped (so a path at
  #    column 0 is a path), and escapes are decoded, up to three rounds so a
  #    double encoding such as `%252F` decodes too (INS-4518): every percent
  #    escape `%XX` and `\xNN` escape reads as its byte (`%2F` as `/`, the
  #    Firebase Storage URL shape `o/users%2F<uid>%2F...`; `%3A` as `:`), an
  #    HTML entity `&#47;`, `&#x2F;`, `&sol;`, `&amp;` reads as its character,
  #    a JSON `\/` reads as `/`, and other JSON escapes (`\n`, `\t`, `\"`,
  #    `\uXXXX` ...) read as a space, so `"uid\t<uid>\n"` keeps its
  #    boundaries. All of these decode BEFORE the base64 blanking below, so a
  #    percent- or JSON-escaped base64 blob is still one run.
  #    A line is flagged when the OLD rule flags it (the rule exactly as the
  #    guard on staging and the portal guard had it: only `%2F`, `%2B`, `%3D`
  #    decoded, every 200+ base64 run blanked, `-` not a boundary; kept
  #    verbatim as old_rule below), OR when any NEW stage does. The new
  #    stages are the raw line and the line after each decoding round:
  #    decoding alone could hide a token the raw line shows (an escape that
  #    decodes to a letter joins the token, `<uid>%41` becomes 29 characters;
  #    one that decodes to `+` or a trailing `=` turns the base64 exception
  #    below on). So the rule is a superset of the old one by construction,
  #    and each new stage can only add findings to it. The rest of this
  #    comment describes the new stages.
  #    Base64: a run of 200+ base64 characters (notebook image output) is
  #    blanked, and the rest of the line is still checked, when the run holds
  #    a `+`, ends in `=` padding, or is 1000+ characters long. A long run with
  #    none of these is a path, not an image (INS-4518: a 200+ char path made
  #    only of base64 characters was blanked). The path rule does not fire
  #    when the run of base64 characters around the token holds a `+` or ENDS
  #    in `=` padding (a short or wrapped base64 block, where `/` is data, not
  #    a path separator). An `=` inside the run is an assignment, so
  #    `--prefix=recordings/<uid>/` and `P=recordings/<uid>/x` are caught.
  #    Known misses: a bare value with none of the shapes above (a quoted
  #    string or call argument with no uid word on the line), a path whose
  #    run of base64 characters holds a `+` (`base+/<uid>/x`), an escape
  #    nested more than three deep, and HTML entities other than the four
  #    above (`&#0047;` with leading zeros decodes; `&slash;` does not exist).
  #    Known false positives: any 28-char token with a letter and a digit on a
  #    line that holds `uid` as a substring (`uuid`, `guid`), `owner` or
  #    `scorer`; on a line starting with `|` (Markdown table row, but also a
  #    shell continuation line); wrapped in backticks; first on a line before
  #    `: `; double-quoted before `:`; or next to a `/` in a wrapped base64
  #    line with no `+` and no trailing `=`. So a 28-char camelCase name with a digit, on a line that
  #    takes a uid argument, is blocked. Rename it or fix the pattern here.
  #    Measured 2026-12-10 (INS-4518) over the whole tree as if added: no such
  #    non-uid token.
  #    Reported as path:line ONLY, never the value. Placeholders pass: docs
  #    write `<uid>`, tests `TEST_UID_A` (not 28 alphanumerics) or, where a
  #    test needs a real-shaped id, one starting `ZZZZtestuid`. A test that
  #    needs a real staff uid reads it from the module that owns it
  #    (identities.py etc.).
  #
  #    Exempt BY DESIGN: the files a repo lists as `uid-by-design` in
  #    .hooks/phi-guard.conf, because their behaviour needs real uids
  #    (nexus-cloud: Mark, 9 Dec 2026, INS-4513). THESE LISTS ONLY SHRINK.
  #    Every other file stays guarded; do not add a file to make a check go
  #    green. The list holds exact repo paths, compared as whole strings: a
  #    copy at any other path is guarded, and with --no-renames a file moved
  #    OUT of the list is scanned in full. A file moved INTO an exempt path is
  #    exempt from this rule only, like any edit there; review owns that path.
  #    The exemption covers rule (e) alone: binary, PHI-path, DOB, CPR, secret
  #    and hashed-identifier checks run on these files like any other.
  uidhits=$(PHI_GUARD_SKIP=$(printf '%s\n' "${SELF[@]}" ${UID_BY_DESIGN[@]+"${UID_BY_DESIGN[@]}"}) perl -ne "$PARSE"'
    # OLD: the uid rule exactly as the guard on staging (d46b9103) and the
    # portal guard (nexus-portal 8846004a) had it; the two are the same
    # code. Copied verbatim from its first decode to its hit test; only the
    # hit (print + last) became `return 1`. It sees the same raw line, after
    # the same UID_BY_DESIGN skip, so whatever the old rule flagged, this
    # rule flags. scripts/tests/test_phi_guard.py pins this body by hash
    # and checks the superset against the staging guard on generated lines.
    sub old_rule {
      local $l = $_[0];
      $l =~ s{%2F}{/}gi;
      $l =~ s{%2B}{+}gi;
      $l =~ s{%3D}{=}gi;
      $l =~ s{\\/}{/}g;
      $l =~ s{[A-Za-z0-9+/=]{200,}}{ }g;
      $l =~ s{\\u[0-9A-Fa-f]{4}}{ }g;
      $l =~ s{\\[nrtbf"\\]}{ }g;
      $ctx = ($l =~ /uid|user_?id|users\/|owner|scorer|local_id/i)
          || ($l =~ /^\s*\|/)
          || ($l =~ /[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}/);
      while ($l =~ /(?<![A-Za-z0-9-])([A-Za-z0-9]{28})(?![A-Za-z0-9-])/g) {
        ($t, $s, $e) = ($1, $-[1], $+[1]);
        next if $t =~ /^ZZZZtestuid/;
        next unless $t =~ /[0-9]/ && $t =~ /[A-Za-z]/;
        $pre = $s > 0 ? substr($l, $s - 1, 1) : "";
        $post = substr($l, $e, 1);
        $pre2 = $s > 1 ? substr($l, $s - 2, 2) : "";
        ($rs, $re) = ($s, $e);
        $rs-- while $rs > 0 && substr($l, $rs - 1, 1) =~ m{[A-Za-z0-9+/=]};
        $re++ while $re < length($l) && substr($l, $re, 1) =~ m{[A-Za-z0-9+/=]};
        $run = substr($l, $rs, $re - $rs);
        $path = ($pre eq "/" || $post eq "/") && $run !~ /\+/ && $run !~ /=$/;
        if ($ctx || $path || $pre2 eq "__" || ($pre eq "`" && $post eq "`")) {
          return 1;
        }
      }
      return 0;
    }
    if (old_rule($l)) { print "$f:$ln\n"; next }
    # NEW stages: stage 0 is the raw line; stages 1-3 are the line after each
    # decoding round. A hit at ANY stage counts.
    @st = ($l);
    for $round (1 .. 3) {
      $was = $l;
      $l =~ s{%([0-9A-Fa-f]{2})}{chr(hex($1))}ge;
      $l =~ s{\\x([0-9A-Fa-f]{2})}{chr(hex($1))}ge;
      $l =~ s{&#0*([0-9]{1,3});}{$1 < 256 ? chr($1) : " "}ge;
      $l =~ s{&#[xX]0*([0-9A-Fa-f]{1,2});}{chr(hex($1))}ge;
      $l =~ s{&sol;}{/}gi;
      $l =~ s{&amp;}{&}gi;
      last if $l eq $was;
      push @st, $l;
    }
    STAGE: for $l (@st) {
      $l =~ s{\\/}{/}g;
      $l =~ s{([A-Za-z0-9+/=]{200,})}{($1 =~ /\+/ || $1 =~ /=$/ || length($1) >= 1000) ? " " : $1}ge;
      $l =~ s{\\u[0-9A-Fa-f]{4}}{ }g;
      $l =~ s{\\[nrtbf"\\]}{ }g;
      $ctx = ($l =~ /uid|user_?id|users\/|owner|scorer|local_id/i)
          || ($l =~ /^$SP*\|/)
          || ($l =~ /[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}/);
      while ($l =~ /(?<![A-Za-z0-9])([A-Za-z0-9]{28})(?![A-Za-z0-9])/g) {
        ($t, $s, $e) = ($1, $-[1], $+[1]);
        next if $t =~ /^ZZZZtestuid/;
        next unless $t =~ /[0-9]/ && $t =~ /[A-Za-z]/;
        $pre = $s > 0 ? substr($l, $s - 1, 1) : "";
        $post = substr($l, $e, 1);
        $pre2 = $s > 1 ? substr($l, $s - 2, 2) : "";
        ($rs, $re) = ($s, $e);
        $rs-- while $rs > 0 && substr($l, $rs - 1, 1) =~ m{[A-Za-z0-9+/=]};
        $re++ while $re < length($l) && substr($l, $re, 1) =~ m{[A-Za-z0-9+/=]};
        $run = substr($l, $rs, $re - $rs);
        $path = ($pre eq "/" || $post eq "/") && $run !~ /\+/ && $run !~ /=$/;
        $key = (substr($l, 0, $s) =~ /^$SP*(?:-$SP+)?["\x27]?$/ && substr($l, $e) =~ /^["\x27]?$SP*:(?:$SP|$)/)
            || ($pre eq "\"" && substr($l, $e) =~ /^"$SP*:/);
        if ($ctx || $path || $key || $pre2 eq "__" || ($pre eq "`" && $post eq "`")) {
          print "$f:$ln\n";
          last STAGE;
        }
      }
    }
  ' "$TMP/diff") || die "uid scan (perl) failed"
  [ -n "$uidhits" ] && add "Firebase-uid-shaped token in added content (value not shown; write <uid>, TEST_UID_A or a ZZZZtestuid… id)" "$uidhits"
fi

# h. Blocked uids by hash (the umbrella's rule, INS-1759): every 28-character
#    alphanumeric token in an added line, in ANY file (the guard's own files
#    and uid-by-design files included: a uid listed in the table belongs
#    nowhere), is hashed; a hit on the table's `uid` kind or
#    PHI_GUARD_EXTRA_UID_HASHES blocks it. Checked on the raw line and after
#    each decoding round of rule (e). Context-free, so it catches a listed
#    uid that rule (e)'s shapes miss.
#    It runs OUTSIDE the block above, which runs only when a non-`self` file
#    changed, so a change that touches only the guard's own files (a test
#    that pastes a listed uid) is still scanned (INS-4713 review round 1).
if [ -s "$TMP/names" ]; then
  uid_hashes="$TABLE_UIDS ${PHI_GUARD_EXTRA_UID_HASHES:-}"
  if [[ $uid_hashes =~ [0-9a-fA-F] ]]; then
    # shellcheck disable=SC2016  # perl code: $ is perl's, not the shell's
    hashhits=$(PHI_GUARD_SKIP="" PHI_GUARD_UID_HASHES="$uid_hashes" perl -MDigest::SHA=sha256_hex -ne "$PARSE"'
      BEGIN { %U = map { lc($_) => 1 } split " ", $ENV{PHI_GUARD_UID_HASHES} }
      @st = ($l);
      for $round (1 .. 3) {
        $was = $l;
        $l =~ s{%([0-9A-Fa-f]{2})}{chr(hex($1))}ge;
        $l =~ s{\\x([0-9A-Fa-f]{2})}{chr(hex($1))}ge;
        $l =~ s{&#0*([0-9]{1,3});}{$1 < 256 ? chr($1) : " "}ge;
        $l =~ s{&#[xX]0*([0-9A-Fa-f]{1,2});}{chr(hex($1))}ge;
        $l =~ s{&sol;}{/}gi;
        $l =~ s{&amp;}{&}gi;
        last if $l eq $was;
        push @st, $l;
      }
      HSTAGE: for $v (@st) {
        while ($v =~ /(?<![A-Za-z0-9])([A-Za-z0-9]{28})(?![A-Za-z0-9])/g) {
          if ($U{sha256_hex($1)}) { print "$f:$ln\n"; last HSTAGE }
        }
      }
    ' "$TMP/diff") || die "blocked-uid scan (perl) failed"
    [ -n "$hashhits" ] && add "blocked uid (matched by hash in .hooks/blocked-id-hashes.txt; value not shown) — use an opaque subject id" "$hashhits"
  fi
fi

if [ -n "$violations" ]; then
  echo ""
  echo "🚫 PHI/secret/binary guard blocked this change:"
  echo "$violations"
  echo "  Binaries go on GCS/Modal, secrets in env, derived data under opaque subject"
  echo "  ids, production pulls stay untracked. False positive? Fix the canonical guard"
  echo "  (biomarker-portal scripts/phi-guard/phi-guard.sh) and vendor it; never edit"
  echo "  .hooks/phi-guard.sh by hand."
  echo "  A bypass is Mark's call, never an agent's."
  echo ""
  exit 1
fi
[ "$MODE" = "--range" ] && echo "phi-guard: clean (no PHI-shaped paths, DOB/CPR content, uid-shaped tokens, secrets, or signal/model binaries)."
exit 0
