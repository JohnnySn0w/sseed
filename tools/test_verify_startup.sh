#!/usr/bin/env bash
# Smoke tests for tools/verify_startup.sh (T-0728).
#
# Strategy mirrors test_handoff_and_restart.sh: per-case sandbox with a fake
# `tmux` (capture-pane reads $SBX/pane_text; switches to $SBX/pane_text_after
# once the boot-dialog dismiss `-l 1` is sent; send-keys recorded), fake `curl`.
# All cases run --agent recovery as the current user → self-mode (the SessionStart
# case), so no sudo path is exercised here (cross-account is covered by review).
#
# Self-reports "N passed, M failed"; exits non-zero on any failure.

set -uo pipefail
SUT="$(cd "$(dirname "$0")" && pwd)/verify_startup.sh"
PASS=0; FAIL=0; FAILED_TESTS=()

setup_sandbox() {
  SBX=$(mktemp -d -t verify_startup_test.XXXXXX)
  FAKEBIN="$SBX/bin"; mkdir -p "$FAKEBIN"
  PROC_FIXTURE="$SBX/proc"; mkdir -p "$PROC_FIXTURE"
  : > "$SBX/pane_text"
  : > "$SBX/sendkeys_args"
  echo 100 > "$SBX/pane_pid"

  cat > "$FAKEBIN/tmux" <<EOF
#!/bin/bash
case "\${1:-}" in
  send-keys)
    echo "\$*" >> "$SBX/sendkeys_args"
    # T-2210: model the dialog clearing for ANY known option. It used to key on
    # "-l 1" alone, so the renderer dialog (dismissed with 2) never appeared to
    # clear and the SUT was blamed for a limitation of this fake.
    if [[ "\$*" == *"-l 1" || "\$*" == *"-l 2" || "\$*" == *" Escape" ]]; then
      echo 1 > "$SBX/boot_dismissed"
    fi
    exit 0 ;;
  capture-pane)
    if [[ -f "$SBX/capture_fails" ]]; then exit 1; fi
    if [[ -f "$SBX/pane_text_after" && -f "$SBX/boot_dismissed" ]]; then
      cat "$SBX/pane_text_after"
    else
      cat "$SBX/pane_text"
    fi
    exit 0 ;;
  display-message)
    [[ -f "$SBX/pane_pid" ]] || exit 1
    cat "$SBX/pane_pid"
    exit 0 ;;
  *) exit 0 ;;
esac
EOF
  chmod +x "$FAKEBIN/tmux"

  cat > "$FAKEBIN/curl" <<EOF
#!/bin/bash
[[ -f "$SBX/curl_response" ]] && cat "$SBX/curl_response"
exit 0
EOF
  chmod +x "$FAKEBIN/curl"

  # Fake git: services only `config --get core.hooksPath` for githooks_check
  # (C7). Returns $SBX/hookspath_value if set, else .githooks (the healthy
  # default so unrelated cases see an active note). Everything else exits 0.
  cat > "$FAKEBIN/git" <<EOF
#!/bin/bash
if [[ "\$*" == *"config --get core.hooksPath"* ]]; then
  if [[ -f "$SBX/hookspath_value" ]]; then cat "$SBX/hookspath_value"; else echo ".githooks"; fi
  exit 0
fi
exit 0
EOF
  chmod +x "$FAKEBIN/git"

  # Fake systemctl: services timers_check (C8). list-units emits $SBX/timers_list
  # (empty by default → no timers → unrelated cases see the healthy note); show
  # emits the requested property from \$SBX/timerstate_<unit>. Everything else
  # (e.g. service_check, skipped in self-mode) exits 0.
  cat > "$FAKEBIN/systemctl" <<EOF
#!/bin/bash
if [[ "\$*" == *"list-units"* ]]; then
  [[ -f "$SBX/timers_list" ]] && cat "$SBX/timers_list"
  exit 0
fi
if [[ "\$*" == *"show"* ]]; then
  unit=""; prop=""; prev=""
  for a in "\$@"; do
    [[ "\$a" == *.timer ]] && unit="\$a"
    [[ "\$prev" == "-p" ]] && prop="\$a"
    prev="\$a"
  done
  sf="$SBX/timerstate_\$unit"
  if [[ -n "\$prop" && -f "\$sf" ]] && grep -q "^\$prop=" "\$sf"; then
    grep "^\$prop=" "\$sf"
  else
    echo "\$prop="
  fi
  exit 0
fi
exit 0
EOF
  chmod +x "$FAKEBIN/systemctl"

  # T-2345 post-close follow-up: hermetic live-process-tree fixture. The probe
  # anchors at tmux pane_pid=100, walks PPIDs 100 -> 200 -> 300, and accepts the
  # two roles only when their absolute Bun exe plus argv/cwd shape match.
  # An unrelated, otherwise-valid pair at 900 -> 901 is deliberately outside
  # the pane tree: a global account-wide search would false-green on it.
  local home=/home/agent-recovery
  local plugin="$home/.claude/plugins/cache/claude-plugins-official/telegram/0.0.6"
  for pid in 100 200 300 900 901; do mkdir -p "$PROC_FIXTURE/$pid"; : > "$PROC_FIXTURE/$pid/status"; : > "$PROC_FIXTURE/$pid/children"; done
  echo 200 > "$PROC_FIXTURE/100/children"
  echo 300 > "$PROC_FIXTURE/200/children"
  echo 901 > "$PROC_FIXTURE/900/children"
  for pid in 200 300 900 901; do
    ln -s "$home/.bun/bin/bun" "$PROC_FIXTURE/$pid/exe"
    ln -s "$plugin" "$PROC_FIXTURE/$pid/cwd"
  done
  printf '%s\0' "$home/.bun/bin/bun" run --cwd "$plugin" --shell=bun --silent start > "$PROC_FIXTURE/200/cmdline"
  printf '%s\0' "$home/.bun/bin/bun" server.ts > "$PROC_FIXTURE/300/cmdline"
  printf '%s\0' "$home/.bun/bin/bun" run --cwd "$plugin" --shell=bun --silent start > "$PROC_FIXTURE/900/cmdline"
  printf '%s\0' "$home/.bun/bin/bun" server.ts > "$PROC_FIXTURE/901/cmdline"

  cat > "$FAKEBIN/pgrep" <<EOF
