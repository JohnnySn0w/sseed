#!/usr/bin/env bash
# credential_env_line_check.sh -- classify one env-variable name without
# printing or retaining its value. Read-only diagnostic for T-2870.

set -euo pipefail
export LC_ALL=C

G=/usr/bin/grep

die() { echo "STOP: $2" >&2; exit "$1"; }
count_assignments() { "$G" -acE -- "$PAT" "$ENVF" 2>/dev/null || true; }
count_mentions() { "$G" -acF -- "$VARNAME" "$ENVF" 2>/dev/null || true; }
rhs_is_empty() {
  # Match emptiness directly. No RHS bytes are evaluated, normalized, printed,
  # hashed, or retained in a shell variable.
  awk -v name="$VARNAME" '
    BEGIN {
      prefix = "^(export[[:space:]]+)?" name "="
      bare = prefix "[[:space:]]*\\r?$"
      double_quoted = prefix "\"\"\\r?$"
      single_quoted = prefix "\047\047\\r?$"
    }
    $0 ~ bare || $0 ~ double_quoted || $0 ~ single_quoted { empty = 1 }
    END { exit(empty ? 0 : 1) }
  ' "$ENVF"
}
report() {
  printf 'assignment_count=%s mention_count=%s value_state=%s shape=%s\n' \
    "$ASSIGNMENTS" "$MENTIONS" "$1" "$2"
}

ENVF=""; VARNAME=""; EXPECT="one"
while [ $# -gt 0 ]; do
  case "$1" in
    --env-file) ENVF=${2-}; shift 2 ;;
    --var) VARNAME=${2-}; shift 2 ;;
    --expect) EXPECT=${2-}; shift 2 ;;
    *) die 10 "unknown argument" ;;
  esac
done

[ -n "$ENVF" ] && [ -n "$VARNAME" ] \
  || die 10 "usage: --env-file PATH --var NAME [--expect one|absent]"
[[ "$VARNAME" =~ ^[A-Z_][A-Z0-9_]*$ ]] \
  || die 10 "--var must match ^[A-Z_][A-Z0-9_]*$"
case "$EXPECT" in one|absent) ;; *) die 10 "--expect must be one or absent" ;; esac
{ [ -f "$ENVF" ] && [ ! -L "$ENVF" ]; } \
  || die 20 "env file is not a regular non-symlink file"
[ -r "$ENVF" ] || die 20 "env file is not readable"

PAT="^(export[[:space:]]+)?${VARNAME}="
ASSIGNMENTS=$(count_assignments)
MENTIONS=$(count_mentions)

if [ "$EXPECT" = "absent" ]; then
  if [ "$ASSIGNMENTS" != 0 ]; then
    report "not-applicable" "assignment-mismatch"
    die 22 "expected no clean assignment"
  fi
  if [ "$MENTIONS" != 0 ]; then
    report "not-applicable" "mention-mismatch"
    die 23 "expected no mention of variable name"
  fi
  report "not-applicable" "absent"
  exit 0
fi

if [ "$ASSIGNMENTS" != 1 ]; then
  report "not-checked" "assignment-mismatch"
  die 22 "expected exactly one clean assignment"
fi
if [ "$MENTIONS" != 1 ]; then
  report "not-checked" "mention-mismatch"
  die 23 "variable name appears outside its clean assignment"
fi
if rhs_is_empty; then
  report "empty" "empty"
  die 24 "assignment value is structurally empty"
fi

report "nonempty" "clean"
