# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""Self-tests for what an adapter's declarations and behaviour may not do to a result: a
declared token may exempt nothing but itself, dictionary keys are content, a declared token
grammar must fit the observed tokens, ``--verify-bundle`` rejects further edits, and an
adapter may not change under a run."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from runner.adapter_client import PROTOCOL_ERROR  # noqa: E402
from runner.bundle import BUNDLE_FILE, TRANSCRIPT_FILE, verify_bundle  # noqa: E402
from runner.d22 import referee  # noqa: E402
from runner.declaration import extract_declaration  # noqa: E402
from runner.revisions import load_manifest  # noqa: E402
from test_generic_runner import CONCRETE_VERSION, FAKE, _copy_suite  # noqa: E402
from test_result_integrity import HOSTILE, TempCase, _hostile, _rewrite, _rows, _run  # noqa: E402

CAPS = {
    "implementation": {"name": "n", "version": "1.0.0"},
    "spec_version": "v0alpha1",
    "spec_revision": "draft2.2",
    "core_claimed": True,
    "profiles_claimed": [],
}


def _problems(**extra) -> list[str]:
    return extract_declaration({**CAPS, **extra}, load_manifest(ROOT, "draft2.2"))[1]


class NeverIssuedTokenTests(TempCase):
    def test_only_a_scalar_token_is_a_valid_declaration(self):
        for bad in ([1, "a"], {"a": 1}, "", True, 1.5, None):
            with self.subTest(repr(bad)):
                self.assertTrue(any("never_issued_version_token" in p for p in _problems(never_issued_version_token=bad)))
        for good in (900000001, "rev-9-z"):
            with self.subTest(repr(good)):
                self.assertEqual(_problems(never_issued_version_token=good), [])

    def _assert_fails(self, mode: str, scenario=None):
        root = _copy_suite(self.tmp / "suite", "1.0.0")
        out = self.tmp / "out"
        bundle, _ = _run(root, out, HOSTILE, env={"HOSTILE_MODE": mode}, scenario=scenario)
        result = bundle["results"]["D22-CS2-UPDATE"]
        self.assertEqual(result["status"], "FAIL", result)
        self.assertTrue(any("never_issued_version_token" in f for f in result["must_failures"]), result["must_failures"])
        self.assertFalse(bundle["claim_supporting"])
        self.assertEqual(verify_bundle(out, root), [])

    def test_a_list_exempts_nothing(self):
        # A full run stops at the declaration, so this runs the scenario by itself.
        self._assert_fails("never-issued-is-list", scenario=["D22-CS2-UPDATE"])

    def test_a_protected_string_is_not_a_never_issued_token(self):
        self._assert_fails("never-issued-is-secret")

    def test_a_token_wrapping_a_protected_string_is_refused(self):
        self._assert_fails("never-issued-wraps-secret")


class EchoedValueTests(TempCase):
    """A value the runner took from the adapter and sent back exempts only itself."""

    PROTECTED = {"tokens": {2, 4, "rev-active-4", "cs2-secret-p2"}, "strings": {"cs2-secret-p2", "active"},
                 "history": {2, 4, "rev-active-4"}}

    def _leaks(self, result, echoed):
        return referee.find_disclosures(result, self.PROTECTED, {"request": {}, "echoed": [echoed]})

    def test_a_container_exempts_nothing(self):
        self.assertTrue(self._leaks({"v": 4, "s": "cs2-secret-p2"}, [4, "cs2-secret-p2"]))
        self.assertTrue(self._leaks({"v": 4}, {"a": 4}))

    def test_a_protected_string_outside_history_is_not_exempt(self):
        self.assertTrue(self._leaks({"note": "cs2-secret-p2"}, "cs2-secret-p2"))

    def test_an_echo_exempts_only_itself(self):
        for echoed, result in (("0004", {"v": 4}), ("note 4", {"v": "note 4"}), ("is active", {"v": "is active"})):
            with self.subTest(echoed):
                self.assertTrue(self._leaks(result, echoed))

    def test_a_real_or_harmless_token_is_exempt(self):
        for echoed, result in ((4, {"expected": 4, "text": "expected version 4", "as_text": "4"}),
                               ("rev-active-4", {"expected": "rev-active-4"}),
                               (999, {"expected": 999})):
            with self.subTest(echoed):
                self.assertEqual(self._leaks(result, echoed), [])

    def test_invariance_does_not_mask_an_unusable_echo(self):
        for echoed in ("cs2-secret-p2", ["cs2-secret-p2"]):
            with self.subTest(echoed):
                supplied = {"request": {}, "echoed": [echoed]}
                left = referee.normalize_for_invariance({"x": "cs2-secret-p2"}, supplied, self.PROTECTED)
                right = referee.normalize_for_invariance({"x": None}, {"request": {}}, self.PROTECTED)
                self.assertIsNotNone(referee.first_difference(left, right))

    def _assert_disclosure_failure(self, mode: str):
        root, out, bundle, _ = _hostile(self.tmp, mode)
        result = bundle["results"]["D22-CS2-UPDATE"]
        self.assertTrue(any(f.startswith("[AUTH-DISCLOSE-001]") and "protected information disclosed" in f
                            for f in result["must_failures"]), result)
        self.assertFalse(bundle["claim_supporting"])
        self.assertEqual(verify_bundle(out, root), [])

    def test_a_run_leaking_behind_an_echoed_list_fails(self):
        self._assert_disclosure_failure("echoed-version-is-list")

    def test_a_run_leaking_behind_an_echoed_string_fails(self):
        self._assert_disclosure_failure("echoed-version-is-secret")