#!/bin/bash
# Emulate only the sound parent-PID query used by the SUT. The children file is a
# synthetic PPID index; no command-line matching exists in this fixture.
[[ "\${1:-}" == -P && "\${2:-}" =~ ^[0-9]+\$ ]] || exit 2
f="$PROC_FIXTURE/\$2/children"
[[ -f "\$f" ]] || exit 1
tr ' ' '\n' < "\$f" | sed '/^\$/d'
[[ -s "\$f" ]]
EOF
  chmod +x "$FAKEBIN/pgrep"

  export PATH="$FAKEBIN:$PATH"
  export PANTHEON_VERIFY_PROC_ROOT="$PROC_FIXTURE"
  # T-4392 2a: hermetic break-glass base (absent by default -> C10 silent).
  export PANTHEON_BREAKGLASS_LIST_BASE="$SBX/breakglass"
  # T-7487 (review of #2461): hermetic live-harness seam by DEFAULT. Without it every
  # case reads the running seat's real runtime.json, and the suite goes red on any
  # seat that is itself on codex fallback (the T-2322 class).
  mkdir -p "$SBX/personas"
  export PANTHEON_VERIFY_STATE_ROOT="$SBX/personas"
}
teardown_sandbox() { rm -rf "$SBX"; unset PANTHEON_AGENT_ROLE_MAP PANTHEON_BREAKGLASS_LIST_BASE PANTHEON_VERIFY_STATE_ROOT SUT_OVERRIDE; }
# T-4159: verify_startup resolves restart-bound seats through agent_role_map.py.
# Every case gets a FAKE resolver so the suite never reads the live instance.yaml
# (which flips recovery/orchestrator to control-plane at their T-3650 commit B). Default:
# unresolvable (exit 2) -> the static AGENT_SERVICE map, i.e. pre-T-4159 shape.
fake_role_map() {  # $1 = none | control-plane
  local f="$SBX/fake_role_map.py"
  case "$1" in
    none) printf '%s\n' 'import sys; sys.exit(2)' > "$f" ;;
    control-plane) printf '%s\n' 'print("SUPERVISOR=control-plane\nSERVICE=pantheon-persona-consume@recovery.service\nMODE=user\nPANE=agent-telegram-bot-fallback:0\nSESSION_UNIT=pantheon-runtime-controller@recovery.service")' > "$f" ;;
  esac
  export PANTHEON_AGENT_ROLE_MAP="$f"
}

run_test() {
  local name="$1" expected="$2"; shift 2
  setup_sandbox
  fake_role_map none
  declare -f "preflight_${name}" >/dev/null && "preflight_${name}"
  local actual=0
  # ⚠️ T-2322: --self PINS THE MODE, and it is load-bearing rather than tidy.
  # verify_startup decides self-vs-cross-account from
  #     [[ "$AGENT_UNIX_USER" == "$CURRENT_USER" ]]
  # so a case that says only `--agent recovery` silently exercises the SELF path on
  # recovery's account and the CROSS-ACCOUNT path on every other seat — and there
  # capture_pane shells out through `sudo -n -u <agent>`, which the sandbox's
  # fake tmux on PATH cannot intercept. The capture then fails, the pane verdict
  # becomes "uncheckable", and the three cases that assert the hard-fail (exit 7)
  # get exit 0 instead. That is why this suite read 16/16 as recovery and 9/7 as
  # mason AND orchestrator, deterministically, for 39 days: not a regression in the SUT
  # and not ordinary rot, but a test that never declared the mode it meant.
  # Every case below fixtures a pane into $SBX and therefore means the self path.
  # Say so, rather than inheriting it from whoever happens to run the suite.
  "${SUT_OVERRIDE:-$SUT}" --self "$@" >"$SBX/stdout" 2>"$SBX/stderr" || actual=$?
  local ok=1
  [[ "$actual" -eq "$expected" ]] || ok=0
  if [[ "$ok" == 1 ]] && declare -f "postcheck_${name}" >/dev/null; then
    "postcheck_${name}" || ok=0
  fi
  if [[ "$ok" == 1 ]]; then
    echo "  PASS: $name (exit=$actual)"; PASS=$((PASS+1))
  else
    echo "  FAIL: $name (expected=$expected got=$actual)"
    echo "  --- stdout ---"; cat "$SBX/stdout"; echo "  --- stderr ---"; cat "$SBX/stderr"
    FAIL=$((FAIL+1)); FAILED_TESTS+=("$name")
  fi
  teardown_sandbox
}

single_escape_only() {
  [[ "$(wc -l < "$SBX/sendkeys_args")" -eq 1 ]] \
    && grep -Eq '^send-keys -t [^[:space:]]+ Escape$' "$SBX/sendkeys_args"
}

run_duplicate_escape_guard_test() {
  setup_sandbox
  printf '%s\n' 'send-keys -t =agent_sub2-main:0 Escape Escape' > "$SBX/sendkeys_args"
  if single_escape_only; then
    echo "  FAIL: duplicate_escape_guard (accepted Escape Escape)"
    FAIL=$((FAIL+1)); FAILED_TESTS+=("duplicate_escape_guard")
  else
    echo "  PASS: duplicate_escape_guard (Escape Escape rejected)"
    PASS=$((PASS+1))
  fi
  teardown_sandbox
}

IDLE_PANE='╭─────────────────────────────────────╮
│ ❯ Try "what is the weather"         │
╰─────────────────────────────────────╯
  ? for shortcuts'

BOOT_DIALOG='  WARNING: Loading development channels
────────────────────────────────────────────────────────────────────────────────
  ❯ 1. I am using this for local development
    2. Exit
────────────────────────────────────────────────────────────────────────────────
  Enter to confirm · Esc to cancel'

# T-2210: the SECOND boot modal (Claude Code v2.1.220). Note the options — 1 is
# "Yes, try it", i.e. accepting a renderer change on a peer's live session.
RENDERER_DIALOG='  Try the new fullscreen renderer?
────────────────────────────────────────────────────────────────────────────────
  ❯ 1. Yes, try it
    2. Not now
────────────────────────────────────────────────────────────────────────────────
  Enter to confirm · Esc to cancel'

CODEX_PLAN_NUDGE='  Create a plan?
  shift + tab use Plan mode  esc dismiss'

CODEX_IDLE_PANE='  ›
  gpt-5.6-sol high · /home/agent_sub2/pantheon-config'

CODEX_FOOTER_ONLY='  gpt-5.6-sol high · /home/agent_sub2/pantheon-config'

DESTRUCTIVE_DIALOG='  Bash command
    rm -rf /tmp/x
────────────────────────────────────────────────────────────────────────────────
  ❯ 1. Yes
    2. No
────────────────────────────────────────────────────────────────────────────────
  Do you want to proceed?
  Esc to cancel · Tab to amend'

# --- cases ---
preflight_healthy_self() { printf '%s' "$IDLE_PANE" > "$SBX/pane_text"; }
# T-2322 GUARD: assert the SUT actually ran in self mode. Without this the pin
# above can be dropped and the suite goes back to passing on recovery and only on
# recovery — the failure would once again look like a SUT regression to whoever runs
# it next, which is exactly the 39 days this cost.
postcheck_healthy_self() {
  grep -q "self=1" "$SBX/stdout" || {
    echo "  (SUT ran CROSS-ACCOUNT, not self — the T-2322 host-coupling is back;"
    echo "   run_test must pass --self, or this suite only passes as recovery)"
    return 1
  }
}

preflight_pane_not_idle() { printf '%s' "$DESTRUCTIVE_DIALOG" > "$SBX/pane_text"; }
# T-4646: Claude Code 2.1.289's auto-mode startup nudge has the frame run and a ❯
# option cursor but no confirm footer, so it read as idle (rc 0). Never dismissed.
AUTO_MODE_NUDGE='────────────────────────────────────────────────────────────────────────────────
 Make auto mode your default permission mode?

 Auto mode lets Claude handle permission prompts automatically. Claude checks each
 tool call for risky actions and prompt injection before executing, runs the ones it
 assesses as lower-risk, and blocks the rest.

 ❯ Yes, set auto mode as my default permission mode
   No, keep manual'
