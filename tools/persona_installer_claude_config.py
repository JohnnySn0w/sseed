"""T-7651 (B4 slice 1 of T-7574): the declared Claude settings profile, merge-preserving.

instance.yaml ``persona_installer.claude_config`` declares, for the personas it lists, the
``~/.claude/settings.json`` entries the installer owns:

    claude_config:
      base:                       # every opted-in claude seat
        env: {CLAUDE_CODE_DISABLE_FILE_MENTIONS: "1"}   # one SETTINGS_ENV_KIND op per key (T-5851)
        allow: [...]              # permissions.allow entries
        deny:  ["Read(~/.claude/.credentials.json)", "Read(~/.ssh/id_*)"]
      personas:                   # opt-in list; the value is the explicit per-seat delta
        herald: {allow: [...], deny: [...]}

The effective permission set for a persona is ``base`` + the capability overlay derived from
``tools/mcp_allowlist.yaml`` (per-tool names, never ``mcp__<server>__*``) + the per-seat delta,
deduplicated in first-seen order. Everything here is pure document logic over a parsed settings
dict; the byte I/O (parse, render, atomic write) stays with the ``seat-claude-settings-env`` helpers
in ``persona_installer`` so both kinds share one writer.

S2 adds the hooks declaration (``claude_config.hooks``: a catalog of HOW each hook is rendered, a base list, capability
overlays, plus per-persona ``capabilities`` and ``hooks_extra``). HOOK_ALLOWLIST (tools/context_fill_monitor.py) stays the
single curated list: ``resolve_hooks`` intersects with it and withholds, never grants, what it does not name.
Registrations ride the merge kind (``desired["hooks"]``) and are matched by (event, script basename).

Merge rule: append-only set union into ``permissions.allow`` / ``permissions.deny``. Foreign entries,
their order and every key this declaration does not name are untouched. The receipt records exactly
the entries this apply added (and the containers it created); rollback removes only those.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence

from tools.persona_installer_contracts import CLAUDE_CONFIG_MAX_ENV_KEYS, ManifestError, OperationFailed

SETTINGS_MERGE_KIND = "seat-claude-settings-merge"
SETTINGS_MERGE_OP_ID = "harness.claude-settings-profile"
ENV_OP_PREFIX = "harness.claude-env."

MAX_ENTRIES = 200
MAX_ENTRY_LEN = 256
MAX_ENV_KEYS = CLAUDE_CONFIG_MAX_ENV_KEYS
_ENTRY_RE = re.compile(r"^[\x21-\x7e][\x20-\x7e]*\Z")  # printable ASCII, no leading space, no control chars
# harness.claude-env.<KEY> must fit the engine's 64-char operation id: 19-char prefix + 45 = 64
_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,44}\Z")
_PERSONA_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")
_TOP = {"base", "personas", "hooks", "links"}
_BASE = {"env", "allow", "deny"}
_DELTA = {"allow", "deny", "capabilities", "hooks_extra"}
# T-7651 S2: hook declaration. A capability turns an overlay of hooks on; HOOK_ALLOWLIST still gates each name.
CAPABILITIES = ("telegram", "urgent_mailbox", "managed_checkout")
HOOK_EVENTS = frozenset({
    "PreToolUse", "PostToolUse", "SessionStart", "Stop", "SubagentStart", "SubagentStop", "StopFailure",
    "UserPromptSubmit",
})
HOOK_FILE_CLASSES = ("clone", "deployed", "shared")
HOOK_FORMS = ("copy", "symlink")
HOOK_INSTALL_KIND = "seat-claude-hook-install"
HOOK_INSTALL_OP_ID = "harness.claude-hooks-install"
_HOOK_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}\.(?:py|sh)\Z")
HOOK_NAME_RE = _HOOK_NAME_RE  # public alias: the installer binds receipt paths to it
_HOOK_SPEC = {"event", "matcher", "command", "timeout", "file", "form", "source"}


def _entries(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_ENTRIES:
        raise ManifestError(f"{field} must be a list of at most {MAX_ENTRIES} strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or len(item) > MAX_ENTRY_LEN or not _ENTRY_RE.match(item):
            raise ManifestError(f"{field} entries must be printable single-line strings")
        if item not in out:
            out.append(item)
    return out


def validate_claude_config(raw: Any, *, reserved_env_keys: Sequence[str] = ()) -> dict[str, Any]:
    """The normalized block: {"base": {"env", "allow", "deny"}, "personas": {name: {"allow", "deny"}}}.
    Unknown keys, a non-string env value, an env key another op owns, or an entry on both lists fail."""
    if not isinstance(raw, Mapping) or set(raw) - _TOP or "personas" not in raw:
        raise ManifestError("persona_installer.claude_config needs personas and only base, personas")
    base_raw = raw.get("base") or {}
    if not isinstance(base_raw, Mapping) or set(base_raw) - _BASE:
        raise ManifestError("persona_installer.claude_config.base has unknown keys")
    env_raw = base_raw.get("env") or {}
    if not isinstance(env_raw, Mapping) or len(env_raw) > MAX_ENV_KEYS:
        raise ManifestError("claude_config.base.env must be a small mapping")
    env: dict[str, str] = {}
    for key, value in env_raw.items():
        if not isinstance(key, str) or not _ENV_KEY_RE.match(key) or key in reserved_env_keys:
            raise ManifestError(f"claude_config.base.env key {key!r} is invalid or owned by another op")
        if not isinstance(value, str) or not value or len(value) > MAX_ENTRY_LEN or "\n" in value:
            raise ManifestError(f"claude_config.base.env.{key} must be a short non-empty string")
        env[key] = value
    base = {
        "env": env,
        "allow": _entries(base_raw.get("allow"), "claude_config.base.allow"),
        "deny": _entries(base_raw.get("deny"), "claude_config.base.deny"),
    }
    personas_raw = raw["personas"]
    if not isinstance(personas_raw, Mapping) or not personas_raw:
        raise ManifestError("claude_config.personas must be a non-empty mapping")
    personas: dict[str, dict[str, list[str]]] = {}
    for name, delta in personas_raw.items():
        if not isinstance(name, str) or not _PERSONA_RE.match(name):
            raise ManifestError(f"claude_config.personas key {name!r} is not a persona name")
        delta = {} if delta is None else delta
        if not isinstance(delta, Mapping) or set(delta) - _DELTA:
            raise ManifestError(f"claude_config.personas.{name} has unknown keys")
        caps = delta.get("capabilities") or []
        if (not isinstance(caps, list) or len(set(caps)) != len(caps)
                or any(c not in CAPABILITIES for c in caps)):
            raise ManifestError(f"claude_config.personas.{name}.capabilities must be a subset of {list(CAPABILITIES)}")
        extra = delta.get("hooks_extra") or []
        if (not isinstance(extra, list) or len(set(extra)) != len(extra) or len(extra) > MAX_ENTRIES
                or any(not isinstance(h, str) or not _HOOK_NAME_RE.match(h) for h in extra)):
            raise ManifestError(f"claude_config.personas.{name}.hooks_extra must be a list of hook file names")
        personas[name] = {
            "allow": _entries(delta.get("allow"), f"claude_config.personas.{name}.allow"),
            "deny": _entries(delta.get("deny"), f"claude_config.personas.{name}.deny"),
            "capabilities": list(caps),
            "hooks_extra": list(extra),
        }
    block: dict[str, Any] = {"base": base, "personas": personas}
    block["hooks"] = _validate_hooks(raw.get("hooks"), personas)
    block["links"] = _validate_links(raw.get("links"))
    for name in personas:
        resolve_permissions(block, name)  # raises on an allow/deny contradiction
    return block


# T-7651 S2 rebound: a hook command is CODE the seat runs at every session start, so the catalog may carry only
# one grammar and the script path is bound to the hook's class; the allowlist gates the NAME, these gate the TEXT.
HOOK_SOURCE_EXCEPTIONS = {"adaptive_finish_detect.py": "tools/adaptive_finish_detect.py"}  # the one hook outside tools/hooks
HOOK_SHARED_PREFIX = "/home/pantheon-shared/presence-hooks/"
_CMD_CHARS_RE = re.compile(r"^[A-Za-z0-9_ ./{}=:,+-]+\Z")
_CMD_ARG_RE = re.compile(r"^[A-Za-z0-9_=.:,+-]+\Z")  # plain arguments: no slash (so no second path), no shell syntax
_CMD_PATH_RE = re.compile(r"^(?:\{home\})?(?:/[A-Za-z0-9_.-]+)+\Z")


def expected_source(name: str) -> str:
    """The only repo path a hook's canonical may come from: tools/hooks/<name>, or the one named exception."""
    return HOOK_SOURCE_EXCEPTIONS.get(name, f"tools/hooks/{name}")


