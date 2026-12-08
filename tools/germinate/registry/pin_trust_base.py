"""The oracle code trust base, as data (T-6837).

PIN_TRUST_BASE lists every file the pin-merge oracle runs: tools/gated_merge.py plus every module
`python3 -m tools.germinate registry repin --check` and `registry verify-pin-merge` load. It is read by
tools/gated_merge.py (re-exported there under the same name) and by tools/germinate/registry/pin_merge.py.

This module MUST stay import-free: germinate's registry code is in the seat_child import closure, and
importing gated_merge from there would drag the whole host-side alert/ORG-076 surface into every seat.
"""

PIN_TRUST_BASE = (
    "tools/__init__.py", "tools/_frontmatter_block.py", "tools/_git_utils.py",
    "tools/_md_table.py", "tools/_security_gate.py", "tools/adr_reeval_walk.py",
    "tools/agent_role_map.py", "tools/decision_lines.py", "tools/frontmatter_registry.py",
    "tools/gated_merge.py", "tools/germinate/__init__.py", "tools/germinate/__main__.py",
    "tools/germinate/cli.py", "tools/germinate/engine/__init__.py",
    "tools/germinate/engine/cli.py", "tools/germinate/engine/contract.py",
    "tools/germinate/engine/handlers_digest.py", "tools/germinate/engine/ids.py",
    "tools/germinate/engine/planner_digest.py",
    "tools/germinate/engine/invariant_digest.py", "tools/germinate/op_registry.py",
    "tools/germinate/health1_root_contract.py",
    "tools/germinate/planner_sandbox/__init__.py",
    "tools/germinate/planner_sandbox/wal/__init__.py",
    "tools/germinate/planner_sandbox/wal/artifacts.py",
    "tools/germinate/planner_sandbox/wal/authority.py",
    "tools/germinate/planner_sandbox/wal/store.py", "tools/germinate/registry/__init__.py",
    "tools/germinate/registry/adr_link.py", "tools/germinate/registry/cli.py",
    "tools/germinate/registry/contract_digest.py", "tools/germinate/registry/load.py",
    "tools/germinate/registry/pin_grammar.py", "tools/germinate/registry/pin_merge.py",
    "tools/germinate/registry/pin_merge_git.py", "tools/germinate/registry/pin_positions.py",
    "tools/germinate/registry/pin_trust_base.py",
    "tools/germinate/registry/render.py", "tools/germinate/registry/repin.py",
    "tools/germinate/registry/schema.py", "tools/germinate/registry/validate.py",
    "tools/grand_project_program.py", "tools/hermes_diff_scan.py",
    "tools/host_control/__init__.py", "tools/host_control/contracts.py",
    "tools/host_control/envelope.py", "tools/persona_installer_contracts.py",
    "tools/priority_list_parse.py", "tools/provision_repos.py", "tools/remote_resolve.py",
    "tools/ticket.py",
)