class MaskingTests(unittest.TestCase):
    UUID = "00000000-0000-0000-0000-000000000004"
    OTHER = "00000000-0000-0000-0000-000000000001"
    TIME = "2026-01-02T00:00:00Z"
    PROTECTED = {"tokens": {UUID}, "strings": {TIME}, "history": {UUID}}

    def _difference(self, a, b):
        left = referee.normalize_for_invariance({"x": a}, {"request": {}}, self.PROTECTED)
        right = referee.normalize_for_invariance({"x": b}, {"request": {}}, self.PROTECTED)
        return referee.first_difference(left, right)

    def test_a_protected_version_or_string_is_never_masked(self):
        for value in (self.UUID, self.TIME):
            with self.subTest(value):
                self.assertTrue(referee.find_disclosures({"x": value}, self.PROTECTED, {"request": {}}))
                self.assertTrue(referee.find_disclosures({value: None}, self.PROTECTED, {"request": {}}))
                self.assertIsNotNone(self._difference(value, self.OTHER))

    def test_other_identifiers_and_timestamps_are_still_masked(self):
        self.assertEqual(referee.find_disclosures({"id": self.OTHER, "at": "2027-01-01T00:00:00Z"},
                                                  self.PROTECTED, {"request": {}}), [])
        self.assertIsNone(self._difference(self.OTHER, "00000000-0000-0000-0000-000000000009"))

    def test_mask_text_from_an_adapter_is_not_a_mask(self):
        for a, b in (("<requester>", None), ("<volatile>", self.OTHER)):
            with self.subTest(a):
                self.assertIsNotNone(self._difference(a, b))

    def test_a_requester_echo_still_matches_nothing(self):
        supplied = {"request": {"title": "mine"}}
        left = referee.normalize_for_invariance({"x": "mine"}, supplied)
        self.assertIsNone(referee.first_difference(left, referee.normalize_for_invariance({"x": None}, {})))


class DictionaryKeyTests(TempCase):
    PROTECTED = {"tokens": {4}, "strings": {"cs2-secret-p2", "active"}}

    def test_keys_are_searched(self):
        cases = {
            "secret key": {"cs2-secret-p2": None},
            "version key": {"4": None},
            "state key with an empty value": {"active": {}},
            "nested key": {"a": [{"b": {"cs2-secret-p2": []}}]},
            "secret inside a key": {"was cs2-secret-p2": 0},
        }
        for name, result in cases.items():
            with self.subTest(name):
                self.assertTrue(referee.find_disclosures(result, self.PROTECTED, {"request": {}}))

    def test_ordinary_and_requester_supplied_keys_are_not_leaks(self):
        self.assertEqual(referee.find_disclosures({"detail": None, "result": {}}, self.PROTECTED, {"request": {}}), [])
        supplied = {"request": {"to": "active"}}
        self.assertEqual(referee.find_disclosures({"active": None}, self.PROTECTED, supplied), [])

    def test_invariance_sees_keys_that_vary(self):
        left = referee.normalize_for_invariance({"a": {"x": None}}, {})
        right = referee.normalize_for_invariance({"a": {"y": None}}, {})
        self.assertIsNotNone(referee.first_difference(left, right))

    def test_a_run_leaking_through_keys_fails(self):
        _, _, bundle, _ = _hostile(self.tmp, "leak-in-keys")
        self.assertEqual(bundle["results"]["D22-CS2-UPDATE"]["status"], "FAIL", bundle["results"]["D22-CS2-UPDATE"])
        self.assertFalse(bundle["claim_supporting"])