def parse_hook_command(command: str) -> tuple[str, str] | None:
    """(script path template, interpreter) when `command` matches the ONLY accepted grammar, else None:

        [python3 [-S] | bash | sh] <path> [plain args...]      or a bare <path> to an executable script

    single spaces, EXACTLY one script token (a *.py / *.sh basename), no shell metacharacter, no quoting, no
    second path. python3 runs only *.py, bash/sh only *.sh. <path> starts with {home} or is absolute."""
    if not isinstance(command, str) or not _CMD_CHARS_RE.match(command) or len(command) > MAX_ENTRY_LEN:
        return None
    tokens = command.split(" ")
    if not all(tokens):
        return None
    interpreter = ""
    if tokens[0] == "python3":
        interpreter = "python3 -S" if tokens[1:2] == ["-S"] else "python3"
        tokens = tokens[2:] if interpreter == "python3 -S" else tokens[1:]
    elif tokens[0] in ("bash", "sh"):
        interpreter, tokens = tokens[0], tokens[1:]
    if not tokens:
        return None
    path, args = tokens[0], tokens[1:]
    if "{" in command.replace("{home}", "") or command.count("{home}") > 1 or ("{home}" in command and not path.startswith("{home}/")):
        return None
    if not _CMD_PATH_RE.match(path):
        return None
    base = path.rsplit("/", 1)[-1]
    if not _HOOK_NAME_RE.match(base):
        return None
    if any(not _CMD_ARG_RE.match(a) or _HOOK_NAME_RE.match(a) for a in args):
        return None
    if (interpreter.startswith("python3") and not base.endswith(".py")) or (
        interpreter in ("bash", "sh") and not base.endswith(".sh")
    ):
        return None
    return path, interpreter