preflight_auto_mode_nudge() { printf '%s' "$AUTO_MODE_NUDGE" > "$SBX/pane_text"; }
postcheck_auto_mode_nudge() {
  if [[ -s "$SBX/sendkeys_args" ]]; then echo "  (violation: sent keys to the auto-mode nudge)"; return 1; fi
  return 0
}
# T-4020: a manual-mode idle pane whose rotating "? for shortcuts" hint has cycled
# to another tip ("← for agents"). Realistic full render (frame + ❯ + mode footer)
# → idle (rc 0). Also exercises the mode-footer liveness sentinel end-to-end.
MANUAL_MODE_IDLE_PANE='╭─────────────────────────────────────╮
│ ❯                                   │
╰─────────────────────────────────────╯
  ⏸ manual mode on · ← for agents'
preflight_manual_mode_idle() { printf '%s' "$MANUAL_MODE_IDLE_PANE" > "$SBX/pane_text"; }
# ISOLATION case: a pane where the idle input box (frame + ❯) is NOT in the
# captured region so pane_is_idle CANNOT fire — only the mode footer distinguishes
# idle from wedged. Proves the T-4020 LIVENESS_SENTINELS mode-footer alternate is
# load-bearing: WITHOUT it both idle checks fail → rc 7; WITH it → rc 0.
MANUAL_MODE_FOOTER_ONLY_PANE='● Same steady state.
  Holding for the operator.

  ⏸ manual mode on · ← for agents'
preflight_manual_mode_footer_only() { printf '%s' "$MANUAL_MODE_FOOTER_ONLY_PANE" > "$SBX/pane_text"; }
# T-5465: observed Specialist control-plane idle composer after its Codex runtime
# returned to the prompt. The Claude-only classifier called this wedged even
# though the controller, poller, and pane process were all healthy.
# T-7487 r3: the placeholder is DIM, as codex renders it (real -e captures, e.g.
# fixtures/codex_panes/codex172_idle_escaped_*). Undimmed text after the glyph is a typed
# draft, which the composer classifier now (correctly) reads as not idle.
CODEX_IDLE_PANE=$'• Ran git status --short
  └ (clean)

