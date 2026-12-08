"""T-6792: declared proxy_ref per installer credential ref (schema, validator, ref_map, advisory catalog check).

Fixtures only. Nothing here opens a credential or names a secret value."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import yaml

from tools import persona_installer_proxy_refs as pr
from tools import test_persona_installer as _t
from tools.persona_installer import Manifest, ManifestError

REPO = Path(__file__).resolve().parent.parent
CATALOG = REPO / "tools" / "credential_proxy.credentials.t2870.json"


def _ref(ref_id="github/recovery", **extra):
    item = {
        "id": ref_id,
        "kind": "bearer-token",
        "provider": "broker",
        "owner": "agent-recovery",
        "scope": ["repo:read"],
        "rotation": {"strategy": "replace", "revoke": "remove old grant"},
    }
    item.update(extra)
    return item


class ParserTests(unittest.TestCase):
    def binding(self, refs):
        raw = _t._manifest_dict()
        raw["roles"]["recovery"]["credential_refs"] = refs
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "instance.yaml"
            path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
            return Manifest.load(path).binding("recovery")

    def test_absent_proxy_ref_parses_as_before(self) -> None:
        b = self.binding([_ref()])
        self.assertIsNone(b.credential_refs[0].proxy_ref)

    def test_valid_proxy_ref_is_carried(self) -> None:
        b = self.binding([_ref(proxy_ref="cred:github/engineer")])
        self.assertEqual(b.credential_refs[0].proxy_ref, "cred:github/engineer")

    def test_malformed_proxy_ref_is_rejected(self) -> None:
        for bad in ("github/engineer", "CRED:github/engineer", "cred:Github/x", "tmpl:github/engineer",
                    "cred:github", "cred:a/b/c", "", 7, ["cred:a/b"], None):
            with self.subTest(bad=bad):
                with self.assertRaises(ManifestError):
                    self.binding([_ref(proxy_ref=bad)])

    def test_duplicate_proxy_ref_is_rejected(self) -> None:
        with self.assertRaises(ManifestError):
            self.binding([_ref("a/one", proxy_ref="cred:svc/one"), _ref("a/two", proxy_ref="cred:svc/one")])


class HelperTests(unittest.TestCase):
    def test_ref_map_only_declared(self) -> None:
        b = ParserTests().binding([_ref("a/one", proxy_ref="cred:svc/one"), _ref("a/two")])
        self.assertEqual(pr.credential_ref_map(b.credential_refs), {"a/one": "cred:svc/one"})

    def test_catalog_keys_are_names_only(self) -> None:
        keys = pr.catalog_keys(CATALOG)
        self.assertIn("cred:github/engineer", keys)
        self.assertTrue(all(isinstance(k, str) and k.startswith("cred:") for k in keys))

    def test_catalog_keys_rejects_wrong_schema(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.json"
            p.write_text(json.dumps({"schema": "other/v1", "credentials": {}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                pr.catalog_keys(p)

    def test_unknown_proxy_refs_is_advisory_report(self) -> None:
        b = ParserTests().binding(
            [_ref("a/one", proxy_ref="cred:github/engineer"), _ref("a/two", proxy_ref="cred:nope/missing"), _ref("a/3")]
        )
        out = pr.unknown_proxy_refs(b.credential_refs, pr.catalog_keys(CATALOG))
        self.assertEqual(out, (("a/two", "cred:nope/missing"),))


if __name__ == "__main__":
    unittest.main()