def bound_hook_path(name: str, cls: str) -> str:
    """The exact script path template each class may run."""
    return {
        "clone": "{home}/pantheon-config/" + expected_source(name),
        "deployed": "{home}/.claude/hooks/" + name,
        "shared": HOOK_SHARED_PREFIX + name,
    }[cls]


def hook_command_ok(command: str) -> bool:
    """The class-free half (used when a RENDERED registration is re-checked at apply): grammar only."""
    return parse_hook_command(command) is not None


LINK_SURFACES = ("agents", "skills", "brief")


def _validate_links(raw: Any) -> dict[str, bool] | None:
    """T-7651 S3: which claude-home link surfaces the declaration owns: the agents directory link, the per-skill
    links and ~/CLAUDE.md (a symlink into the managed clone, or a copy on a seat without one). None = undeclared."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or not raw or set(raw) - set(LINK_SURFACES) or not all(
        isinstance(v, bool) for v in raw.values()
    ):
        raise ManifestError(f"claude_config.links must be a mapping of {list(LINK_SURFACES)} to booleans")
    return {surface: bool(raw.get(surface, False)) for surface in LINK_SURFACES}


def hook_basename(command: str) -> str | None:
    """The hook script a registered command runs: the last whitespace token that ends in .py or .sh
    (so `python3 -S /x/worker-guard-v2.py`, `bash /x/a.sh` and `/x/a.py --runtime claude` agree)."""
    found = None
    for token in command.split():
        base = token.rsplit("/", 1)[-1]
        if _HOOK_NAME_RE.match(base):
            found = base
    return found


def _validate_hooks(raw: Any, personas: Mapping[str, Mapping[str, Any]]) -> dict[str, Any] | None:
    """The normalized hooks block {"catalog", "base", "overlays"}, or None when undeclared. The catalog
    carries only HOW a hook is rendered and installed; WHETHER a seat gets it is the lists plus HOOK_ALLOWLIST."""
    if raw is None:
        for name, delta in personas.items():
            if delta["hooks_extra"]:  # capabilities may stand alone: S3 reads managed_checkout for the brief form
                raise ManifestError(f"claude_config.personas.{name} names hooks but claude_config.hooks is absent")
        return None
    if not isinstance(raw, Mapping) or set(raw) - {"catalog", "base", "overlays"} or "catalog" not in raw:
        raise ManifestError("claude_config.hooks needs a catalog and only catalog, base, overlays")
    catalog_raw = raw["catalog"]
    if not isinstance(catalog_raw, Mapping) or not catalog_raw or len(catalog_raw) > MAX_ENTRIES:
        raise ManifestError("claude_config.hooks.catalog must be a non-empty mapping")
    catalog: dict[str, dict[str, Any]] = {}
    for name, spec in catalog_raw.items():
        if not isinstance(name, str) or not _HOOK_NAME_RE.match(name):
            raise ManifestError(f"claude_config.hooks.catalog key {name!r} is not a hook file name")
        if not isinstance(spec, Mapping) or set(spec) - _HOOK_SPEC or not {"event", "command", "file"} <= set(spec):
            raise ManifestError(f"claude_config.hooks.catalog.{name} needs event, command, file and only {sorted(_HOOK_SPEC)}")
        out: dict[str, Any] = {"event": spec["event"], "command": spec["command"], "file": spec["file"]}
        if out["event"] not in HOOK_EVENTS:
            raise ManifestError(f"claude_config.hooks.catalog.{name}.event {out['event']!r} is not a hook event")
        command = out["command"]
        if not isinstance(command, str) or not _ENTRY_RE.match(command) or len(command) > MAX_ENTRY_LEN:
            raise ManifestError(f"claude_config.hooks.catalog.{name}.command must be printable single-line text")
        if out["file"] not in HOOK_FILE_CLASSES:
            raise ManifestError(f"claude_config.hooks.catalog.{name}.file must be one of {list(HOOK_FILE_CLASSES)}")
        parsed = parse_hook_command(command)
        if parsed is None:
            raise ManifestError(
                f"claude_config.hooks.catalog.{name}.command must be [python3 [-S] | bash | sh] <path> [plain args] "
                "with exactly one script token and no shell syntax")
        if parsed[0] != bound_hook_path(name, out["file"]):
            raise ManifestError(
                f"claude_config.hooks.catalog.{name}.command must run {bound_hook_path(name, out['file'])} "
                f"(the {out['file']} class path), not {parsed[0]}")
        if "matcher" in spec:
            matcher = spec["matcher"]
            if not isinstance(matcher, str) or not matcher or len(matcher) > MAX_ENTRY_LEN or "\n" in matcher:
                raise ManifestError(f"claude_config.hooks.catalog.{name}.matcher must be a short non-empty string")
            out["matcher"] = matcher
        if "timeout" in spec:
            timeout = spec["timeout"]
            if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 600:
                raise ManifestError(f"claude_config.hooks.catalog.{name}.timeout must be 1..600 seconds")
            out["timeout"] = timeout
        if out["file"] == "deployed":
            if spec.get("form") not in HOOK_FORMS:
                raise ManifestError(f"claude_config.hooks.catalog.{name}.form must be one of {list(HOOK_FORMS)}")
            out["form"] = spec["form"]
        elif "form" in spec:
            raise ManifestError(f"claude_config.hooks.catalog.{name}.form applies only to deployed hooks")
        if "source" in spec:
            if spec["source"] != expected_source(name) or out["file"] == "shared":
                raise ManifestError(
                    f"claude_config.hooks.catalog.{name}.source must be {expected_source(name)} (tools/hooks/<name>; "
                    f"the one named exception is {sorted(HOOK_SOURCE_EXCEPTIONS)}) and is not allowed on a shared hook")
            out["source"] = spec["source"]
        catalog[name] = out

    def names(value: Any, field: str) -> list[str]:
        if (not isinstance(value, list) or len(value) > MAX_ENTRIES or len(set(value)) != len(value)
                or any(v not in catalog for v in value)):
            raise ManifestError(f"{field} must be a list of distinct catalog hook names")
        return list(value)

    base = names(raw.get("base") or [], "claude_config.hooks.base")
    overlays_raw = raw.get("overlays") or {}
    if not isinstance(overlays_raw, Mapping) or set(overlays_raw) - set(CAPABILITIES):
        raise ManifestError(f"claude_config.hooks.overlays keys must be a subset of {list(CAPABILITIES)}")
    overlays = {cap: names(overlays_raw.get(cap) or [], f"claude_config.hooks.overlays.{cap}") for cap in CAPABILITIES}
    for name, delta in personas.items():
        for hook in delta["hooks_extra"]:
            if hook not in catalog:
                raise ManifestError(f"claude_config.personas.{name}.hooks_extra {hook!r} is not in the hooks catalog")
    return {"catalog": catalog, "base": base, "overlays": overlays}


def resolve_hooks(
    block: Mapping[str, Any], persona: str, allowlist: Any
) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """(resolved catalog specs with a `name`, withheld [(name, reason)]). Resolved = base + the overlays of the
    persona's capabilities + its explicit extras, in that first-seen order, INTERSECTED with HOOK_ALLOWLIST[persona]:
    a name outside it is withheld (never installed, never registered), never silently granted. An absent
    allowlist (a persona the curated list does not know) withholds everything."""
    hooks = block.get("hooks")
    if not hooks:
        return [], []
    delta = block["personas"][persona]
    wanted = _union(
        hooks["base"],
        *[hooks["overlays"][cap] for cap in CAPABILITIES if cap in delta["capabilities"]],
        delta["hooks_extra"],
    )
    resolved: list[dict[str, Any]] = []
    withheld: list[tuple[str, str]] = []
    for name in wanted:
        if allowlist is None:
            withheld.append((name, "persona has no HOOK_ALLOWLIST entry"))
        elif name not in allowlist:
            withheld.append((name, "not in HOOK_ALLOWLIST[persona]"))
        else:
            resolved.append({"name": name, **hooks["catalog"][name]})
    return resolved, withheld


def render_command(spec: Mapping[str, Any], home: str) -> str:
    return str(spec["command"]).replace("{home}", home)


def _union(*lists: Sequence[str]) -> list[str]:
    out: list[str] = []
    for items in lists:
        for item in items:
            if item not in out:
                out.append(item)
    return out


def resolve_permissions(
    block: Mapping[str, Any],
    persona: str,
    overlay: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, list[str]]:
    """base + overlay (derived per-tool entries) + the persona's delta, in first-seen order."""
    overlay = overlay or {}
    delta = block["personas"][persona]
    allow = _union(block["base"]["allow"], overlay.get("allow", ()), delta["allow"])
    deny = _union(block["base"]["deny"], overlay.get("deny", ()), delta["deny"])
    both = [item for item in allow if item in deny]
    if both:
        raise ManifestError(f"claude_config for {persona}: {both[0]!r} is on both allow and deny")
    return {"allow": allow, "deny": deny}


