---
symptom: "an Opus seat answers every request, even a benign keep-going nudge, with 'API Error: ... violate our Usage Policy ... violative cyber content'; process, poller and auth all read green"
fix: "restart the seat's session to clear the flagged context (control-plane: handoff_and_restart.sh --supervisor control-plane); don't re-run the research on Opus to verify it; prevent it by sending cyber research to a Sonnet subagent (research-dispatch Standard 4)"
domain: "claude-code, anthropic-api, research, seat-liveness"
---
## Symptom

A Claude Code seat on Opus wedges during sanctioned defensive security research (CVE mechanics, malware or supply-chain-worm detail):

- The pane shows: `API Error: Claude Code is unable to respond ... violate our Usage Policy ... violative cyber content ... Cyber Verification Program ... retry with Sonnet`.
- The session JSONL has assistant entries with `"stop_reason":"refusal"`, `"stop_details":{"type":"refusal","category":"cyber",...}`, `"model":"<synthetic>"` and `isApiErrorMessage: true`.
- After the first refusal, **every later request refuses too**, including benign 15-minute keep-going nudges (18 consecutive blocks in the first instance).
- Process, Telegram poller, credentials and quota all read green. This is a separate liveness axis from auth-death, model outage and the cap modal.

## Cause

Anthropic's real-time cyber safeguard (Opus-specific) classifies the whole session context. Once raw exploit detail enters the orchestrator's own context (usually its own WebSearch "verification"), the flagged content stays there, so each new request re-trips the classifier. It is a false positive on defensive research, not the seat misbehaving.

## Fix

1. Recover by restarting the seat's session, which clears the flagged context. Resolve the supervisor first: `python3 tools/agent_role_map.py restart-target <persona>`. Control-plane seats cycle through `tools/handoff_and_restart.sh --supervisor control-plane` (see the canonical invocation in the persona-daemon-liveness-recovery SOP). Never restart a retired bespoke unit.
2. Confirm: a fresh prompt, an Opus request answered without a refusal, and credentials still valid. Reports committed before the block survive.
3. Do **not** re-run the research yourself to "verify the finding": the recovering seat is also on Opus and would wedge the same way. Flag the committed report for review instead.
4. Prevention (ratified, the operator TG 3338): cyber-sensitive research and claim-verification run in a **Sonnet subagent**, never the Opus orchestrator's own search. See `sop/standard/research-dispatch-deliverable-standards.md` Standard 4.

## Verification

Observed 2026-06-22 on Specialist (agent-specialist), watch dispatch T-1220, `mcp-supply-chain` topic: 18 consecutive refusals. Re-check on any suspect seat with `grep -c '"category":"cyber"' <session>.jsonl` (more than 0 = this wedge) plus the `violate our Usage Policy` pane line. A restart of that session cleared it (verified then: fresh prompt, Opus request answered, creds OK).

## Discovered
- T-1220 (incident), T-1276 (Standard 4, Sonnet-for-cyber policy), 2026-06-22. Promoted from Recovery's private memory by T-7641 (2026-12-04).

## Keywords
cyber, classifier, safeguard, refusal, stop_reason refusal, category cyber, violate our Usage Policy, violative cyber content, Cyber Verification Program, retry with Sonnet, wedge, wedged session, opus, security research, exploit, malware, supply-chain, watch dispatch, specialist
