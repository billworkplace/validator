"""Provenance of the container's verdicts.

- Every /validate answer and /health carry the provenance: tool versions and
  rule-set releases from the image manifest, a hash over the rule files and a
  fingerprint over all of it.
- Replacing a rule file behind the same URL changes the rules hash and the
  fingerprint, so the plugin turns verdicts of the old rules into historic
  ones.
- A missing or partial manifest is reported as such; no version is guessed.
- The Dockerfile writes the manifest from the pinned build arguments.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from test_contract import load_app

validator = load_app("validator_app_provenance", BWP_VALIDATOR_ALLOW_UNAUTHENTICATED="1")
DOCKERFILE = Path(__file__).parents[1] / "Dockerfile"


def manifest(root: Path, **overrides: object) -> None:
    data: dict[str, object] = {
        "image": "rev-1",
        "tools": {"kosit": "1.6.2", "mustang": "2.23.1", "verapdf": "1.30.1"},
        "scenarios": {"xrechnung": {"release": "2026-01-31", "version": "3.0.2"}, "peppol_bis": {"release": "cc3186a"}},
    }
    data.update(overrides)
    (root / "manifest.json").write_text(json.dumps(data), encoding="utf-8")


def rules(root: Path, content: str = "<xsl:stylesheet/>") -> Path:
    target = root / "scenarios" / "xrechnung" / "resources" / "rules.xsl"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


class ProvenanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_complete_manifest_names_tools_rules_and_fingerprint(self) -> None:
        manifest(self.root)
        rules(self.root)

        result = validator._provenance(self.root)

        self.assertEqual("remote", result["source"])
        self.assertEqual("complete", result["manifest"])
        self.assertEqual({"kosit": "1.6.2", "mustang": "2.23.1", "verapdf": "1.30.1"}, result["tools"])
        self.assertEqual("2026-01-31", result["scenarios"]["xrechnung"]["release"])
        self.assertRegex(result["rules_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(result["fingerprint"], r"^[0-9a-f]{64}$")

    def test_a_rule_file_replaced_behind_the_same_url_changes_the_fingerprint(self) -> None:
        manifest(self.root)
        target = rules(self.root, "<old/>")
        before = validator._provenance(self.root)

        target.write_text("<new/>", encoding="utf-8")
        later = time.time() + 5
        os.utime(target, (later, later))
        after = validator._provenance(self.root)

        self.assertNotEqual(before["rules_sha256"], after["rules_sha256"])
        self.assertNotEqual(before["fingerprint"], after["fingerprint"])

    def test_a_new_image_with_the_same_rules_changes_the_fingerprint(self) -> None:
        rules(self.root)
        manifest(self.root)
        before = validator._provenance(self.root)

        manifest(self.root, tools={"kosit": "1.6.3", "mustang": "2.23.1", "verapdf": "1.30.1"})
        after = validator._provenance(self.root)

        self.assertEqual(before["rules_sha256"], after["rules_sha256"])
        self.assertNotEqual(before["fingerprint"], after["fingerprint"])

    def test_without_a_manifest_nothing_is_guessed(self) -> None:
        rules(self.root)

        result = validator._provenance(self.root)

        self.assertEqual("missing", result["manifest"])
        self.assertEqual({"kosit": "", "mustang": "", "verapdf": ""}, result["tools"])

    def test_a_partial_manifest_is_incomplete(self) -> None:
        rules(self.root)
        manifest(self.root, tools={"kosit": "1.6.2"})

        self.assertEqual("incomplete", validator._provenance(self.root)["manifest"])

    def test_health_and_validate_carry_the_provenance(self) -> None:
        client = validator.app.test_client()
        health = client.get("/health").get_json()
        self.assertIn("provenance", health)
        self.assertEqual("remote", health["provenance"]["source"])

        import io

        response = client.post(
            "/validate",
            data={"file": (io.BytesIO(b"<Invoice/>"), "invoice.xml"), "kind": "xml"},
            content_type="multipart/form-data",
        )
        payload = response.get_json()
        self.assertIn("provenance", payload)
        self.assertEqual(health["provenance"]["fingerprint"], payload["provenance"]["fingerprint"])

    def test_the_answer_matches_the_contract_fixture_the_plugin_reads(self) -> None:
        contract = json.loads((Path(__file__).parent / "fixtures" / "provenance-contract.json").read_text(encoding="utf-8"))
        manifest(self.root)
        rules(self.root)

        result = validator._provenance(self.root)

        self.assertEqual(sorted(contract["provenance"].keys()), sorted(result.keys()))
        self.assertEqual(sorted(contract["provenance"]["tools"].keys()), sorted(result["tools"].keys()))

    def test_the_dockerfile_writes_the_manifest_from_the_pinned_arguments(self) -> None:
        source = DOCKERFILE.read_text(encoding="utf-8")
        self.assertIn("/opt/validator/manifest.json", source)
        for argument in ("KOSIT_VERSION", "MUSTANG_VERSION", "VERAPDF_VERSION", "XRECHNUNG_RELEASE", "PEPPOL_BIS_RELEASE"):
            self.assertIn('"${' + argument + '}"', source, argument + " must reach the manifest")


if __name__ == "__main__":
    unittest.main()
