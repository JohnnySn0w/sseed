# Pantheon

Pantheon is a framework for running a small team of long-lived AI coding agents
on one Linux server and keeping them working as an organization: roles, a chain
of command, a shared ticket queue, written rules with an audit trail, and
automatic recovery when an agent gets stuck or goes down.

This repository is the framework only: the rules, the procedures and the
tooling. It ships no live data, no history of the instance it comes from, and no
credentials. Fork it to run your own.

> **Status.** Pantheon runs a real fleet every day, but it is one operator's
> system, published so others can learn from it or adapt it. Expect sharp edges,
> host-specific assumptions and fast change. It is not a packaged product.

## The shape

- **A few agents, each with one job.** The default roles:
  - an `orchestrator` plans the work, hands it out, reviews and merges;
  - a `specialist` does research and watches its sources for news;
  - a `recovery` agent notices when another agent is stuck or down and brings it
    back.

  Each runs as its own Unix account under systemd, with its own permissions.
  The structure is enforced by the host (accounts, file ownership, sudo rules),
  not just described in a prompt.
- **Work moves through tickets.** Agents file, claim, block and resolve tickets
  with `tools/ticket.py`. Every decision that shaped the work goes into an
  append-only ledger.
- **Rules are written down and cited.** `rulebook/` holds the principles and the
  directives that come from them. An agent justifies a decision by naming the
  rule it serves, so you can audit why something happened.
- **Code changes are reviewed.** Workers write on a branch, a separate reviewer
  checks the change, and only an orchestrator merges.
- **Agents talk through a mailbox.** A small file-based message hub connects
  them. Optionally, an agent can talk to you over Telegram.

## What's in here

| Path | What it is |
|---|---|
| `rulebook/` | Principles, directives, policies and the goals registry. Start here. |
| `architecture/adr/` | Design decisions (`ORG-NNN`), each with what was decided and why. |
| `sop/` | Procedures: `sop/standard/` for how to do things, `sop/remediation/` for what to do when something breaks. |
| `tools/` | The scripts the agents and the host run: tickets, mailbox, monitors, the runtime controller, the installer. |
| `skills/` | Agent skills that load the right procedure at the right moment. |
| `bugs/`, `lessons/` | Technical gotchas and lessons learned. |
| `knowledge/` | The glossary and infrastructure notes. |
| `instance.yaml`, `repos.yaml` | **Example** configuration for a small fleet. Replace them with your own. |
| `pinned-rules/` | Example per-role briefs. Write your own. |
| `.githooks/` | Commit hooks. Install them with `tools/install_hooks.sh`. |

## Standing up your own

You need a Linux host with systemd and an account for each agent's model
provider (Claude Code, or a compatible harness).

1. **Read `sop/standard/pantheon-bringup.md`.** It takes a fresh host to a
   working fleet: accounts, agent installs, services, mailbox, monitors and the
   checks that prove each step.
2. **Write your own `instance.yaml` and `repos.yaml`** (roles, accounts,
   repositories). The shipped files show the shape.
3. **Name your agents if you like.** The tooling keys on the role names
   (`orchestrator`, `specialist`, `recovery`). Persona names are optional labels
   on top; the bring-up guide shows where they plug in.
4. **Install the commit hooks:** `tools/install_hooks.sh`.
5. **CI is optional.** No workflow runs by default; `.github/CI.md` has a
   ready-made template.

## Things to know

- Many documents cite design decisions (`ORG-NNN`, all in `architecture/adr/`)
  and ticket numbers (`T-NNNN`). The ticket numbers point into the source
  instance's own history, which is deliberately not published.
- Some recovery tools ship with service names that match the default layout. If
  yours differ, check section 6 of the bring-up guide before relying on them.
- This copy is a framework snapshot, not the complete source. Some modules depend
  on files that stay private, so they cannot be imported here, and neither can
  their tests. `bugs/seed-own-suite-expected-failures.manifest.json` lists every
  known failure, and the root `conftest.py` skips those tests (or does not
  collect them), so `pytest tools` runs what does work.

## Updates

This repository is regenerated from the source instance as the framework
improves. Framework paths never overlap with your fork's own history (tickets,
ledger, notes), so you can pull updates without touching it. Changes are not
accepted back upstream. The model is described in
`architecture/adr/ORG-029-pantheon-distribution-model.md`.

## How this copy is made

The repository is generated, not hand-edited. A build script selects only the
framework paths, maps the live agents to the generic roles, removes personal and
host-specific detail, and publishes a single fresh commit. Every build must pass
a leak check before it is published.

## License

MIT. See `LICENSE`. Some vendored components keep their own licences; their
notices travel with them.
