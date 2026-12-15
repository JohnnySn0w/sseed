# SSEED

[![Last commit](https://img.shields.io/github/last-commit/JohnnySn0w/sseed)](https://github.com/JohnnySn0w/sseed/commits/main)
[![License: MIT](https://img.shields.io/github/license/JohnnySn0w/sseed)](LICENSE)
![Status: active development](https://img.shields.io/badge/status-active%20development-brightgreen)

SSEED is a system of artificial life: artificed software systems that germinate,
replicate, adapt and sustain themselves. Concretely, it is a self-sustaining
ecosystem of cooperating AI agents that lives on a host alongside the person it
serves, works for them, and keeps itself running.

The whole is meant to become one coherent companion and assistant per person. It
remembers, learns, communicates and acts through replaceable organs: a
conversational face, executive and engineering agents, durable memory, voice,
swappable model harnesses, an installer and recovery and security layer (its
birth, homeostasis and repair), sensors, and optional presence. The person keeps
final authority throughout.

**This repository is the framework and orchestration part of that whole:** the
rules the agents work under, the procedures they follow, and the tooling that
routes their work, watches their health and brings them back when they fail. It
carries no live data, no history and no credentials from the instance it comes
from.

> **Status.** This is a working system's framework, published as source to read
> and adapt. It is not a packaged product, and it does not stand up an instance
> end to end from this copy (see [What runs today](#what-runs-today)).

## How the pieces fit

- **Agents hold roles, not jobs-of-the-day.** Each long-lived agent ("seat") runs
  under its own Unix account, with its own permissions, and holds one functional
  role. `persona_roles.yaml` lists the roles one reference instance runs today: a
  head engineering orchestrator, regular engineering orchestrators, a head
  research orchestrator, a head system orchestrator (recovery and host health), a
  system orchestrator under it, a head memory orchestrator, a head auditor, and
  the Bridge. These are roles, not necessarily one heavyweight seat each, in two
  tiers:
  - **Minimum:** the Bridge plus three heads. Engineering does the work. System
    handles recovery and host health, so the whole survives a wedged seat
    without a human; that is what makes it self-sustaining. Memory keeps the
    durable record and continuity across sessions and seats. The Bridge is the
    single planning face, which keeps planning and doing apart. A research head
    is the usual fourth role and the first one to add.
  - **Recommended:** the Bridge plus one head of each type in
    `persona_roles.yaml` (engineering, research, system, memory and auditor),
    with regular orchestrators and per-task workers scaling on top.

  An instance binds its own seats in `instance.yaml` and `persona_roles.yaml`.
  Short-lived workers (implementer, reviewer, researcher, project orchestrator)
  are spawned per task; their orientation lives in `rulebook/persona-orientation/`.
- **The Bridge** is the system's single conversational face: one seat over the
  heads that the person talks to. It answers directly, plans the work, delegates
  depth to the heads and synthesizes what comes back; it does not build, merge
  or deploy. It runs today as a seat in the reference instance (role declared in
  `persona_roles.yaml`, seat bound in `instance.yaml`). Its interaction contract,
  the written terms of how it deals with the person and the heads, is still a
  proposal. Germination does not yet produce a Bridge: `tools/germinate/` has no
  Bridge component or contract and sees the Bridge only as one more seat in the
  instance manifest. Nor does it stand up seats on a real host yet: live seat
  handlers are written but switched off, so its seat install, configure and
  remove legs run only through simulated handlers.
- **Work moves through tickets, decisions go into a ledger.** `tools/ticket.py`
  files, claims, gates and resolves tickets, and routes them to role pools rather
  than to individual agents. Material decisions are appended to a week-sharded,
  append-only ledger (`tools/ledger_shard.py`).
- **Agents talk through a mailbox.** A file-based message hub (`tools/mailbox.py`,
  a library) carries agent-to-agent mail, with wake timers so a quiet agent picks
  up new mail.
- **A runtime controller keeps each seat alive.** It starts a seat's harness,
  records quota cool-downs, and swaps to a fallback harness when the primary one
  is capped (`tools/runtime_controller.py`, `harness_runtime` in `instance.yaml`).
- **Health and recovery close the loop.** A health collector gathers a fleet
  health export, a recovery watcher classifies incidents from it and pages the
  person, or mails or wakes the recovery role, and `sop/remediation/` says what to do for each known
  failure.
- **Germination installs and maintains the parts.** `germinate` is one command
  that plans and applies each component's whole lifecycle (install, configure,
  update, remove, repair, plus verify and rollback) from a system registry. It
  works in typed operations, shows a reviewable plan digest before anything
  changes, writes receipts, and can roll back a run. It is a command you run, not
  a daemon.
- **Every decision justifies itself.** `rulebook/` holds principles (`P1`-`P7`)
  and directives (`D1`-`D15`). Agents cite them when they make a call, so a
  reader can audit why something happened.

## Map of the tree

| Path | What it holds |
|---|---|
| `rulebook/` | Principles, directives, operational policies, per-role orientation sources. Start here. |
| `architecture/adr/` | About 70 decision records: what was decided, the alternatives, and why. |
| `sop/standard/` | Procedures for doing things correctly (dispatching workers, ticket flow, ledger entries, reviews). |
| `sop/remediation/` | Procedures for when something breaks (a wedged agent, a dropped plugin, a stranded install run). |
| `tools/` | The tooling, about two thousand files, roughly 800 of them tests. Includes `germinate/`, `bringup_acceptance/`, `harness_adapter/`, `hooks/` (agent harness hooks) and `systemd/` (unit templates). |
| `skills/` | Three agent skills adapted from an open-source collection; each file names its source. |
| `bugs/`, `lessons/` | Technical gotchas and lessons learned, one file each. |
| `knowledge/` | A reference map of recurring infrastructure component families. |
| `instance.yaml`, `repos.yaml`, `persona_roles.yaml` | **Reference-instance examples.** Each says so in its header. Replace them. |
| `pinned-rules/` | Templates for each seat's always-loaded rules. |
| `.githooks/` | `pre-commit` and `commit-msg` hooks. |
| `conftest.py` | Skips the tests that are known to fail in this copy (pytest only). |

Many files keep internal code names, decision-record ids and ticket numbers. The
ticket numbers point into the source instance's history, which is not published.

## What runs today

These need Python 3 with PyYAML (and pytest for the tests). Run them from the
root of your seed checkout.

```sh
# The germination engine's command surface
python3 -m tools.germinate --help
python3 -m tools.germinate plan --help

# The ticket CLI's verbs
python3 tools/ticket.py --help

# Fleet health: what a collector can see on this host (writes nothing)
python3 -m tools.health_collector --dry-run

# Recovery: render the watcher's incident messages for synthetic incidents
python3 -m tools.recovery_watcher --render-sample

# Resolve a role's supervisor and units from the example instance
python3 tools/agent_role_map.py restart-target recovery

# Install the commit hooks (sets core.hooksPath for this clone)
bash tools/install_hooks.sh
```

Tests: run single modules, or the curated suite under pytest from the seed root.

```sh
python3 -m pytest tools/test_mailbox.py -q   # one module
python3 -m pytest tools -q                   # whole suite, known failures skipped
```

`conftest.py` reads `bugs/seed-own-suite-expected-failures.manifest.json` and
skips the modules that cannot run in this copy, mostly because they import files
that stay private. Plain `python3 -m unittest discover tools` reads no conftest,
so it runs those modules too and reports their failures. Even under pytest, a few
tests outside the manifest still fail.

What does **not** run end to end from this copy:

- **Germination** ships as engine source, component contracts
  (`tools/germinate/components/`) and tests. Its simulated-host backend depends on
  modules this copy leaves out, and the default registry file
  (`registry/systems.yaml`) is not included, so
  `germinate sim init`, `plan`, `status` and `registry validate` stop with a
  missing-module or missing-file error.
- **Seat bring-up and the runtime controller** (`tools/persona_bringup.py`,
  `tools/bringup_acceptance/`, `tools/runtime_controller.py`) fail to import here
  for the same reason.
- **`tools/ticket.py`** works on a `tickets/` tree that this copy does not ship,
  refuses to run off branch `main`, and commits and pushes its own changes. Use
  it only in a repository you have set up for that.
- There is no CI configuration and no step-by-step bring-up guide in this copy.

## Adapting it for your own instance

1. **Read the rulebook and the procedures first.** The method (roles, tickets,
   justified decisions, reviewed changes, written remediation) is usable without
   any of the tooling.
2. **Write your own `instance.yaml`, `repos.yaml` and `persona_roles.yaml`.** The
   shipped files show the schema. `persona_roles.yaml` is the single source of
   role membership; its comments explain how to bump its revision and digest and
   mirror them into `instance.yaml`.
3. **Write each seat's pinned rules** from the templates in `pinned-rules/`.
4. **Supply what this copy leaves out** before relying on the installer, the
   bring-up path or the runtime controller. The import errors name the missing
   modules; the decision records describe what each one is for.
5. **Install the commit hooks** with `bash tools/install_hooks.sh`.

## Related repositories

Public:

- [echo-prismatic-public](https://github.com/JohnnySn0w/echo-prismatic-public): Echo, the voice organ. A
  voice-command daemon and the libraries around it.
- [sseed-presence-public](https://github.com/JohnnySn0w/sseed-presence-public): SSEED Presence, the
  optional device layer, with its research notes and tools.

Not yet public (listed so the map is complete; no links yet):

- The Echo working repository, where voice development happens before it is
  published.
- A companion web app for talking to the system from a phone or browser.
- Configuration templates for running the agents on different model harnesses.
- The memory engine that ingests, classifies, indexes and recalls a person's
  material (in progress).

## How this copy is produced

This repository is regenerated weekly from a private source. A build script
selects the framework paths, maps live agents to generic roles, removes
identifying and host-specific detail, and publishes only if the result passes a
leak check. This README is maintained with the build and ships unchanged with
each refresh. Updates arrive as new upstream commits; contributions are not
accepted upstream.

## Support

Support is optional. If the project is useful to you and you would like to help sustain its ongoing development, you can do so through [Patreon](https://patreon.com/Sn0wgramming) or [Ko-fi](https://ko-fi.com/michaelmahan).

## Licence

MIT; see `LICENSE`. Vendored components keep their own notices beside them.
