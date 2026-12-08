#!/bin/bash
# SessionStart hook. Runs for EVERY Pantheon persona — six as of ORG-042 + ORG-043:
# orchestrator / specialist / recovery / archivist / mason / artisan. The old "orchestrator / specialist / recovery" here was
# pre-ORG-042 drift and disagreed with the topology this same file inlines below (T-2261).
#
# Injects (stdout, in this order; T-6398 split) the ESSENTIALS — the principles live in
# orientation-principles.sh and the SOP filename index is dropped for a one-line pointer:
#   0. Pace line (T-5714), prepended. Then the HANDOFF pointer + oversize warning (2),
#      README read order + topology (1), the directives index, and the recent-policy
#      digest, trimmed last to fit HOOK_OUTPUT_CAP.
#   1. ORG MAP — $HOME/pantheon-config/README.md, ALWAYS if present. Its Read-order
#      section indexes principles, directives, ADRs, tickets, ledger — the org context
#      a fresh session needs (T-0512: instance HANDOFF alone was too little context).
#   2. INSTANCE HANDOFF — $HOME/HANDOFF.md, ONLY if fresh (mtime within $THRESHOLD_HOURS).
#      The freshness guard prevents replay loops on a stale handoff.
#      OVERSIZE GUARD (T-2166): a single Read truncates around 50KB and says so only
#      in the tool result's footer. Specialist measured the cost — 108,540 bytes delivered
#      as 158 of 466 lines, and the 66% lost was the tail, where the DURABLE pointers
#      sat; it then rediscovered a documented fact by hitting the error. Specialist received
#      the tool's own "Continue with offset=158" and did not act on it for many turns,
#      which is why this warns BEFORE the read rather than repeating the remedy after:
#      the defect is salience and authority, not missing information. The hook is the
#      surface that told the session to read the file, so the hook is the surface that
#      must say the read will be partial. Threshold is in BYTES (what stat gives us) and
#      deliberately below the cap — the cap's exact semantics are unsettled (one measured
#      case delivered 49,495 chars as 50,079 bytes, which a strict 50,000-BYTE cap does
#      not explain), so we guard conservatively and never call bytes "the cap".
#
# $HOME-relative so ONE canonical script works for every persona account, whatever the
# count is this month (T-0512 generalize) — which is why only the comment drifted.
# Part of pantheon-config T-0008 deliverable 1 + T-0512.
#
# Failure mode: errors stay silent on stderr; never block session start.

set -e

HANDOFF_CONSERVATION="$HOME/pantheon-config/tools/handoff_conservation.py"
if [[ ! -f "$HANDOFF_CONSERVATION" ]]; then
  _hook_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null && pwd || true)"
  HANDOFF_CONSERVATION="${_hook_dir}/../handoff_conservation.py"
fi
_shared_prune_line="$(timeout 1 python3 "$HANDOFF_CONSERVATION" prune-line 2>/dev/null || true)"

HANDOFF="$HOME/HANDOFF.md"
ORG_README="$HOME/pantheon-config/README.md"
THRESHOLD_HOURS=1
# Bytes above which a single Read is assumed to truncate. ~10% headroom under the
# ~50KB cap. Override for testing; there is no reason to raise it in production.
HANDOFF_WARN_BYTES="${HANDOFF_WARN_BYTES:-${_shared_prune_line}}"

