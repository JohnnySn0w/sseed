#!/usr/bin/env bash
# credential_env_line_restore.sh -- put a retired env assignment back
# (rollback for credential_env_line_retire.sh, T-2870 r4). Value-blind.
#
# Usage: credential_env_line_restore.sh --env-file PATH --rollback PATH \
#          --var NAME --owner ACCOUNT
# Exit codes: 10 usage, 20 file checks, 21 owner, 23 name already present,
#   24 rollback copy malformed, 30 pre-mv verification failed.
set -euo pipefail
set +x
export LC_ALL=C
umask 077
G=/usr/bin/grep

die() { echo "STOP: $2" >&2; exit "$1"; }

ENVF=""; VARNAME=""; RB=""; OWNER=""
while [ $# -gt 0 ]; do
  case "$1" in
    --env-file) [ $# -ge 2 ] || die 10 "missing value for --env-file"; ENVF=$2; shift 2 ;;
    --var)      [ $# -ge 2 ] || die 10 "missing value for --var"; VARNAME=$2; shift 2 ;;
    --rollback) [ $# -ge 2 ] || die 10 "missing value for --rollback"; RB=$2; shift 2 ;;
    --owner)    [ $# -ge 2 ] || die 10 "missing value for --owner"; OWNER=$2; shift 2 ;;
    *) die 10 "unknown argument" ;;
  esac
done
{ [ -n "$ENVF" ] && [ -n "$VARNAME" ] && [ -n "$RB" ] && [ -n "$OWNER" ]; } \
  || die 10 "usage: --env-file PATH --rollback PATH --var NAME --owner ACCOUNT"
[[ "$VARNAME" =~ ^[A-Z_][A-Z0-9_]*$ ]] || die 10 "--var must match ^[A-Z_][A-Z0-9_]*\$"

PAT="^(export[[:space:]]+)?${VARNAME}="
cnt_e() { $G -acE -- "$1" "$2" || true; }
cnt_f() { $G -acF -- "$1" "$2" || true; }
cnt_l() { $G -ac '' -- "$1" || true; }

[ "$(id -un)" = "$OWNER" ] || die 21 "running user is not $OWNER"
for f in "$ENVF" "$RB"; do
  { [ -f "$f" ] && [ ! -L "$f" ]; } || die 20 "not a regular non-symlink file"
  [ "$(stat -c '%U %h' -- "$f")" = "$OWNER 1" ] || die 20 "file must be owned by $OWNER with link count 1"
done
[ "$(stat -c '%a' -- "$ENVF")" = 600 ] || die 20 "env file must have mode 600"
{ [ "$(cnt_l "$RB")" = 1 ] && [ "$(cnt_e "$PAT" "$RB")" = 1 ]; } || die 24 "rollback copy is not exactly one assignment line"
[ "$(cnt_f "$VARNAME" "$ENVF")" = 0 ] || die 23 "env file already mentions the name"
if [ -s "$ENVF" ]; then
  LASTHEX=$(tail -c2 -- "$ENVF" | od -An -tx1 | tr -d ' \n')
  case "$LASTHEX" in
    *5c|5c0a) die 20 "env file last line ends in a backslash" ;;
  esac
fi

TMP=$(mktemp "$ENVF.restore.XXXXXX") || die 30 "could not create temporary file"
trap 'rm -f -- "$TMP"' EXIT

cat -- "$ENVF" > "$TMP"
if [ -s "$TMP" ]; then
  LASTBYTE=$(tail -c1 -- "$TMP" | od -An -tx1 | tr -d ' ')
  [ "$LASTBYTE" = 0a ] || printf '\n' >> "$TMP"
fi
cat -- "$RB" >> "$TMP"

[ "$(cnt_e "$PAT" "$TMP")" = 1 ] || die 30 "assignment count after restore is not 1"
[ "$(cnt_l "$TMP")" = "$(( $(cnt_l "$ENVF") + 1 ))" ] || die 30 "line count mismatch"
chmod --reference="$ENVF" -- "$TMP"
mv -f -- "$TMP" "$ENVF"

echo "envf_assignments=$(cnt_e "$PAT" "$ENVF") envf_lines=$(cnt_l "$ENVF")"
stat -c '%U %a %n' -- "$ENVF"
