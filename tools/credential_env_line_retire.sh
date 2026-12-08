#!/usr/bin/env bash
# credential_env_line_retire.sh -- move ONE env assignment out of an env file
# into a locked rollback copy (T-2870 r4). Value-blind: prints only counts,
# modes, paths and unit state, never a line from either file. Keep set -x off.
#
# Usage: credential_env_line_retire.sh --env-file PATH --var NAME \
#          --rollback PATH --owner ACCOUNT [--unit UNIT]
# Exit codes: 10 usage, 20 file checks, 21 owner, 22 assignment count,
#   23 mention count, 24 show-environment failed, 25 unit carries var,
#   26 rollback path exists/unusable, 30 pre-mv verification failed.
set -euo pipefail
set +x
export LC_ALL=C
umask 077
G=/usr/bin/grep

die() { echo "STOP: $2" >&2; exit "$1"; }

ENVF=""; VARNAME=""; RB=""; OWNER=""; UNIT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --env-file) [ $# -ge 2 ] || die 10 "missing value for --env-file"; ENVF=$2; shift 2 ;;
    --var)      [ $# -ge 2 ] || die 10 "missing value for --var"; VARNAME=$2; shift 2 ;;
    --rollback) [ $# -ge 2 ] || die 10 "missing value for --rollback"; RB=$2; shift 2 ;;
    --owner)    [ $# -ge 2 ] || die 10 "missing value for --owner"; OWNER=$2; shift 2 ;;
    --unit)     [ $# -ge 2 ] || die 10 "missing value for --unit"; UNIT=$2; shift 2 ;;
    *) die 10 "unknown argument" ;;
  esac
done
{ [ -n "$ENVF" ] && [ -n "$VARNAME" ] && [ -n "$RB" ] && [ -n "$OWNER" ]; } \
  || die 10 "usage: --env-file PATH --var NAME --rollback PATH --owner ACCOUNT [--unit UNIT]"
[[ "$VARNAME" =~ ^[A-Z_][A-Z0-9_]*$ ]] || die 10 "--var must match ^[A-Z_][A-Z0-9_]*\$"

PAT="^(export[[:space:]]+)?${VARNAME}="
cnt_e() { $G -acE -- "$1" "$2" || true; }
cnt_f() { $G -acF -- "$1" "$2" || true; }
cnt_l() { $G -ac '' -- "$1" || true; }

{ [ -f "$ENVF" ] && [ ! -L "$ENVF" ]; } || die 20 "env file is not a regular non-symlink file"
[ "$(stat -c '%U %a %h' -- "$ENVF")" = "$OWNER 600 1" ] \
  || die 20 "env file must be owned by $OWNER, mode 600, link count 1"
[ "$(id -un)" = "$OWNER" ] || die 21 "running user is not $OWNER"
[ "$(cnt_e "$PAT" "$ENVF")" = 1 ] || die 22 "assignment count in env file is not exactly 1"
[ "$(cnt_f "$VARNAME" "$ENVF")" = 1 ] \
  || die 23 "name appears on other lines (comment, indent or suffix)"
# The file is bash-sourced. Refuse a target assignment that continues onto another
# physical line: removing only its first line would leave active shell syntax behind.
$G -aE -- "$PAT" "$ENVF" | bash -n >/dev/null 2>&1 \
  || die 22 "assignment is not one self-contained bash line"
ASSIGNHEX=$($G -aE -- "$PAT" "$ENVF" | tail -c2 | od -An -tx1 | tr -d ' \n')
case "$ASSIGNHEX" in
  *5c|5c0a) die 22 "assignment ends in a backslash continuation" ;;
esac

if [ -n "$UNIT" ]; then
  UENV=$(systemctl --user show-environment) || die 24 "systemctl --user show-environment failed"
  if $G -aqE -- "^${VARNAME}=" <<<"$UENV"; then
    die 25 "user manager environment carries the variable"
  fi
  UENV=""
fi

{ [ -n "$(dirname -- "$RB")" ] && [ -d "$(dirname -- "$RB")" ]; } || die 26 "rollback directory missing"
{ [ ! -e "$RB" ] && [ ! -L "$RB" ]; } || die 26 "rollback path already exists"

TMP=""; RB_MADE=0; DONE=0
cleanup() {
  if [ "$DONE" != 1 ]; then
    [ -z "$TMP" ] || rm -f -- "$TMP"
    [ "$RB_MADE" != 1 ] || rm -f -- "$RB"
  fi
}
trap cleanup EXIT

TMP=$(mktemp "$ENVF.retire.XXXXXX") || die 30 "could not create temporary file"
( set -C; : > "$RB" ) || die 26 "could not create rollback file exclusively"
RB_MADE=1

$G -aE -- "$PAT" "$ENVF" >| "$RB"
$G -avE -- "$PAT" "$ENVF" >| "$TMP" || [ "$?" = 1 ]

{ [ "$(cnt_l "$RB")" = 1 ] && [ "$(cnt_e "$PAT" "$RB")" = 1 ]; } || die 30 "rollback copy verification failed"
[ "$(cnt_f "$VARNAME" "$TMP")" = 0 ] || die 30 "new env file still mentions the name"
[ "$(cnt_l "$TMP")" = "$(( $(cnt_l "$ENVF") - 1 ))" ] || die 30 "new env file line count mismatch"
S0=$(stat -c %s -- "$ENVF")
S1=$(( $(stat -c %s -- "$TMP") + $(stat -c %s -- "$RB") ))
{ [ "$S1" = "$S0" ] || [ "$S1" = "$((S0 + 1))" ]; } || die 30 "byte-size mismatch"

chmod --reference="$ENVF" -- "$TMP"
mv -f -- "$TMP" "$ENVF"
DONE=1

echo "envf_assignments=$(cnt_e "$PAT" "$ENVF") envf_mentions=$(cnt_f "$VARNAME" "$ENVF") envf_lines=$(cnt_l "$ENVF")"
echo "rollback_lines=$(cnt_l "$RB") rollback_assignments=$(cnt_e "$PAT" "$RB")"
stat -c '%U %a %n' -- "$ENVF" "$RB"
echo "RB=$RB"
if [ -n "$UNIT" ]; then
  echo "unit_state=$(systemctl --user is-active "$UNIT" || true)"
fi