def mcp_overlay(registry: Any, persona: str) -> dict[str, list[str]]:
    """Per-tool permission entries for `persona` from the MCP registry. Gated by each server's `seats`
    list; a server with no `tools` contributes nothing. Never a wildcard."""
    allow: list[str] = []
    deny: list[str] = []
    for name, server in registry.servers.items():
        if persona not in server.seats:
            continue
        allow += [f"mcp__{name}__{tool}" for tool in server.tools_allow]
        deny += [f"mcp__{name}__{tool}" for tool in server.tools_deny]
    return {"allow": allow, "deny": deny}


# --------------------------------------------------------------------------- document logic


def _permissions(doc: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """The permissions object, None when absent; OperationFailed when it is not an object or a list
    key is not a list of strings (we will not guess at a shape we do not own)."""
    if doc is None or "permissions" not in doc:
        return None
    perms = doc["permissions"]
    if not isinstance(perms, Mapping):
        raise OperationFailed("settings.json permissions is not an object; refusing to touch it")
    for key in ("allow", "deny"):
        if key in perms and (
            not isinstance(perms[key], list) or not all(isinstance(item, str) for item in perms[key])
        ):
            raise OperationFailed(f"settings.json permissions.{key} is not a list of strings; refusing to touch it")
    return perms


def _registered(doc: Mapping[str, Any] | None) -> set[tuple[str, str]]:
    """The (event, basename) pairs the settings file already registers. OperationFailed when `hooks` is
    not the shape Claude Code writes (we will not guess at a structure we do not own)."""
    if doc is None or "hooks" not in doc:
        return set()
    hooks = doc["hooks"]
    if not isinstance(hooks, Mapping):
        raise OperationFailed("settings.json hooks is not an object; refusing to touch it")
    found: set[tuple[str, str]] = set()
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise OperationFailed(f"settings.json hooks.{event} is not a list; refusing to touch it")
        for group in groups:
            entries = group.get("hooks") if isinstance(group, Mapping) else None
            if not isinstance(entries, list):
                raise OperationFailed(f"settings.json hooks.{event} holds a malformed group; refusing to touch it")
            for entry in entries:
                command = entry.get("command") if isinstance(entry, Mapping) else None
                base = hook_basename(command) if isinstance(command, str) else None
                if base:
                    found.add((str(event), base))
    return found


def _wanted_hooks(desired: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return list(desired.get("hooks") or ())


def _missing_hooks(doc: Mapping[str, Any] | None, desired: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    have = _registered(doc)
    out: list[Mapping[str, Any]] = []
    for item in _wanted_hooks(desired):
        key = (item["event"], hook_basename(item["command"]))
        if key not in have and not any(
            (o["event"], hook_basename(o["command"])) == key for o in out
        ):
            out.append(item)
    return out


def merge_verdict(doc: Mapping[str, Any] | None, desired: Mapping[str, Any]) -> tuple[str, str]:
    """('matching' | 'absent' | 'conflicting', detail). Matching = every desired entry is already on
    its list and every desired hook is already registered under its event (matched by (event, basename):
    the command form, matcher and timeout a seat carries do not matter). Conflicting = a desired allow is on
    deny or a desired deny is on allow."""
    if doc is None:
        return "absent", "settings.json absent; will be created"
    perms = _permissions(doc) or {}
    allow, deny = list(perms.get("allow", [])), list(perms.get("deny", []))
    clash = [e for e in desired.get("allow", ()) if e in deny] + [e for e in desired.get("deny", ()) if e in allow]
    if clash:
        return "conflicting", f"{clash[0]!r} sits on the opposite permissions list; refusing to flip it"
    missing = [e for e in desired.get("allow", ()) if e not in allow] + [
        e for e in desired.get("deny", ()) if e not in deny
    ]
    hooks_missing = _missing_hooks(doc, desired)
    if not missing and not hooks_missing:
        return "matching", "every declared permission entry and hook registration is already present"
    return "absent", f"{len(missing)} permission entries and {len(hooks_missing)} hook registrations will be added"


def apply_merge(
    doc: dict[str, Any] | None, desired: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """(new doc, added {"allow","deny","hooks"}, containers created). Append-only; mutates and returns doc."""
    doc = {} if doc is None else doc
    created: list[str] = []
    added: dict[str, Any] = {"allow": [], "deny": [], "hooks": []}
    for key in ("allow", "deny"):
        want = [e for e in desired.get(key, ()) if e not in (_permissions(doc) or {}).get(key, [])]
        if not want:
            continue
        if "permissions" not in doc:
            doc["permissions"] = {}
            created.append("permissions")
        perms = doc["permissions"]
        if key not in perms:
            perms[key] = []
            created.append(key)
        perms[key].extend(want)
        added[key] = want
    for item in _missing_hooks(doc, desired):
        event = item["event"]
        if "hooks" not in doc:
            doc["hooks"] = {}
            created.append("hooks")
        if event not in doc["hooks"]:
            doc["hooks"][event] = []
            created.append(f"hooks.{event}")
        entry: dict[str, Any] = {"type": "command", "command": item["command"]}
        if item.get("timeout") is not None:
            entry["timeout"] = item["timeout"]
        group: dict[str, Any] = {}
        if item.get("matcher") is not None:
            group["matcher"] = item["matcher"]
        group["hooks"] = [entry]
        doc["hooks"][event].append(group)
        added["hooks"].append({"event": event, "command": item["command"]})
    return doc, added, created


def before_record(added: Mapping[str, Any], created: Sequence[str]) -> dict[str, str]:
    return {
        "owned": "true" if (added.get("allow") or added.get("deny") or added.get("hooks")) else "false",
        "added_allow": json.dumps(list(added.get("allow", ())), separators=(",", ":")),
        "added_deny": json.dumps(list(added.get("deny", ())), separators=(",", ":")),
        "added_hooks": json.dumps(list(added.get("hooks", ())), separators=(",", ":")),
        "created": ",".join(created),
    }


def _decode_before(before: Mapping[str, str]) -> tuple[list[str], list[str], list[str]]:
    try:
        allow = json.loads(before.get("added_allow", "[]"))
        deny = json.loads(before.get("added_deny", "[]"))
    except ValueError as exc:
        raise OperationFailed(f"receipt record is malformed: {exc}") from exc
    if not all(isinstance(x, list) and all(isinstance(i, str) for i in x) for x in (allow, deny)):
        raise OperationFailed("receipt record is malformed")
    return allow, deny, [c for c in before.get("created", "").split(",") if c]


def decode_added_hooks(before: Mapping[str, str]) -> list[dict[str, str]]:
    """The {event, command} registrations a receipt added (empty for receipts older than T-7651 S2)."""
    try:
        hooks = json.loads(before.get("added_hooks", "[]"))
    except ValueError as exc:
        raise OperationFailed(f"receipt record is malformed: {exc}") from exc
    if not isinstance(hooks, list) or not all(
        isinstance(h, dict) and isinstance(h.get("event"), str) and isinstance(h.get("command"), str) for h in hooks
    ):
        raise OperationFailed("receipt record is malformed")
    return hooks


def hooks_still_registered(doc: Mapping[str, Any] | None, before: Mapping[str, str]) -> int:
    """How many receipt-added registrations are still present (by exact event + command)."""
    count = 0
    hooks = (doc or {}).get("hooks")
    if not isinstance(hooks, Mapping):
        return 0
    for item in decode_added_hooks(before):
        for group in hooks.get(item["event"]) or []:
            if isinstance(group, Mapping) and any(
                isinstance(e, Mapping) and e.get("command") == item["command"] for e in group.get("hooks") or []
            ):
                count += 1
                break
    return count


def remove_added(doc: dict[str, Any], before: Mapping[str, str]) -> bool:
    """Remove ONLY the entries this receipt added (and a container this receipt created, once empty).
    True when the doc changed."""
    allow, deny, created = _decode_before(before)
    perms = _permissions(doc)
    changed = False
    for key, entries in (("allow", allow), ("deny", deny)):
        if perms is None:
            break
        current = doc["permissions"].get(key)
        if current is None:
            continue
        kept = [item for item in current if item not in entries]
        if len(kept) != len(current):
            doc["permissions"][key] = kept
            changed = True
        if key in created and not doc["permissions"][key]:
            del doc["permissions"][key]
            changed = True
    if perms is not None and "permissions" in created and not doc["permissions"]:
        del doc["permissions"]
        changed = True
    added_hooks = decode_added_hooks(before)
    if added_hooks:
        _registered(doc)  # shape check: refuses a malformed hooks tree
    hooks = doc.get("hooks") if added_hooks else None
    if isinstance(hooks, dict):
        for item in added_hooks:
            groups = hooks.get(item["event"])
            if not isinstance(groups, list):
                continue
            for group in list(groups):
                entries = [e for e in group["hooks"] if not (isinstance(e, dict) and e.get("command") == item["command"])]
                if len(entries) != len(group["hooks"]):
                    changed = True
                    group["hooks"] = entries
                    if not entries:
                        groups.remove(group)
            if not groups and f"hooks.{item['event']}" in created:
                del hooks[item["event"]]
        if "hooks" in created and not hooks:
            del doc["hooks"]
    return changed