_is_positive_shell_int() {
  local value="$1" max="9223372036854775807"
  [[ "$value" =~ ^[1-9][0-9]*$ ]] || return 1
  (( ${#value} < ${#max} )) ||
    { (( ${#value} == ${#max} )) && [[ "$value" < "$max" || "$value" == "$max" ]]; }
}

_format_integer() {
  local value="$1" grouped=""
  while (( ${#value} > 3 )); do
    grouped=",${value: -3}${grouped}"
    value="${value:0:${#value}-3}"
  done
  printf '%s%s' "$value" "$grouped"
}

# Drain stdin (Claude Code passes hook input JSON; we don't use it).
cat >/dev/null 2>&1 || true

out=""

# 1. Org map — INLINE THE CONTENT, don't point at it.
#
# Was: 'Read ${ORG_README} for org orientation'. That spends a NON-VOLITIONAL channel
# (additionalContext goes into context before the session acts) on a VOLITIONAL
# instruction — the session still has to choose to read it, which reintroduces exactly
# the failure the hook exists to prevent. The operator, 2026-07-28 TG 6632: "is there a less
# volitional way to handle new sessions? can we put items into context on start?"
#
# Motivating failure, same evening: this hook fired, printed the Read instruction, and
# the HO read HANDOFF.md but not the README. It then operated from stale memory pins for
# a full session — missing the reviewer SOP and the dispatch-liveness SOP it had itself
# adopted, and holding a WRONG model of the sub-orchestrator seats (pin said Mason/Artisan
# had no unix accounts; README line 25 says six personas, and agent_sub1/agent_sub2 exist).
# The information was one Read away the whole time. An instruction in context still needs
# an action; content in context does not.
#
# RULE: if it is small enough to inline, inline it. If it is too big to inline, it should
# not be a session-start dependency at all — it should be pulled just-in-time by the work
# that needs it. "Read this large file at startup" is the worst of both.
#
# Size discipline — MEASURED, not assumed. The first cut of this change inlined whole
# files behind an 8000-byte guard and silently fell back to pointers for every one of
# them, because the guess was wrong: README.md is 8903 bytes, notes/recent-policy-changes.md
# is 21496, sop/standard/README.md is 41227. A guard that silently degrades to the old
# behaviour is the same defect class this hook exists to fix, so: inline bounded EXTRACTS
# of the load-bearing sections, and make the fallback SAY it fell back.
#
# Budget (T-6398): Claude Code caps a hook's injected output at 10,000 chars and, over
# that, keeps only a 2,000-char preview (the rest goes to a file nobody opens — measured
# 22 of 23 sessions). So THIS hook is held under HOOK_OUTPUT_CAP (9,000) by the digest budget plus the CI size test (tools/test_session_lifecycle_hooks.py),
# and principles.md moved to its own hook (orientation-principles.sh), the SOP filename
# index was dropped (each SOP is an auto-triggering skill; CLAUDE.md points at the SOP
# READMEs), and the recent-policy digest is trimmed to whatever budget is left.
INLINE_MAX_BYTES="${INLINE_MAX_BYTES:-12000}"
HOOK_OUTPUT_CAP="${HOOK_OUTPUT_CAP:-9000}"

# $1 = label, $2 = fallback sentence, $3 = content.
#
# Content is an ARGUMENT, not stdin, and that is load-bearing: the first cut piped into
# this function, which runs it in a SUBSHELL, so every `out+=` was discarded and the hook
# emitted nothing at all — no inline, and no fallback either, because the fallback branch
# was also inside the subshell. Silent total failure that looked exactly like a hook that
# had not been edited. Caught only by running it; the edit itself "succeeded".
_emit() {
  local label="$1" fallback="$2" content="$3" bytes
  bytes=${#content}
  if (( bytes > 0 && bytes <= INLINE_MAX_BYTES )); then
    out+="--- BEGIN ${label} (inlined — this IS the content, no read needed) ---"$'\n'
    out+="${content}"$'\n'
    out+="--- END ${label} ---"$'\n'
  else
    out+="${fallback} [inline skipped: ${bytes}B > ${INLINE_MAX_BYTES}B budget — this is a DEGRADED path, the content is NOT in your context]"$'\n'
  fi
}

# Order (T-6398): pace line, HANDOFF pointer + oversize warning, README read order +
# topology, directives index, then the recent-policy digest trimmed to the budget left.

# 1. Instance handoff — inject only if fresh (mtime within threshold).
if [[ -f "$HANDOFF" ]]; then
  mtime=$(stat -c %Y "$HANDOFF" 2>/dev/null || echo 0)
  now=$(date +%s)
  if (( mtime > 0 && now - mtime <= THRESHOLD_HOURS * 3600 )); then
    out+="Read ${HANDOFF} and follow it. (Auto-injected by handoff-auto-read.sh — file's mtime is within ${THRESHOLD_HOURS}h, indicating a fresh handoff from the previous session.)"$'\n'

    # Oversize guard: state the incompleteness BEFORE the read, so a full read is the
    # default rather than a recovery. Every step is fail-open — a hook that cannot size
    # the file must still inject the read instruction above.
    bytes=$(stat -c %s "$HANDOFF" 2>/dev/null || echo 0)
    if _is_positive_shell_int "$HANDOFF_WARN_BYTES" && (( bytes > HANDOFF_WARN_BYTES )); then
      lines=$(wc -l < "$HANDOFF" 2>/dev/null || echo 0)
      passes=$(( (bytes + HANDOFF_WARN_BYTES - 1) / HANDOFF_WARN_BYTES ))
      warn_display="$(_format_integer "$HANDOFF_WARN_BYTES")"
      # T-2317: state both numbers and their relationship; never call the byte figure
      # "the cap" (char-vs-byte semantics unsettled — 49,495 chars measured as 50,079 bytes).
      out+="WARNING — ${HANDOFF} is ${lines} lines / ${bytes} bytes, past the ${warn_display} B safe line. Real Read truncation is ~50KB (exact semantics unsettled): ABOVE that, one Read silently drops the TAIL — where the durable pointers live — leaving you confidently misinformed rather than obviously short; between the safe line and there you are inside the margin and one Read still delivers the whole file. If this file is over ~50KB, read it in at least ${passes} passes (offset=0, then the offset each truncated result reports) BEFORE acting on it. Either way, prune toward ${warn_display} per sop/standard/end-of-work-notes-consolidation.md item 3 — durable-first ordering, archive at the bottom."$'\n'
    fi
  fi
fi

# 2. Org map — read order + topology only (the orientation), not the whole README.
if [[ -f "$ORG_README" ]]; then
  _readorder="$(sed -n '/^## Read order/,/^## Repository convention/p' "$ORG_README" 2>/dev/null || true)"
  _emit "pantheon-config README — read order + topology" \
        "Read ${ORG_README} for org orientation." "$_readorder"
fi

# 2b. SOP index: one line, not the 5KB filename list (T-6398). Each SOP is an
# auto-triggering skill and CLAUDE.md names the two READMEs; the list was a duplicate.
if [[ -d "$HOME/pantheon-config/sop" ]]; then
  out+="SOPs: scan ${HOME}/pantheon-config/sop/standard/README.md (how-to) and sop/remediation/README.md (when X breaks) before any non-trivial action."$'\n'
fi

# 3. Directives D1-D12 — titles only (684B); the headings are self-describing and
# knowing D5 exists is what makes you go read D5. (principles.md is in
# orientation-principles.sh.)
if [[ -f "$HOME/pantheon-config/rulebook/directives.md" ]]; then
  _directives="$( { echo "Directives D1-D12 (titles only — read rulebook/directives.md for any you are about to rely on):"
                    grep '^## D[0-9]' "$HOME/pantheon-config/rulebook/directives.md" 2>/dev/null; } || true )"
  _emit "rulebook/directives.md (D1-D12 index)" \
        "Read ${HOME}/pantheon-config/rulebook/directives.md." "$_directives"
fi

# Check the current ticket state even when the handoff is missing or stale.
TICKET_TOOL="$HOME/pantheon-config/tools/ticket.py"
if [[ -f "$TICKET_TOOL" ]]; then
  if _held="$(timeout 2 python3 "$TICKET_TOOL" held --actor "$(id -un)" 2>/dev/null)"; then
    if [[ -n "$_held" ]]; then
      _held_line=$'Awaiting-merge tickets held:\n'"${_held}"
      if (( ${#out} + ${#_held_line} + 300 <= HOOK_OUTPUT_CAP )); then
        out="${_held_line}"$'\n'"${out}"
      else
        out+="Held-ticket inventory exceeds the hook budget. Run ticket.py held --actor with your OS account for the complete list."$'\n'
      fi
    fi
  else
    out+="Held-ticket lookup unavailable. Run ticket.py held --actor with your OS account before taking new work."$'\n'
  fi
fi

# 4. Recent-policy digest — LAST, so it absorbs the trim. The file is reverse-
# chronological, so the head is the recency signal. Deterministic: take whole lines
# while they fit the budget left under HOOK_OUTPUT_CAP, then a marker with the count
# of lines dropped. The pace line (prepended below) is reserved for.
_DIGEST="$HOME/pantheon-config/notes/recent-policy-changes.md"
if [[ -f "$_DIGEST" ]]; then
  _hdr="--- BEGIN recently-ratified policy (head) ---"$'\n'
  _ftr="--- END recently-ratified policy ---"$'\n'
  _reserve=300   # pace line + marker line + slack
  _budget=$(( HOOK_OUTPUT_CAP - ${#out} - ${#_hdr} - ${#_ftr} - _reserve ))
  _kept="" _total=0 _n=0 _full=1
  while IFS= read -r _l || [[ -n "$_l" ]]; do
    _total=$(( _total + 1 ))
    if (( _full )) && (( ${#_kept} + ${#_l} + 1 <= _budget )); then
      _kept+="${_l}"$'\n'; _n=$(( _n + 1 ))
    else
      _full=0
    fi
  done < "$_DIGEST" 2>/dev/null || true
  if (( _n > 0 )); then
    out+="${_hdr}${_kept}"
    (( _total > _n )) && out+="(+$(( _total - _n )) more lines in notes/recent-policy-changes.md)"$'\n'
    out+="${_ftr}"
  else
    out+="Skim ${_DIGEST} [digest skipped: no budget left under ${HOOK_OUTPUT_CAP} chars]"$'\n'
  fi
fi

# 5. Fleet weekly-quota pace line (T-5714) — PREPENDED so it lands first. Bounded by
# timeout; any failure/silence means no line, never an error.
_pace="$(timeout 3 python3 "$HOME/pantheon-config/tools/fleet_usage_gate.py" orientation-line 2>/dev/null || true)"
if [[ -n "$_pace" ]]; then
  out="${_pace}"$'\n'"${out}"
fi

printf '%s' "$out"
exit 0