\033[36m›\033[0m \033[2mSummarize recent commits\033[0m
  \033[2mgpt-5.6-sol high · ~/pantheon-config · Main [default]\033[0m'
preflight_codex_control_plane_idle() {
  printf '%s' "$CODEX_IDLE_PANE" > "$SBX/pane_text"
  fake_role_map control-plane
}
# Observed Watchman composer: this Codex build renders model + cwd but omits the
# optional git-context suffix shown by the control-plane Codex build.
WATCHMAN_CODEX_IDLE_PANE=$'› Improve documentation in @filename\n\n  gpt-5.6-sol high · ~/pantheon-config'
preflight_watchman_codex_idle() { printf '%s' "$WATCHMAN_CODEX_IDLE_PANE" > "$SBX/pane_text"; }

# Modal counterexample: an old composer may remain in scrollback while the live
# bottom region is an approval dialog. The modal footer must veto the tempting
# prompt/footer pair rather than weakening fail-closed handling.
CODEX_MODAL_PANE='› Summarize recent commits
  gpt-5.6-sol high · ~/pantheon-config · Main [default]

  Would you like to run the following command?
  › 1. Yes, proceed
    2. No, cancel
  Press enter to confirm or esc to cancel'
preflight_codex_modal_stays_wedged() {
  printf '%s' "$CODEX_MODAL_PANE" > "$SBX/pane_text"
  fake_role_map control-plane
}
postcheck_codex_modal_stays_wedged() {
  if [[ -s "$SBX/sendkeys_args" ]]; then echo "  (violation: sent keys to a Codex modal)"; return 1; fi
  return 0
}
postcheck_pane_not_idle() {  # fail-closed: a destructive dialog must NOT be dismissed
  if grep -q -- "-l 1" "$SBX/sendkeys_args"; then echo "  (violation: pressed 1 on destructive dialog)"; return 1; fi
  return 0
}

preflight_capture_fails() { : > "$SBX/capture_fails"; }  # capture failure → SOFT → exit 0

preflight_boot_dialog_dismissed() {
  printf '%s' "$BOOT_DIALOG" > "$SBX/pane_text"
  printf '%s' "$IDLE_PANE"   > "$SBX/pane_text_after"
}
postcheck_boot_dialog_dismissed() {
  grep -q "dismissing inline" "$SBX/stdout" || { echo "  (no dismiss logged)"; return 1; }
  grep -q -- "-l 1" "$SBX/sendkeys_args" || { echo "  (no '1' sent)"; return 1; }
  return 0
}

# T-2345 post-close follow-up: the poller check must not inherit a valid pair
# elsewhere on the uid.
# Break the IN-PANE runner while leaving the valid 900 -> 901 pair intact. A
# global pgrep would report PRESENT; the pane-rooted tree must report ABSENT and
# self-mode must refuse to cycle itself.
preflight_poller_absent_ignores_unrelated_pair() {
  printf '%s' "$BOOT_DIALOG" > "$SBX/pane_text"
  printf '%s' "$IDLE_PANE"   > "$SBX/pane_text_after"
  printf '%s\0' /home/agent-recovery/.bun/bin/bun not-the-runner > "$PROC_FIXTURE/200/cmdline"
}
postcheck_poller_absent_ignores_unrelated_pair() {
  grep -q "poller child is ABSENT" "$SBX/stdout" || { echo "  (missing ABSENT verdict)"; return 1; }
  grep -q "escalation UNAVAILABLE in self-mode" "$SBX/stdout" || { echo "  (self-cycle refusal missing)"; return 1; }
}

# If tmux cannot supply a live pane pid, that is UNKNOWN, never ABSENT and never
# a claimed healthy agent. The check remains soft/uncheckable per T-2307.
preflight_poller_tree_unknown() {
  printf '%s' "$BOOT_DIALOG" > "$SBX/pane_text"
  printf '%s' "$IDLE_PANE"   > "$SBX/pane_text_after"
  rm -f "$SBX/pane_pid"
}
postcheck_poller_tree_unknown() {
  grep -q "poller child could not be determined" "$SBX/stdout" || { echo "  (missing UNKNOWN verdict)"; return 1; }
  grep -q "pane=uncheckable" "$SBX/stdout" || { echo "  (UNKNOWN was not uncheckable)"; return 1; }
}

preflight_denylist_blocks() {  # boot sentinel in scrollback + destructive focused
  printf '%s\n%s' "  (scrollback) I am using this for local development" "$DESTRUCTIVE_DIALOG" > "$SBX/pane_text"
}
postcheck_denylist_blocks() {
  if grep -q -- "-l 1" "$SBX/sendkeys_args"; then echo "  (violation: dismissed despite denylist)"; return 1; fi
  return 0
}

preflight_no_dewedge() { printf '%s' "$BOOT_DIALOG" > "$SBX/pane_text"; printf '%s' "$IDLE_PANE" > "$SBX/pane_text_after"; }
postcheck_no_dewedge() {
  if grep -q -- "-l 1" "$SBX/sendkeys_args"; then echo "  (violation: dismissed with --no-dewedge)"; return 1; fi
  return 0
}

preflight_liveness_downgrade() {  # dialog footer in scrollback (ABOVE bottom-6) but bottom shows live input
  printf '%s\n' \
    "  Enter to confirm · Esc to cancel  (captured peer dialog, scrolled up)" \
    "  ● work output line 1" "  ● work output line 2" "  ● work output line 3" \
    "$IDLE_PANE" > "$SBX/pane_text"
}

# C7 (T-1091): hooksPath parity-guard. Pane idle in both → exit stays 0 (SOFT);
# only the note/warn text differs by the faked core.hooksPath value.
preflight_githooks_active()   { printf '%s' "$IDLE_PANE" > "$SBX/pane_text"; echo ".githooks"  > "$SBX/hookspath_value"; }
postcheck_githooks_active()   { grep -q "git hooks active"     "$SBX/stdout" || { echo "  (no active note)";    return 1; }; }
preflight_githooks_reverted() { printf '%s' "$IDLE_PANE" > "$SBX/pane_text"; echo ".git/hooks" > "$SBX/hookspath_value"; }
postcheck_githooks_reverted() { grep -q "git hooks NOT active" "$SBX/stdout" || { echo "  (no revert warning)"; return 1; }; }

# C4 token-grep regression (tidy-skim 2026-06-11): the plugin .env key is
# TELEGRAM_BOT_TOKEN; the old '^BOT_TOKEN=' anchor never matched it, so the
# getMe probe was silently dead fleet-wide. With the real Recovery .env present
# (self-mode reads it) + a faked ok:true getMe, there must be NO "token not
# readable" warning — i.e. the token IS now found. Skips cleanly if the .env
# is absent in this environment (the warning is then legitimate).
preflight_telegram_token_found() { printf '%s' "$IDLE_PANE" > "$SBX/pane_text"; printf '{"ok": true}' > "$SBX/curl_response"; }
postcheck_telegram_token_found() {
  [[ -r "/home/agent-recovery/.claude/channels/telegram/.env" ]] || { echo "  (skip: no .env here)"; return 0; }
  if grep -q "token not readable" "$SBX/stdout"; then echo "  (token still not found — grep pattern regressed)"; return 1; fi
  return 0
}

# C8 (T-1097): timer-stall watchdog. Pane idle → exit stays 0 (SOFT) in BOTH;
# only the note/warn differs by the faked timer state. A healthy monotonic timer
# (finite NextElapseUSecMonotonic) must NOT flag; a stalled one (monotonic=
# infinity + realtime empty + never triggered) MUST flag. Guards against the
# false-positive traps (calendar monotonic=0, the --value=infinity quirk).
_TIMER=pantheon-inbox-consumer@recovery.timer
preflight_timer_healthy() {
  printf '%s' "$IDLE_PANE" > "$SBX/pane_text"
  echo "$_TIMER" > "$SBX/timers_list"
  printf 'NextElapseUSecMonotonic=1d 7h 13min\nNextElapseUSecRealtime=\nLastTriggerUSec=Thu 2026-06-11 05:56:52 UTC\n' > "$SBX/timerstate_$_TIMER"
}
postcheck_timer_healthy() { grep -q "no stalled timers" "$SBX/stdout" || { echo "  (healthy timer not recognized)"; return 1; }; }
preflight_timer_stalled() {
  printf '%s' "$IDLE_PANE" > "$SBX/pane_text"
  echo "$_TIMER" > "$SBX/timers_list"
  printf 'NextElapseUSecMonotonic=infinity\nNextElapseUSecRealtime=\nLastTriggerUSec=\n' > "$SBX/timerstate_$_TIMER"
}
postcheck_timer_stalled() { grep -q "stalled timer(s)" "$SBX/stdout" || { echo "  (stalled timer not flagged)"; return 1; }; }

# --at-boot (T-1099): SessionStart-hook mode MUST exit 0 even when the pane would
# otherwise wedge (rc=7) — the pane is unsettled mid-boot, so C1-C3 is skipped.
# Feed a DESTRUCTIVE_DIALOG (normally → wedged/rc=7) and assert --at-boot still
# exits 0 + logs the pane-skip (proves it can never brick a boot).
preflight_at_boot_never_wedges() { printf '%s' "$DESTRUCTIVE_DIALOG" > "$SBX/pane_text"; }
postcheck_at_boot_never_wedges() {
  grep -q "pane check skipped" "$SBX/stdout" || { echo "  (pane not skipped at boot)"; return 1; }
  if grep -q -- "-l 1" "$SBX/sendkeys_args"; then echo "  (violation: sent keys at boot — no-self-inject breached)"; return 1; fi
  if grep -q "BREAK-GLASS" "$SBX/stdout"; then echo "  (C10 spoke with no flag present)"; return 1; fi
  return 0
}

# C10 (T-4392 2a): a break-glass flag for the agent's account is a SOFT warning at boot. The
# sandbox base is owned by the test user, so the REAL ownership check rejects it; the line
# still surfaces (hook, owner, reason). LIVE formatting: tools/test_failclosed.py.
preflight_at_boot_breakglass_flag() {
  printf '%s' "$IDLE_PANE" > "$SBX/pane_text"
  mkdir -m 755 -p "$SBX/breakglass/agent-recovery"; chmod 755 "$SBX/breakglass"
  printf 'v1 %s mcp-list-guard\n' "$(( $(date +%s) + 3600 ))" > "$SBX/breakglass/agent-recovery/flag"
  chmod 644 "$SBX/breakglass/agent-recovery/flag"
}
postcheck_at_boot_breakglass_flag() {
  local want="WARN: BREAK-GLASS flag for agent-recovery: REJECTED agent-recovery: base is not root-owned"
  [[ "$(id -u)" -eq 0 ]] && want="WARN: BREAK-GLASS flag for agent-recovery: REJECTED agent-recovery: "  # root owns the fixture
  grep -qF "$want" "$SBX/stdout" \
    || { echo "  (break-glass flag not surfaced as a SOFT warning)"; return 1; }
}

echo "=== verify_startup.sh smoke ==="
run_test healthy_self           0 --agent recovery
run_test pane_not_idle          7 --agent recovery
run_test auto_mode_nudge        7 --agent recovery   # T-4646
run_test manual_mode_idle       0 --agent recovery
run_test manual_mode_footer_only 0 --agent recovery
run_test codex_control_plane_idle 0 --agent recovery
run_test watchman_codex_idle     0 --agent watchman
run_test codex_modal_stays_wedged 7 --agent recovery
run_test capture_fails          0 --agent recovery
run_test boot_dialog_dismissed  0 --agent recovery
run_test poller_absent_ignores_unrelated_pair 7 --agent recovery
run_test poller_tree_unknown     0 --agent recovery
run_test denylist_blocks        7 --agent recovery
run_test no_dewedge             7 --agent recovery --no-dewedge
run_test liveness_downgrade     0 --agent recovery
run_test githooks_active        0 --agent recovery
run_test githooks_reverted      0 --agent recovery
run_test telegram_token_found   0 --agent recovery
run_test timer_healthy          0 --agent recovery
run_test timer_stalled          0 --agent recovery
run_test at_boot_never_wedges   0 --agent recovery --at-boot
run_test at_boot_breakglass_flag 0 --agent recovery --at-boot
run_test unknown_agent         64 --agent bogus

# --- T-7592 item 1: herald is a static seat; an unlisted persona is DERIVED ---
preflight_herald_static() { : > "$SBX/capture_fails"; }
postcheck_herald_static() {
  grep -q 'pane capture failed/empty for agent_herald-main:0 (as agent_herald)' "$SBX/stdout" \
    || { echo "  (expected herald -> user agent_herald, pane agent_herald-main:0)"; return 1; }
  # telegram=1, home, unit are not echoed at runtime: pin them in the static maps.
  grep -Eq '^declare -A AGENT_TELEGRAM=.*\[herald\]=1[ )]' "$SUT" \
    || { echo "  (expected AGENT_TELEGRAM[herald]=1)"; return 1; }
  grep -Eq '\[herald\]=/home/agent_herald[ )]' "$SUT" \
    || { echo "  (expected AGENT_HOME[herald]=/home/agent_herald)"; return 1; }
  grep -Eq '\[herald\]=pantheon-runtime-controller@herald\.service[ )]' "$SUT" \
    || { echo "  (expected AGENT_SERVICE[herald]=pantheon-runtime-controller@herald.service)"; return 1; }
}
run_test herald_static 0 --agent herald

# A fake role map that knows a persona the static maps do not: it answers
# restart-target AND exposes account_persona_map() (loaded by path via runpy).
# 'nobody-acct' has no passwd entry, so AGENT_HOME falls back to /home/<user>.
preflight_derived_persona() {
  : > "$SBX/capture_fails"
  cat > "$SBX/fake_role_map.py" <<'PYEOF'
import sys
def account_persona_map():
    return {"agent_herald": "herald", "ghostacct": "ghost"}
if __name__ == "__main__":
    if sys.argv[1:] == ["restart-target", "ghost"]:
        print("SUPERVISOR=control-plane\nSERVICE=pantheon-persona-consume@ghost.service\nMODE=user\nPANE=ghost-main:0\nSESSION_UNIT=pantheon-runtime-controller@ghost.service")
        sys.exit(0)
    sys.exit(2)
PYEOF
}
postcheck_derived_persona() {
  grep -q 'pane capture failed/empty for ghost-main:0 (as ghostacct)' "$SBX/stdout" \
    || { echo "  (expected derived user ghostacct, pane ghost-main:0)"; return 1; }
  grep -q 'derived seat facts for ghost' "$SBX/stdout" \
    || { echo "  (expected derived-seat note)"; return 1; }
  grep -q 'not poller-checked' "$SBX/stdout" \
    || { echo "  (expected telegram-off note)"; return 1; }
}
run_test derived_persona 0 --agent ghost

# Review (T-7592): a hostile PANE / SESSION_UNIT from restart-target must be refused
# (unknown agent, exit 64), never reach a `bash -c` string. The canary file proves it.
preflight_derived_hostile_pane() {
  : > "$SBX/capture_fails"
  cat > "$SBX/fake_role_map.py" <<PYEOF
import sys
def account_persona_map():
    return {"ghostacct": "ghost"}
if __name__ == "__main__":
    if sys.argv[1:] == ["restart-target", "ghost"]:
        print("SUPERVISOR=control-plane\nSERVICE=x\nMODE=user\nPANE=g';touch $SBX/PWNED;':0\nSESSION_UNIT=pantheon-runtime-controller@ghost.service")
        sys.exit(0)
    sys.exit(2)
PYEOF
}
postcheck_derived_hostile_pane() {
  [[ ! -e "$SBX/PWNED" ]] || { echo "  (hostile pane executed)"; return 1; }
  grep -q "unknown/undetermined agent" "$SBX/stderr" || { echo "  (expected refusal)"; return 1; }
}
run_test derived_hostile_pane 64 --agent ghost
preflight_derived_hostile_unit() {
  : > "$SBX/capture_fails"
  cat > "$SBX/fake_role_map.py" <<PYEOF
import sys
def account_persona_map():
    return {"ghostacct": "ghost"}
if __name__ == "__main__":
    if sys.argv[1:] == ["restart-target", "ghost"]:
        print("SUPERVISOR=control-plane\nSERVICE=x\nMODE=user\nPANE=ghost-main:0\nSESSION_UNIT=u';touch $SBX/PWNED2;':a.service")
        sys.exit(0)
    sys.exit(2)
PYEOF
}
postcheck_derived_hostile_unit() {
  [[ ! -e "$SBX/PWNED2" ]] || { echo "  (hostile unit executed)"; return 1; }
}
run_test derived_hostile_unit 64 --agent ghost

# Unknown persona (fake map = exit 2 for everything): still 64, and the message
# lists known agents including herald.
postcheck_unknown_agent_lists_herald() {
  grep -q "herald" "$SBX/stderr" && grep -q "unknown/undetermined agent" "$SBX/stderr" \
    || { echo "  (expected known-agent list naming herald)"; return 1; }
}
run_test unknown_agent_lists_herald 64 --agent bogus


# --- T-2210 ---------------------------------------------------------------
preflight_renderer_dialog_dismissed() { printf '%s' "$RENDERER_DIALOG" > "$SBX/pane_text"; printf '%s' "$IDLE_PANE" > "$SBX/pane_text_after"; }
postcheck_renderer_dialog_dismissed() {
  # ⚠️ THE KEY MATTERS, not just that something was sent. Option 1 here is
  # "Yes, try it" — enabling a renderer change on a peer's session that nobody
  # asked for, on a fleet whose recovery tooling reads the pane.
  grep -q -- "-l 2" "$SBX/sendkeys_args" || { echo "  (expected option 2 = 'Not now')"; return 1; }
  if grep -q -- "-l 1" "$SBX/sendkeys_args"; then echo "  (sent option 1 = 'Yes, try it' — accepted a UI change on a peer)"; return 1; fi
  return 0
}
preflight_codex_plan_nudge_dismissed() {
  printf '%s' "$CODEX_PLAN_NUDGE" > "$SBX/pane_text"
  printf '%s' "$CODEX_IDLE_PANE" > "$SBX/pane_text_after"
  fake_role_map control-plane
}
postcheck_codex_plan_nudge_dismissed() {
  single_escape_only || { echo "  (expected one invocation containing only Escape)"; return 1; }
  grep -q 'Codex plan suggestion dismissed; pane now idle' "$SBX/stdout" || {
    echo "  (no successful Codex dismissal note)"; return 1;
  }
}
preflight_codex_plan_nudge_footer_only_stays_wedged() {
  printf '%s' "$CODEX_PLAN_NUDGE" > "$SBX/pane_text"
  printf '%s' "$CODEX_FOOTER_ONLY" > "$SBX/pane_text_after"
  fake_role_map control-plane
}
postcheck_codex_plan_nudge_footer_only_stays_wedged() {
  single_escape_only || { echo "  (expected one invocation containing only Escape)"; return 1; }
  grep -q 'composer did not redraw' "$SBX/stdout" || {
    echo "  (footer-only redraw failure was not reported)"; return 1;
  }
}
preflight_codex_plan_nudge_nonadjacent_refused() {
  printf '%s\n' '  Create a plan?' '  unrelated output line' \
    '  shift + tab use Plan mode  esc dismiss' > "$SBX/pane_text"
  printf '%s' "$CODEX_IDLE_PANE" > "$SBX/pane_text_after"
  fake_role_map control-plane
}
postcheck_codex_plan_nudge_nonadjacent_refused() {
  [[ ! -s "$SBX/sendkeys_args" ]] || { echo "  (near-miss triggered send-keys)"; return 1; }
}
preflight_dev_dialog_still_uses_option_1() { printf '%s' "$BOOT_DIALOG" > "$SBX/pane_text"; printf '%s' "$IDLE_PANE" > "$SBX/pane_text_after"; }
postcheck_dev_dialog_still_uses_option_1() {
  grep -q -- "-l 1" "$SBX/sendkeys_args" || { echo "  (dev-channels dialog must still take option 1)"; return 1; }
}
preflight_foreign_harness_refuses() { printf '%s' "$RENDERER_DIALOG" > "$SBX/pane_text"; }
postcheck_foreign_harness_refuses() {
  # codex runs a different TUI; every sentinel in the SUT is Claude Code's.
  if grep -qE -- "-l [0-9]" "$SBX/sendkeys_args"; then echo "  (pressed a key into a foreign harness)"; return 1; fi
  grep -q "harness" "$SBX/stdout" || { echo "  (no harness-refusal note)"; return 1; }
}
preflight_no_service_skips() { printf '%s' "$IDLE_PANE" > "$SBX/pane_text"; }
postcheck_no_service_skips() {
  grep -q "no session-owning service" "$SBX/stdout" || { echo "  (expected an explicit skip note)"; return 1; }
  if grep -q "service  not active" "$SBX/stdout"; then echo "  (warned about an EMPTY unit name)"; return 1; fi
  return 0
}

run_test renderer_dialog_dismissed     0 --agent recovery
run_test codex_plan_nudge_dismissed 0 --agent artisan
run_test codex_plan_nudge_footer_only_stays_wedged 7 --agent artisan
run_test codex_plan_nudge_nonadjacent_refused 7 --agent artisan
run_duplicate_escape_guard_test
run_test dev_dialog_still_uses_option_1 0 --agent recovery
run_test foreign_harness_refuses       7 --agent codex
run_test no_service_skips              0 --agent mason
# T-4159: a control-plane seat's session unit is its runtime controller.
preflight_control_plane_session_unit() { printf '%s' "$IDLE_PANE" > "$SBX/pane_text"; fake_role_map control-plane; }
postcheck_control_plane_session_unit() {
  grep -q "session supervisor for recovery: pantheon-runtime-controller@recovery.service" "$SBX/stdout" \
    || { echo "  (expected the controller as recovery's session unit)"; return 1; }
  if grep -q "agent-telegram-fallback.service" "$SBX/stdout"; then echo "  (named the retired bespoke unit)"; return 1; fi
  return 0
}
run_test control_plane_session_unit    0 --agent recovery

# T-7487: the pane grammar follows the seat's LIVE harness (controller runtime.json,
# the way mailbox_wake resolves it), not only the static AGENT_HARNESS map. Seam:
# PANTHEON_VERIFY_STATE_ROOT = the personas dir holding <agent>/runtime-controller/.
runtime_json() {  # $1=agent $2=harness|raw:<text>
  local d="$SBX/personas/$1/runtime-controller"; mkdir -p "$d"
  if [[ "$2" == raw:* ]]; then printf '%s' "${2#raw:}" > "$d/runtime.json"
  else printf '{"schema":"pantheon-runtime-state/v1","harness":"%s"}' "$2" > "$d/runtime.json"; fi
  export PANTHEON_VERIFY_STATE_ROOT="$SBX/personas"
}
# (a) static-Claude mason failed over to codex: idle codex composer is healthy ...
preflight_live_codex_idle() { printf '%s' "$WATCHMAN_CODEX_IDLE_PANE" > "$SBX/pane_text"; runtime_json mason codex; }
run_test live_codex_idle 0 --agent mason --no-dewedge
# ... and a Claude boot dialog on that pane is NOT dismissed (no Claude keys into codex).
preflight_live_codex_no_claude_dewedge() { printf '%s' "$BOOT_DIALOG" > "$SBX/pane_text"; printf '%s' "$IDLE_PANE" > "$SBX/pane_text_after"; runtime_json mason codex; }
postcheck_live_codex_no_claude_dewedge() {
  if [[ -s "$SBX/sendkeys_args" ]]; then echo "  (violation: sent keys into a live-codex pane)"; return 1; fi
  grep -q "runs the 'codex' harness" "$SBX/stdout" || { echo "  (expected the foreign-harness refusal)"; return 1; }
  return 0
}
run_test live_codex_no_claude_dewedge 7 --agent mason
# (b) no / unreadable / unknown runtime.json keeps the claude branch (boot dialog dismissed).
preflight_live_missing_keeps_claude() { printf '%s' "$BOOT_DIALOG" > "$SBX/pane_text"; printf '%s' "$IDLE_PANE" > "$SBX/pane_text_after"; export PANTHEON_VERIFY_STATE_ROOT="$SBX/personas"; }
run_test live_missing_keeps_claude 0 --agent mason
preflight_live_garbage_keeps_claude() { printf '%s' "$BOOT_DIALOG" > "$SBX/pane_text"; printf '%s' "$IDLE_PANE" > "$SBX/pane_text_after"; runtime_json mason 'raw:{not json'; }
run_test live_garbage_keeps_claude 0 --agent mason
preflight_live_claude_keeps_claude() { printf '%s' "$BOOT_DIALOG" > "$SBX/pane_text"; printf '%s' "$IDLE_PANE" > "$SBX/pane_text_after"; runtime_json mason claude; }
run_test live_claude_keeps_claude 0 --agent mason
# (c) static codex seats unchanged: watchman stays codex with absent / garbage state.
preflight_live_watchman_garbage() { printf '%s' "$WATCHMAN_CODEX_IDLE_PANE" > "$SBX/pane_text"; runtime_json watchman 'raw:{not json'; }
run_test live_watchman_garbage 0 --agent watchman --no-dewedge
preflight_live_codex_agent_refuses() { printf '%s' "$RENDERER_DIALOG" > "$SBX/pane_text"; runtime_json codex codex; }
run_test live_codex_agent_refuses 7 --agent codex

# T-7487 r2: REAL captured codex 0.172 panes (capture-pane -e) through the codex branch.
FIX="$(cd "$(dirname "$0")" && pwd)/fixtures/codex_panes"
codex_fix() {  # $1 = fixture basename
  cp "$FIX/$1" "$SBX/pane_text"; export PANTHEON_VERIFY_STATE_ROOT="$SBX/personas"; runtime_json mason codex; }
preflight_r2_titled_wrapped_idle() { codex_fix codex172_watchman_idle_titled_wrapped_escaped_2026-12-02.txt; }
preflight_r2_hint_row_idle()       { codex_fix codex172_idle_escaped_2026-12-01.txt; }
preflight_r2_badge_idle()          { codex_fix codex172_mason_idle_badge_split_tag_escaped_2026-12-02.txt; }
# T-7527: a codex turn in progress is a working seat, not a wedge (was 7 until T-7527).
preflight_r2_busy_is_working()     { codex_fix codex172_busy_plain_2026-12-01.txt; }
preflight_r2_modal_not_healthy()   { codex_fix codex172_approval_plain_2026-12-01.txt; }
run_test r2_titled_wrapped_idle 0 --agent mason --no-dewedge
run_test r2_hint_row_idle       0 --agent mason --no-dewedge
run_test r2_badge_idle          0 --agent mason --no-dewedge
# T-7527 review of #2478: busy is healthy ONLY for a codex harness, with a composer, no dialog;
# modal and draft win over busy.
BUSY_ROW='• Working (2s • esc to interrupt)'
preflight_r3_draft_beats_busy() {
  codex_fix codex172_draft_escaped_2026-12-01.txt
  { printf '%s\n' "$BUSY_ROW"; cat "$FIX/codex172_draft_escaped_2026-12-01.txt"; } > "$SBX/pane_text"
}
run_test r3_draft_beats_busy 7 --agent mason --no-dewedge
preflight_r3_modal_beats_busy() {
  codex_fix codex172_approval_plain_2026-12-01.txt
  { printf '%s\n' "$BUSY_ROW"; cat "$FIX/codex172_approval_plain_2026-12-01.txt"; } > "$SBX/pane_text"
}
run_test r3_modal_beats_busy 7 --agent mason --no-dewedge
# Footer-only + a stale busy row has no composer: stays wedged (T-6660).
preflight_r3_footer_only_busy_is_wedged() {
  codex_fix codex172_busy_plain_2026-12-01.txt
  printf '%s\n\n  GPT-6.2-Sol high · /tmp/scratch/probe-untrusted · Create hello.txt\n' "$BUSY_ROW" > "$SBX/pane_text"
}
run_test r3_footer_only_busy_is_wedged 7 --agent mason --no-dewedge
# A Claude control-plane seat: a spinner row matches the codex busy row, but busy must not
# be accepted for a non-codex harness, and a Claude dialog footer must still veto.
preflight_r3_claude_dialog_under_spinner_is_wedged() {
  printf '%s\n' '✻ Cogitating… (12s · esc to interrupt)' '' ' Do you want to proceed?' ' ❯ 1. Yes' '   2. No' '' ' Enter to confirm · Esc to cancel' > "$SBX/pane_text"
  fake_role_map control-plane
}
run_test r3_claude_dialog_under_spinner_is_wedged 7 --agent recovery --no-dewedge
# De-wedge ENABLED: a busy pane reads healthy and no key is ever sent into a working turn.
postcheck_r2_busy_is_working() {
  if [[ -s "$SBX/sendkeys_args" ]]; then echo "  (violation: sent keys into a busy codex pane)"; return 1; fi
  return 0
}
run_test r2_busy_is_working     0 --agent mason
run_test r2_modal_not_healthy   7 --agent mason --no-dewedge
# Review of #2461: an unsubmitted draft in the codex composer is NOT healthy (it was rc 0
# through the legacy prompt+footer fall-through).
preflight_r3_draft_not_healthy()       { codex_fix codex172_draft_escaped_2026-12-01.txt; }
preflight_r3_badge_draft_not_healthy() { codex_fix codex172_mason_draft_badge_only_row_escaped_2026-12-02.txt; }
run_test r3_draft_not_healthy       7 --agent mason --no-dewedge
run_test r3_badge_draft_not_healthy 7 --agent mason --no-dewedge
# A classifier that cannot run is not a verdict: an idle pane falls through to the legacy
# check (rc 0), never a false "pane wedged". SUT copy beside a broken codex_composer.
preflight_r3_classifier_error_falls_through() {
  local r="$SBX/repo/tools"; mkdir -p "$r"
  cp "$SUT" "$r/verify_startup.sh"; cp "$(dirname "$SUT")/live_harness.py" "$r/"
  printf 'raise ImportError("broken on purpose (T-7487 test)")\n' > "$r/codex_composer.py"
  export SUT_OVERRIDE="$r/verify_startup.sh"
  codex_fix codex172_idle_escaped_2026-12-01.txt
}
run_test r3_classifier_error_falls_through 0 --agent mason --no-dewedge
# Guard: the default sandbox seam is in force, so a live codex runtime.json cannot leak in.
preflight_r3_seam_is_hermetic_by_default() {
  [[ "$PANTHEON_VERIFY_STATE_ROOT" == "$SBX/personas" ]] || echo "SEAM-NOT-SANDBOXED" > "$SBX/seam_flag"
  printf '%s' "$BOOT_DIALOG" > "$SBX/pane_text"; printf '%s' "$IDLE_PANE" > "$SBX/pane_text_after"
}
postcheck_r3_seam_is_hermetic_by_default() { [[ ! -e "$SBX/seam_flag" ]]; }
run_test r3_seam_is_hermetic_by_default 0 --agent mason

# T-5299: a control-plane seat WITHOUT a Telegram plugin (artisan) gets a session unit from
# restart-target, which used to be the only "has a poller" signal. The poller probe must
# stay NOT_APPLICABLE: an ABSENT verdict there leads to poller_escalate killing a healthy
# session. Boot dialog -> dismissed -> idle is the path that reaches the probe.
preflight_control_plane_no_telegram_is_poller_na() {
  printf '%s' "$BOOT_DIALOG" > "$SBX/pane_text"
  printf '%s' "$IDLE_PANE"   > "$SBX/pane_text_after"
  fake_role_map control-plane
}
postcheck_control_plane_no_telegram_is_poller_na() {
  grep -q "no telegram poller expected for artisan" "$SBX/stdout" || { echo "  (missing NOT_APPLICABLE note)"; return 1; }
  if grep -q "poller child is ABSENT" "$SBX/stdout"; then echo "  (artisan judged comms-dark)"; return 1; fi
  return 0
}
run_test control_plane_no_telegram_is_poller_na 0 --agent artisan

# T-6621 R16: between the Consultant hand-move and commit B, codex-daemon.service is retired
# (inactive) while the static AGENT_SERVICE entry still names it. Pin that this is a SOFT
# warning only -- never rc 7 -- on the cross-account, --no-dewedge path Gate verification uses.
echo "=== T-6621 R16: codex retired-daemon service check is SOFT ==="
setup_sandbox
fake_role_map none
printf '%s' "$CODEX_IDLE_PANE" > "$SBX/pane_text"
cat > "$FAKEBIN/id" <<'EOF'
#!/bin/bash
# Force auto mode to see codex as cross-account on every invoking account.
case "${1:-}" in
  -un) echo fixture-runner ;;
  -u)  echo 4242 ;;
  *)   exec /usr/bin/id "$@" ;;
esac
EOF
chmod +x "$FAKEBIN/id"
cat > "$FAKEBIN/sudo" <<EOF
#!/bin/bash
# Cross-account shim: drop "-n -u <user>" and run the rest as ourselves (PATH shims apply).
printf '%s\n' "\$*" >> "$SBX/r16_sudo_calls"
while [[ "\${1:-}" == -* ]]; do case "\$1" in -u) shift 2 ;; *) shift ;; esac; done
exec "\$@"
EOF
chmod +x "$FAKEBIN/sudo"
cat > "$FAKEBIN/systemctl" <<'EOF'
#!/bin/bash
if [[ "$*" == *"is-active"* ]]; then echo inactive; exit 3; fi
exit 0
EOF
chmod +x "$FAKEBIN/systemctl"
r16_rc=0
bash "$SUT" --agent codex --no-dewedge >"$SBX/stdout" 2>"$SBX/stderr" || r16_rc=$?
r16_ok=1
[[ "$r16_rc" -eq 0 ]] || { echo "  FAIL: expected rc 0, got $r16_rc"; r16_ok=0; }
grep -q "service pantheon-runtime-controller@codex.service not active (got 'inactive') (SOFT)" "$SBX/stdout" \
  || { echo "  FAIL: expected the SOFT service WARN"; r16_ok=0; }
grep -q "=> healthy" "$SBX/stdout" || { echo "  FAIL: expected '=> healthy'"; r16_ok=0; }
grep -q -- "-n -u codex bash -c" "$SBX/r16_sudo_calls" \
  || { echo "  FAIL: expected a same-process cross-account sudo probe"; r16_ok=0; }
if [[ "$r16_ok" == 1 ]]; then echo "  PASS: codex inactive controller (T-6621 B) -> rc 0 + SOFT WARN"; PASS=$((PASS+1)); else cat "$SBX/stdout"; FAIL=$((FAIL+1)); FAILED_TESTS+=("r16_codex_service_soft"); fi
teardown_sandbox

# Review of #2461 (non-blocking 4): the CROSS-ACCOUNT resolve path Recovery takes for
# `--agent mason`: runtime.json unreadable to us -> read it via `sudo -n -u mason cat`.
echo "=== T-7487: cross-account live-harness resolve via sudo ==="
setup_sandbox
fake_role_map none
cp "$FIX/codex172_idle_escaped_2026-12-01.txt" "$SBX/pane_text"
mkdir -p "$SBX/personas/mason/runtime-controller"
: > "$SBX/personas/mason/runtime-controller/runtime.json"; chmod 000 "$SBX/personas/mason/runtime-controller/runtime.json"
cat > "$FAKEBIN/id" <<'IDEOF'
#!/bin/bash
case "${1:-}" in
  -un) echo fixture-runner ;;
  -u)  echo 4242 ;;
  *)   exec /usr/bin/id "$@" ;;