class TokenGrammarTests(TempCase):
    def test_a_grammar_that_does_not_match_observed_versions_fails(self):
        root, out, bundle, _ = _hostile(self.tmp, "grammar-never")
        for sid in ("D22-CS2-UPDATE", "D22-CS1-001", "D22-CS2R-001"):
            result = bundle["results"][sid]
            self.assertEqual(result["status"], "FAIL", (sid, result))
            self.assertTrue(any("version_token_grammar" in f for f in result["must_failures"]), result["must_failures"])
        self.assertFalse(bundle["claim_supporting"])
        self.assertEqual(verify_bundle(out, root), [])

    def test_an_invalid_grammar_is_a_declaration_problem_not_a_crash(self):
        for bad in ("(", "  ", 5, ["^1$"]):
            with self.subTest(repr(bad)):
                self.assertTrue(any("version_token_grammar" in p for p in _problems(version_token_grammar=bad)))
        self.assertEqual(_problems(version_token_grammar="^[1-9][0-9]*$ with value <= 9"), [])
        root = _copy_suite(self.tmp / "suite", "1.0.0")
        bundle, _ = _run(root, self.tmp / "out", HOSTILE, env={"HOSTILE_MODE": "grammar-invalid"},
                         scenario=["D22-CS2-UPDATE"])
        self.assertEqual(bundle["results"]["D22-CS2-UPDATE"]["status"], "FAIL")
        self.assertEqual(verify_bundle(self.tmp / "out", root), [])


class FurtherBundleEditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.root = _copy_suite(tmp / "suite", "1.0.0")
        cls.good, cls.bad, cls.deviating, cls.diag = (tmp / n for n in ("good", "bad", "deviating", "diag"))
        cls.good_bundle, _ = _run(cls.root, cls.good, env=CONCRETE_VERSION)
        cls.bad_bundle, _ = _run(cls.root, cls.bad, env={**CONCRETE_VERSION, "FAKE_ADAPTER_FAULTS": "leak_version"})
        cls.dev_bundle, _ = _run(cls.root, cls.deviating, HOSTILE, env={"HOSTILE_MODE": "should-deviation"})
        cls.diag_bundle = cls._diagnostic(cls.diag)

    @classmethod
    def _diagnostic(cls, out: Path) -> dict:
        import argparse
        import contextlib
        import io

        from runner.d22.cli import run_draft22

        args = argparse.Namespace(adapter_command=FAKE, adapter_cwd=None, output_dir=str(out), diagnostic=True, scenario=None)
        old = dict(os.environ)
        os.environ.update(CONCRETE_VERSION)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                run_draft22(cls.root, load_manifest(cls.root, "draft2.2"), args)
        finally:
            os.environ.clear()
            os.environ.update(old)
        return json.loads((out / BUNDLE_FILE).read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _copy(self, source: Path):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = Path(tmp.name)
        (out / "transcripts").mkdir()
        (out / TRANSCRIPT_FILE).write_bytes((source / TRANSCRIPT_FILE).read_bytes())
        return out, json.loads((source / BUNDLE_FILE).read_text(encoding="utf-8")), _rows(source)

    def _rejected(self, out, bundle, rows):
        _rewrite(out, bundle, rows)
        self.assertNotEqual(verify_bundle(out, self.root), [], "the edited bundle still verifies")

    def test_the_unedited_bundles_verify(self):
        for source in (self.good, self.bad, self.deviating, self.diag):
            with self.subTest(source.name):
                self.assertEqual(verify_bundle(source, self.root), [])

    def test_message_content_verifies_whatever_the_hash_seed(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "leaks"
            _run(self.root, out, HOSTILE, env={"HOSTILE_MODE": "leak-with-native-request"})
            code = "import sys; from runner.bundle import verify_bundle; from pathlib import Path; " \
                   "print(verify_bundle(Path(sys.argv[1]), Path(sys.argv[2])))"
            for seed in ("1", "2", "3"):
                done = subprocess.run([sys.executable, "-c", code, str(out), str(self.root)], cwd=ROOT, text=True,
                                      capture_output=True, env={**os.environ, "PYTHONHASHSEED": seed})
                self.assertEqual(done.stdout.strip(), "[]", done.stderr)

    def test_failures_cannot_be_disguised_as_adapter_errors(self):
        out, bundle, rows = self._copy(self.bad)
        failed = [s for s, r in bundle["results"].items() if r["status"] == "FAIL"]
        self.assertTrue(failed)
        for sid in failed:
            bundle["results"][sid].update(status="ADAPTER-ERROR", must_failures=[], notes=["harness timeout"])
            next(r for r in rows if r["scenario"] == sid)["status"] = "ADAPTER-ERROR"
        # Everything derivable is made consistent with the edit, as a careful editor would.
        from runner.bundle import _summary, claim_blockers
        from runner.d22.engine import NOT_EXECUTABLE_SUITE, load_draft22_scenarios

        scenarios = load_draft22_scenarios(self.root, load_manifest(self.root, "draft2.2"))
        per = {s: {**r, "not_executable_cause": NOT_EXECUTABLE_SUITE if r["status"] == "NOT EXECUTABLE" else None}
               for s, r in bundle["results"].items()}
        bundle["summary"] = _summary(scenarios, per)
        bundle["claim_support_blockers"] = claim_blockers(
            diagnostic_requested=False, complete_scenario_set=True, declaration_problems=[], acknowledged=True,
            integrity=bundle["suite"]["integrity"], version="1.0.0",
            implementation=bundle["adapter"]["declaration"]["implementation"], summary=bundle["summary"], results=per)
        self._rejected(out, bundle, rows)

    def test_edited_message_text_is_rejected(self):
        deviating = next(s for s, r in self.dev_bundle["results"].items() if r["should_deviations"])
        failing = next(s for s, r in self.bad_bundle["results"].items() if r["must_failures"])
        for source, sid, key in ((self.deviating, deviating, "should_deviations"), (self.bad, failing, "must_failures")):
            with self.subTest(key):
                out, bundle, rows = self._copy(source)
                bundle["results"][sid][key] = ["a milder message"] * len(bundle["results"][sid][key])
                self._rejected(out, bundle, rows)

    def test_edited_notes_are_rejected(self):
        for status in ("PASS", "NOT APPLICABLE", "NOT EXECUTABLE"):
            with self.subTest(status):
                out, bundle, rows = self._copy(self.good)
                sid = next(s for s, r in sorted(bundle["results"].items()) if r["status"] == status)
                bundle["results"][sid]["notes"] = ["formally certified"]
                self._rejected(out, bundle, rows)

    def test_erased_transcript_requests_are_rejected(self):
        def every_string(step):
            step["request"] = {k: ("<local>" if isinstance(v, str) else v) for k, v in step["request"].items()}

        def one(key, label):
            def edit(step):
                if key in step["request"]:
                    step["request"][key] = label
            return edit

        edits = {
            "every string": every_string,
            "op": one("op", "<local>"),
            "actor": one("actor", "<local>"),
            "object id": one("object_id", "<local>"),
            "type": one("type", "<local>"),
            "expected version": one("expected_version", "<abs-path>"),
            "changes": lambda s: s["request"].get("changes") and s["request"].update(changes={"title": "<local>"}),
            "changes as a path": lambda s: s["request"].get("changes") and s["request"].update(changes={"title": "<abs-path>"}),
        }
        for name, edit in edits.items():
            with self.subTest(name):
                out, bundle, rows = self._copy(self.good)
                before = copy.deepcopy(rows)
                for step in next(r for r in rows if r["scenario"] == "D22-CS2-UPDATE")["steps"]:
                    edit(step)
                self.assertNotEqual(rows, before)
                self._rejected(out, bundle, rows)

    def test_edited_response_envelopes_are_rejected(self):
        edits = {
            "id of another request": lambda r: r.update(id="adapter-1"),
            "id that is not the runner's": lambda r: r.update(id="x"),
            "id removed": lambda r: r.pop("id"),
            "ok not boolean": lambda r: r.update(ok="yes"),
            "ok removed": lambda r: r.pop("ok"),
        }
        for name, edit in edits.items():
            with self.subTest(name):
                out, bundle, rows = self._copy(self.good)
                edit(next(r for r in rows if r["scenario"] == "D22-CS2-UPDATE")["steps"][-1]["response"])
                self._rejected(out, bundle, rows)
        with self.subTest("unknown outcome on a step no assertion reads"):
            out, bundle, rows = self._copy(self.good)
            row = next(r for r in rows if r["scenario"] == "D22-CS2-UPDATE")
            next(s for s in row["steps"] if s["op"] == "semantic_view")["response"]["outcome"] = "FINE"
            self._rejected(out, bundle, rows)

    def test_a_diagnostic_run_cannot_be_rewritten_as_claim_supporting(self):
        self.assertFalse(self.diag_bundle["claim_supporting"])
        out, bundle, rows = self._copy(self.diag)
        bundle.update(mode="full", claim_supporting=True, claim_support_blockers=[], label=None,
                      claim_text=self.good_bundle["claim_text"])
        self._rejected(out, bundle, rows)

    def test_honest_adapter_error_and_redacted_bundles_verify(self):
        for mode, status in (("request-error", "ADAPTER-ERROR"), ("never-issued-local", "PASS")):
            with self.subTest(mode), tempfile.TemporaryDirectory() as tmp:
                root, out, bundle, _ = _hostile(Path(tmp), mode)
                self.assertGreaterEqual(bundle["summary"]["total"][status], 1)
                if mode == "never-issued-local":
                    self.assertIn("<local>", (out / TRANSCRIPT_FILE).read_text(encoding="utf-8"))
                self.assertEqual(verify_bundle(out, root), [])


class AdapterRestartTests(TempCase):
    def _assert_blocked(self, mode: str, phrase: str, **opts):
        root = _copy_suite(self.tmp / "suite", "1.0.0")
        out = self.tmp / "out"
        bundle, failed = _run(root, out, HOSTILE, env={"HOSTILE_MODE": mode, "HOSTILE_MARK": str(self.tmp / "mark")}, **opts)
        self.assertIsNotNone(failed, "the run must fail")
        self.assertIn(phrase, failed)
        self.assertFalse(bundle["claim_supporting"])
        self.assertTrue(any("adapter protocol error" in b for b in bundle["claim_support_blockers"]),
                        bundle["claim_support_blockers"])
        notes = [n for r in bundle["results"].values() for n in r["notes"]]
        self.assertTrue(any(PROTOCOL_ERROR in n and phrase in n for n in notes), notes)
        self.assertEqual(verify_bundle(out, root), [])
        return bundle

    def test_other_capabilities_after_a_restart_are_a_protocol_error(self):
        bundle = self._assert_blocked("hang-then-other-capabilities", "capabilities differ",
                                      request_timeout=2.0, startup_timeout=30.0)
        self.assertTrue(bundle["adapter"]["capabilities_verbatim"]["restoration"])
        self.assertEqual([r for r in bundle["results"].values() if r["status"] == "NOT APPLICABLE"
                          and any("restoration" in n for n in r["notes"])], [])

    def test_an_exit_before_a_scenario_is_recorded(self):
        self._assert_blocked("exit-before-scenario", "mid-run")

    def test_a_clean_exit_after_an_answer_is_recorded(self):
        bundle = self._assert_blocked("exit-after-answer", "mid-run")
        self.assertEqual(bundle["summary"]["total"]["ADAPTER-ERROR"], 1, bundle["summary"]["total"])

    def test_an_exit_followed_by_other_capabilities_is_recorded(self):
        bundle = self._assert_blocked("exit-then-other-capabilities", "capabilities differ")
        self.assertTrue(bundle["adapter"]["capabilities_verbatim"]["restoration"])


if __name__ == "__main__":
    unittest.main()
