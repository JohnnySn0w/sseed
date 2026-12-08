---
symptom: "Swapping yaml.SafeLoader for yaml.CSafeLoader (libyaml) to speed up parsing changes which documents are accepted, sometimes the parsed VALUE, and what happens at deep nesting"
fix: "Don't put CSafeLoader where the parse result is trusted (digests, pins, registry validation). Keep pure-Python SafeLoader. An eligibility-pre-screen design was built and closed unmerged (T-6914/T-7722, Recovery D15): the divergence boundary could not be characterised"
domain: "pyyaml / libyaml / germinate registry loader"
---
## Symptom

PyYAML's `CSafeLoader` is `CParser + SafeConstructor + Resolver`. It shares constructors and the resolver with `SafeLoader`, but its scanner, parser and composer are libyaml's. Found while trying to speed up `tools/germinate/registry/load.py`, the ORG-080 contract-digest parser and a gated_merge PIN_TRUST_BASE file (T-6914, then T-7722). On PyYAML 6.0.1 with libyaml, four KINDS of divergence turned up, each found only by a probe the previous proof hadn't built:

1. **Grammar: C accepts, Python rejects.**
   - a TAB after `:`, in a flow sequence, or before a comment (`a:\t1`);
   - `?` inside a plain scalar in flow context (`{a?b: c}`, `[a?b]`, `[a ? b]`);
   - a block-scalar header with `#` glued on (`k: |# c`, `k: >#c`, `k: |-# c`, `k: |2# c`).
2. **Grammar: Python accepts, C rejects.**
   - a mid-stream U+FEFF;
   - an escaped lone surrogate `"\ud800"`;
   - a flow entry ending in `:` or `,` (`[a, b:]`, `{a:}`, `{a:,b}`).
3. **Value: both accept, results differ.** A bare `!` tag on an empty scalar gives Python `None` and C `''` (`!`, `a: !`, `- !`, `a: &x !`).
4. **Resource limit: C succeeds where Python raises RecursionError.** Deep nesting such as `"k: " + "["*493 + "]"*493` or `"- "*492 + "x"`. Python's composer recurses, so the cut-off depends on the caller's stack depth; libyaml's doesn't recurse.

Also: event marks differ on some empty-node inputs (`k:` with no trailing newline, `{ k: }`), and error text differs (ReaderError wording, mark suffixes). Otherwise, wherever both accepted, values matched across ~45 probes, a 21,408-case all-pairs punctuation grid and a 4000-case seeded fuzz.

## Fix

Keep pure-Python `SafeLoader` (here, `load.py`'s strict loader) wherever the result is trusted. CSafeLoader is fine for untrusted-result, read-only tooling where these differences don't matter.

**What was tried and closed (Recovery D15, 2026-12-05).** The design, written by mason, is unmerged reference code on branch `agent/T-7722` at 2f6428d852 (PR #2585, closed):
- **Opt-in, in-repo only.** An opt-in `fast=True` used only by in-repo default-tree readers.
- **Eligibility.** A character allowlist: LF; printable ASCII minus backslash, `?` and `!`; U+00A1-U+D7FF minus LS/PS; U+E000-U+FFFD minus U+FEFF. Plus exclusions: a line starting with `%`, and `[|>][-+0-9]*#`.
- **Python authority.** Any C exception re-parses with Python.
- **Standing proof in CI.** Every tracked YAML at test time, a seeded all-pairs grid, a seeded fuzz, named tests per exclusion, structural parity of the loader tables, digest identity. Forcing eligibility to always true failed 46 tests, so the proof had teeth.
- **Gain.** About 9-11x per parse (registry/systems.yaml 0.180s to 0.020s; repin --check 5.0s to 3.3s).

**Why it closed.** Each proof was blind to the next KIND of divergence: grammar accept-sets, then a value difference, then a resource limit. A second parser in the trust base needs a characterised boundary, and we didn't have one. The suspected next blind spots were very long scalars or keys, flow-in-block depth, and behaviour past the 1024-character simple-key limit (pinned, but never measured beyond it).

**Starting point if PIN_TIMEOUT ever forces a revisit.**
- Close family 4 structurally: after a C success, walk the result iteratively; if nesting exceeds a conservative bound (e.g. 64), discard it and re-parse with Python.
- Gate an operator `--repo-root` as well as `--registry` (gated_merge passes the merged tree as `--repo-root`).
- Replace the single-line `fast=` opt-in guard regex with an AST walk.
- Note the fuzz corpus is per-tree, so record the head sha with the seed.
- Before any merge, probe long scalars/keys and mixed flow/block depth.

## Verification

```
python3 -I -c 'import yaml,sys
def r(L,s):
    try: return repr(yaml.load(s,Loader=L))[:40]
    except BaseException as e: return type(e).__name__
for s in ["{a?b: c}","a: !","k: |# c\n  x\n","a:\t1","a: 1\n\ufeffb: 2","[a, b:]","k: "+"["*800+"]"*800+"\n"]: print(repr(s)[:30],"py=",r(yaml.SafeLoader,s),"C=",r(yaml.CSafeLoader,s))'
```

Observed 2026-12-05 (PyYAML 6.0.1, libyaml):
- `{a?b: c}`: py ParserError, C accepts.
- `a: !`: py `{'a': None}`, C `{'a': ''}`.
- `k: |# c`: py ScannerError, C accepts.
- `a:\t1`: py ScannerError, C `{'a': 1}`.
- mid-stream BOM: py accepts, C ParserError.
- `[a, b:]`: py accepts, C ScannerError.
- 800-deep flow sequence: py RecursionError, C accepts. From a bare top-level call the cut-off is about 500-600 levels; inside a deeper caller stack (the T-7722 review probe) it was hit at ~493.

Retire when a re-run shows these agree. Refs: T-6914, T-7722 (both closed), ORG-080.