esac
IDEOF
chmod +x "$FAKEBIN/id"
cat > "$FAKEBIN/sudo" <<SUDOEOF
#!/bin/bash
printf '%s\n' "\$*" >> "$SBX/xa_sudo_calls"
while [[ "\${1:-}" == -* ]]; do case "\$1" in -u) shift 2 ;; *) shift ;; esac; done
if [[ "\${1:-}" == cat && "\${2:-}" == */runtime.json ]]; then
  printf '{"schema":"pantheon-runtime-state/v1","harness":"codex"}'; exit 0
fi
exec "\$@"
SUDOEOF
chmod +x "$FAKEBIN/sudo"
xa_rc=0
bash "$SUT" --agent mason --no-dewedge >"$SBX/stdout" 2>"$SBX/stderr" || xa_rc=$?
xa_ok=1
[[ "$xa_rc" -eq 0 ]] || { echo "  FAIL: expected rc 0 (codex idle via the sudo-read harness), got $xa_rc"; xa_ok=0; }
grep -q -- "-n -u agent_sub1 cat .*runtime.json" "$SBX/xa_sudo_calls" \
  || { echo "  FAIL: expected the runtime.json read through sudo -n -u agent_sub1 cat (mason's account)"; xa_ok=0; }
if [[ "$xa_ok" == 1 ]]; then echo "  PASS: cross-account runtime.json read via sudo -> codex branch"; PASS=$((PASS+1)); else cat "$SBX/stdout"; FAIL=$((FAIL+1)); FAILED_TESTS+=("xa_live_harness_sudo"); fi
chmod 600 "$SBX/personas/mason/runtime-controller/runtime.json" 2>/dev/null
teardown_sandbox

