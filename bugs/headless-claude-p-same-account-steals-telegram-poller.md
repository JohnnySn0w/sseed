---
symptom: "interactive session's mcp__plugin_telegram_telegram__* tools vanish mid-session while the poller subprocess shows alive; coincides with a headless claude -p run fired under the same unix account (second plugin poller → Telegram getUpdates 409 conflict)"
fix: "every headless claude -p on an agent seat MUST use one of the three sanctioned Telegram-safe shapes below: --safe-mode; empty setting sources plus strict MCP; or strict empty MCP config plus Telegram explicitly disabled (verified through plugin 0.0.7 on 2026-11-22, T-6491). Do NOT use --bare — it disables OAuth and breaks keyless-seat sub-billing"
domain: "telegram-channel / headless-claude"
---

# Headless `claude -p` under the HO account steals the Telegram poller → MCP binding drop

**Symptom:** the interactive session's `mcp__plugin_telegram_telegram__*` tools vanish mid-session ("known flap"), while the poller subprocess still shows alive. Coincides with any headless `claude -p` run fired under the same unix user/account.

**Mechanism:** a bare headless run loads user-scope settings, which include the telegram channel plugin. The plugin spawns its own Bot-API poller; Telegram allows exactly one `getUpdates` consumer per bot token, so the two pollers conflict (409) and the interactive session's binding loses. First confirmed 2026-08-12: GEPA probe fired 13:22Z, binding dropped ~13:22Z (the operator spotted the correlation, TG 7793).

**Fix:** every headless `claude -p` call on an agent seat MUST use one of these three sanctioned Telegram-safe shapes. The first two are pluginless; the third selectively disables Telegram while retaining other user customizations:

1. Disable all customizations (preferred when the probe needs none; re-verified 2026-11-22, T-6491):

```
claude -p "..." --safe-mode
```

2. Load no settings and no configured MCP servers (verified live 2026-08-12, T-2809):

```
claude -p "..." --setting-sources "" --strict-mcp-config
```

`--setting-sources ""` loads no user/project settings → no plugins → no second poller. `--strict-mcp-config` ignores all MCP server configs. Verified: isolated probe ran 5s ok and the interactive MCP binding survived (post-probe reply TG 7795 delivered over the normal channel).

3. Keep user settings but explicitly disable Telegram and load an empty MCP config (verified 2026-11-10, T-5674):

```
claude -p "..." --strict-mcp-config --mcp-config '{"mcpServers":{}}' \
  --settings '{"enabledPlugins":{"telegram@claude-plugins-official":false}}'
```

**Shape discipline (T-6491, enforced by `tools/hooks/mcp-list-guard.py`):** type each shape on ONE line, exactly as above (the backslash continuation in shape 3 is for reading only). The guard walks the command's argv against a closed allowlist and refuses any extra or unknown option, any option whose required value is another flag, and any parameter expansion, command substitution, backtick, glob, brace, here-string or redirection inside the `claude` segment. The one optional extra is `--output-format text|json|stream-json`. A quoted `"$VAR"` is accepted only as the prompt itself.

**Trap:** do NOT reach for `--bare` — it skips OAuth/keychain entirely (auth strictly `ANTHROPIC_API_KEY`), which breaks the keyless-seat sub-billing model that headless-under-Max depends on.

**Blast radius:** any bulk headless executor (GEPA Phase 2 rollouts, future eval loops) repeats the collision per call if unflagged. Recovery from a dropped binding historically required a session restart; a direct Bot API `sendMessage` call (curl, token from the seat's channels/telegram/.env) covers outbound in the meantime.

The third shape is for a probe that needs user-scope agents, skills or hooks and therefore can't use `--safe-mode` or `--setting-sources ""`. The plugin is now more aggressive than a 409: `server.ts` (0.0.7) SIGTERMs whichever process holds `~/.claude/channels/telegram/bot.pid`, so the live seat's poller process dies outright (it does not just lose the binding). Recovery is `/mcp` → reconnect in the live pane, or a controller cycle. `tools/persona_orientation_live_probe.py` carries the third shape as `ISOLATION_ARGS`.

## Verification

Run the variant from an empty dir, then `ls ~/.cache/claude-cli-nodejs/<that-cwd-slug>/`: it has no `mcp-logs-plugin-telegram-telegram/` dir, while an unflagged run creates one (observed 2026-11-10; the unflagged probe runs at 12:37Z and 12:42-12:46Z each killed orchestrator's poller).

T-6491 repeated that cache-directory control on 2026-11-22 from the non-Telegram `agent_sub2` seat with Claude Code 2.1.322 and the official Telegram plugin manifest at 0.0.7, installed at disposable local scope. `claude -p "/usage" --safe-mode` returned 0 and created no `mcp-logs-plugin-telegram-telegram/` directory; the identical unflagged control returned 0 and created one. The local plugin install was then removed successfully.
