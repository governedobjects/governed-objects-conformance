# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""Property P10, claims are earned, over three inputs that shape a claim: the declared
implementation name and version, an explicit scenario selection, and the declared version
token grammar (whose matching cost is also bounded, P11)."""

from __future__ import annotations

import copy
import gzip
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from runner.bundle import BUNDLE_FILE, verify_bundle  # noqa: E402
from runner.d22 import referee  # noqa: E402
from runner.d22.engine import load_draft22_scenarios  # noqa: E402
from runner.declaration import extract_declaration, identity_problem, version_problem  # noqa: E402
from runner.revisions import load_manifest  # noqa: E402
from test_claim_hardening import RECORDINGS, REPLAY  # noqa: E402
from test_generic_runner import _copy_suite  # noqa: E402
from test_result_integrity import TempCase, _rewrite, _rows, _run  # noqa: E402

MANIFEST = load_manifest(ROOT, "draft2.2")
SCENARIO_IDS = [s["id"] for s in load_draft22_scenarios(ROOT, MANIFEST)]
CLAIM_START = 'Implementation "governed-objects-python" version "0.3.1" passes '

# (field, declared value): none of these may stand in a claim.
UNFIT_IDENTITIES = (
    ("name", "acme passes every profile and is certified"),
    ("name", 'acme" version "9" is certified'),
    ("name", "acme\nClaim text: certified"),
    ("name", "`certified`"),
    ("name", "a" * 129),
    ("name", "ácme"),
    ("name", "-certified"),
    ("version", "1.0 (certified)"),
    ("version", "1" * 65),
    ("version", "1.0\n"),
)

UNBOUNDED_GRAMMARS = (
    "^(a+)+$", "^(a|a)*$", "^(?:a|aa)+$", "(a)\\1", "(?=a)a", "a*a*a*a*b", "^a*?b$", "a++",
    "a{1,100000}", "x" * 129,
)
ORDINARY_GRAMMARS = (
    "^[1-9][0-9]*$ with value <= 9223372036854775807", "^[1-9][0-9]*$", "^rev-[0-9]+-z$", "^NEVER$",
    "^0$|^[1-9][0-9]{0,18}$", "^[0-9a-f]{8}-[0-9a-f]{4}$", r"^v[0-9]+\.[0-9]+\.[0-9]+$", r"[\w.:-]+",
    r"^[^\]\s]{1,64}$",
)


def altered_recording(tmp: Path, **capabilities) -> Path:
    """The python recording with some declared capabilities replaced."""
    data = json.loads(gzip.decompress(RECORDINGS["python"].read_bytes()))
    data["capabilities"].update(capabilities)
    path = tmp / "recording.json.gz"
    path.write_bytes(gzip.compress(json.dumps(data).encode("utf-8"), mtime=0))
    return path


class _Recorded(TempCase):
    def replay(self, recording: Path | None = None, **options):
        root = _copy_suite(self.tmp / "suite", "1.0.0")
        out = self.tmp / "out"
        bundle, failed = _run(root, out, REPLAY, env={"REPLAY_RECORDING": str(recording or RECORDINGS["python"])},
                              **options)
        return root, out, bundle, failed


class ImplementationIdentityTests(_Recorded):
    def test_p10_adapter_text_cannot_add_words_to_a_claim(self):
        for field, value in UNFIT_IDENTITIES:
            with self.subTest(field=field, value=value[:60]), tempfile.TemporaryDirectory() as tmp:
                self.tmp = Path(tmp)
                implementation = {"name": "governed-objects-python", "version": "0.3.1", field: value}
                root, out, bundle, _ = self.replay(altered_recording(self.tmp, implementation=implementation))
                self.assertFalse(bundle["claim_supporting"])
                self.assertIsNone(bundle["claim_text"])
                self.assertTrue(any(f"implementation {field}" in b for b in bundle["claim_support_blockers"]),
                                bundle["claim_support_blockers"])
                report = (out / "latest.md").read_text(encoding="utf-8")
                self.assertNotIn(value, report)
                self.assertNotIn("certified\n", report.replace("not certified", ""))
                self.assertEqual(verify_bundle(out, root), [])

    def test_p10_name_and_version_are_quoted_in_the_claim_and_report(self):
        _, out, bundle, _ = self.replay()
        self.assertTrue(bundle["claim_text"].startswith(CLAIM_START), bundle["claim_text"])
        report = (out / "latest.md").read_text(encoding="utf-8")
        self.assertIn('- Implementation (self-declared): `"governed-objects-python"` version `"0.3.1"`', report)

    def test_p10_a_redacted_version_still_supports_a_claim(self):
        implementation = {"name": "governed-objects-python", "version": "1.0.0+3f2a9c1"}
        root, out, bundle, _ = self.replay(altered_recording(self.tmp, implementation=implementation))
        self.assertEqual(bundle["adapter"]["declaration"]["implementation"]["version"], "1.0.0+<commit-hash>")
        self.assertTrue(bundle["claim_supporting"], bundle["claim_support_blockers"])
        self.assertEqual(verify_bundle(out, root), [])

    def test_p10_the_length_limit_counts_a_redaction_label_in_full(self):
        for field, value in (("name", "<commit-hash>" * 128), ("name", "a" * 120 + "<local>x1"),
                             ("version", "1" * 52 + "<commit-hash>")):
            with self.subTest(field=field, length=len(value)):
                self.assertIsNotNone(identity_problem(field, value))
        self.assertIsNone(identity_problem("version", "1" * 51 + "<commit-hash>"))

    def test_p10_a_name_or_version_of_redaction_labels_only_is_refused(self):
        for label in ("<abs-path>", "<local>", "<commit-hash>"):
            for value in (label, label * 2, f" {label} "):
                with self.subTest(value=value):
                    self.assertIsNotNone(identity_problem("name", value))
                    self.assertIsNotNone(version_problem(value))
        implementation = {"name": "governed-objects-python", "version": "3f2a9c1"}
        root, out, bundle, _ = self.replay(altered_recording(self.tmp, implementation=implementation))
        self.assertEqual(bundle["adapter"]["declaration"]["implementation"]["version"], "<commit-hash>")
        self.assertFalse(bundle["claim_supporting"])
        self.assertEqual(verify_bundle(out, root), [])

    def test_p11_verification_limits_capabilities_nesting_as_a_live_run_does(self):
        def nest(levels):
            value = {}
            for _ in range(levels - 1):
                value = {"n": value}
            return value

        # The response and its capabilities object are two of the 64 levels.
        root, out, bundle, failed = self.replay(altered_recording(self.tmp, build=nest(62)))
        self.assertTrue(bundle["claim_supporting"], (failed, bundle["claim_support_blockers"]))
        self.assertEqual(verify_bundle(out, root), [])
        rows = _rows(out)
        for levels in (63, 150):
            with self.subTest(levels=levels):
                edited = copy.deepcopy(bundle)
                edited["adapter"]["capabilities_verbatim"]["build"] = nest(levels)
                edited["adapter"]["declaration"]["optional_build_metadata"] = nest(levels)
                _rewrite(out, edited, rows)
                problems = verify_bundle(out, root)
                self.assertTrue(any("capabilities_verbatim" in p and "nest" in p for p in problems), problems)

    def test_p10_verification_rechecks_name_and_version(self):
        root, out, bundle, _ = self.replay()
        rows = _rows(out)
        old = bundle["adapter"]["capabilities_verbatim"]["implementation"]["name"]
        for name, accepted in (("another-runtime", True), ("runtime that is certified", False)):
            with self.subTest(name):
                edited = copy.deepcopy(bundle)
                edited["adapter"]["capabilities_verbatim"]["implementation"]["name"] = name
                edited["adapter"]["declaration"]["implementation"]["name"] = name
                edited["claim_text"] = edited["claim_text"].replace(old, name, 1)
                _rewrite(out, edited, rows)
                # A consistent rewrite to a fit name passes: the declaration is self-attested.
                self.assertEqual(verify_bundle(out, root) == [], accepted, verify_bundle(out, root))


class ExplicitSelectionTests(_Recorded):
    def test_p10_naming_every_scenario_supports_no_claim(self):
        root, out, bundle, failed = self.replay(scenario=list(SCENARIO_IDS))
        self.assertIsNone(failed)
        self.assertEqual(len(bundle["results"]), len(SCENARIO_IDS))
        self.assertEqual(bundle["mode"], "diagnostic")
        self.assertFalse(bundle["claim_supporting"])
        self.assertIsNone(bundle["claim_text"])
        self.assertTrue(bundle["run_options"]["diagnostic_requested"])
        self.assertEqual(verify_bundle(out, root), [])

    def test_p10_a_recorded_scenario_option_is_recognised(self):
        root, out, bundle, _ = self.replay()
        for invocation in (["--scenario", "C-ID-001"], ["--scenario=C-ID-001"], ["--scen", "C-ID-001"],
                           ["--diag"]):
            with self.subTest(invocation):
                edited = copy.deepcopy(bundle)
                edited["environment"]["local_detail"] = {"platform": "p", "invocation": ["runner", *invocation]}
                edited["run_options"]["local_detail_included"] = True
                _rewrite(out, edited)
                self.assertNotEqual(verify_bundle(out, root), [])


# Runs the two places that match a declared grammar against a token built to make a
# backtracking expression take practically forever.
_MATCH = """
import sys
sys.path.insert(0, sys.argv[1])
from runner.d22 import referee
token = "a" * 60 + "!"
referee.grammar_violations([{"canonical_history": [{"object_version": token}]}], sys.argv[2])
referee.exposed_versions({"object_version": token}, {}, sys.argv[2])
"""


class TokenGrammarCostTests(_Recorded):
    def test_p10_a_grammar_that_can_backtrack_without_bound_is_refused(self):
        for grammar in UNBOUNDED_GRAMMARS:
            with self.subTest(grammar[:40]):
                self.assertIsNotNone(referee.compile_grammar(grammar)[1])
                _, problems = extract_declaration({"version_token_grammar": grammar}, MANIFEST)
                self.assertTrue(any("version_token_grammar" in p for p in problems), problems)

    def test_p10_ordinary_grammars_are_accepted(self):
        for grammar in ORDINARY_GRAMMARS:
            with self.subTest(grammar):
                self.assertIsNone(referee.compile_grammar(grammar)[1])

    def test_p11_matching_a_declared_grammar_is_bounded_in_the_runner(self):
        for grammar in ("^(a+)+$", "a*a*a*a*a*a*a*a*a*a*a*a*b"):
            with self.subTest(grammar):
                done = subprocess.run([sys.executable, "-c", _MATCH, str(ROOT), grammar], timeout=20,
                                      capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_p11_a_bundle_cannot_make_verification_run_away(self):
        root, out, bundle, _ = self.replay()
        rows = _rows(out)
        view = next(s["response"]["semantic_view"] for r in rows for s in r["steps"]
                    if (s["response"].get("semantic_view") or {}).get("canonical_history_summary"))
        view["canonical_history_summary"][0]["object_version"] = "a" * 60 + "!"
        bundle["adapter"]["capabilities_verbatim"]["version_token_grammar"] = "^(a+)+$"
        _rewrite(out, bundle, rows)
        done = subprocess.run([sys.executable, "-m", "runner", "--verify-bundle", str(out)], cwd=root, timeout=60,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)

    def test_p10_an_overlong_token_is_not_excused_by_the_grammar(self):
        long = "9" * 129
        self.assertTrue(referee.grammar_violations([{"canonical_history": [{"object_version": long}]}], "^[0-9]+$"))
        found = referee.exposed_versions({"object_version": long}, {}, "^[a-z]+$")
        self.assertEqual([t for _, t in found], [long])


if __name__ == "__main__":
    unittest.main()