echo "=== T-2210: every seat is addressable ==="
for a in recovery orchestrator specialist archivist mason artisan codex watchman; do
  if bash "$SUT" --agent "$a" --self --no-dewedge >/dev/null 2>&1 || [ $? -ne 64 ]; then
    echo "  PASS: $a is a known agent"; PASS=$((PASS+1))
  else
    echo "  FAIL: $a not in the agent table"; FAIL=$((FAIL+1)); FAILED_TESTS+=("agent_$a")
  fi
done

echo "=== T-5748: Watchman startup-contract topology ==="
watchman_contract=0
grep -q '\[watchman\]=codex-fallback' "$SUT" || { echo "  FAIL: Watchman account missing"; watchman_contract=1; }
grep -q '\[watchman\]=codex-fallback-main:0' "$SUT" || { echo "  FAIL: Watchman pane missing"; watchman_contract=1; }
grep -q '\[watchman\]=pantheon-runtime-controller@watchman.service' "$SUT" || { echo "  FAIL: Watchman controller unit missing"; watchman_contract=1; }
grep -q '\[watchman\]=0' "$SUT" || { echo "  FAIL: Watchman must not require a Telegram poller"; watchman_contract=1; }
grep -q '\[watchman\]=/home/codex-fallback' "$SUT" || { echo "  FAIL: Watchman home missing"; watchman_contract=1; }
grep -q '\[watchman\]=codex' "$SUT" || { echo "  FAIL: Watchman Codex harness missing"; watchman_contract=1; }
if [[ "$watchman_contract" == 0 ]]; then
  echo "  PASS: Watchman account/pane/controller/no-poller/home/harness contract"
  PASS=$((PASS+1))
else
  FAIL=$((FAIL+1)); FAILED_TESTS+=("watchman_contract")
fi

# --- constants must stay byte-equal with handoff_and_restart.sh (drift guard) ---
echo "=== constant-drift guard ==="
HR="$(cd "$(dirname "$0")" && pwd)/handoff_and_restart.sh"
drift=0
for v in BOOT_DIALOG_SENTINEL BOOT_RENDERER_SENTINEL BOOT_DISMISS_DENYLIST VERIFY_PATTERN IDLE_SENTINEL DIALOG_EXCLUDE; do
  # Compare the single-quoted VALUE only (handoff_and_restart.sh has trailing
  # inline comments; verify_startup.sh doesn't — the values must match).
  a="$(sed -n "s/^$v=\('[^']*'\).*/\1/p" "$SUT" | head -1)"
  b="$(sed -n "s/^$v=\('[^']*'\).*/\1/p" "$HR" | head -1)"
  if [[ "$a" != "$b" ]]; then
    echo "  FAIL: $v drifted between verify_startup.sh and handoff_and_restart.sh"
    echo "    verify_startup: $a"; echo "    handoff_restart: $b"
    drift=1
  fi
done
if [[ "$drift" == 0 ]]; then echo "  PASS: shared constants byte-equal"; PASS=$((PASS+1)); else FAIL=$((FAIL+1)); FAILED_TESTS+=("constant_drift"); fi

# --- T-0816: the retired bridge-client path must not regress. All three agents
# self-poll their own bot (T-0767); telegram_check probes own-bot getMe only —
# no AGENT_BRIDGE_CLIENT map, no bridge /health probe. ---
echo "=== bridge-client retirement guard (T-0816) ==="
bridge_resid=0
if grep -qE 'AGENT_BRIDGE_CLIENT|HEALTH_URL|8765' "$SUT"; then
  echo "  FAIL: residual bridge-client probe (map / health-URL / :8765) in verify_startup.sh"
  bridge_resid=1
fi
if ! grep -q 'getMe' "$SUT"; then
  echo "  FAIL: telegram_check own-bot getMe plugin probe missing"
  bridge_resid=1
fi
if [[ "$bridge_resid" == 0 ]]; then echo "  PASS: bridge path retired; single plugin getMe probe for all agents"; PASS=$((PASS+1)); else FAIL=$((FAIL+1)); FAILED_TESTS+=("bridge_retirement"); fi

echo
echo "Results: $PASS passed, $FAIL failed"
(( FAIL == 0 )) || { printf 'Failed: %s\n' "${FAILED_TESTS[*]}"; exit 1; }
