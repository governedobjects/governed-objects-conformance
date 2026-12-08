# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""Property P11, bounded cost: what the runner and the verifier spend on responses is
limited by size caps and by work budgets counted in operations, so that the same input is
accepted or refused on every machine."""

from __future__ import annotations

import copy
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from runner import adapter_client, bundle as bundle_module  # noqa: E402
from runner.bundle import BUNDLE_FILE, TRANSCRIPT_FILE, verify_bundle  # noqa: E402
from runner.d22 import referee, work  # noqa: E402
from runner.d22.engine import ADAPTER_ERROR, run_d22_scenario  # noqa: E402
from test_claim_hardening import RECORDINGS, REPLAY  # noqa: E402
from test_generic_runner import _copy_suite  # noqa: E402
from test_result_integrity import TempCase, _rewrite, _rows, _run  # noqa: E402

MIB = 1024 * 1024
SLOW_GRAMMAR = "a*a*a*" + "a" * 100 + "b"


class _Answers:
    def __init__(self, response, capabilities=None):
        self.response = response
        self.capabilities = capabilities or {}

    def request(self, payload):
        return copy.deepcopy(self.response)


def evaluate(response, assertion, capabilities=None, steps=("a",)):
    scenario = {"id": "X", "steps": [{"op": "observe", "as": s} for s in steps], "assert": [assertion]}
    return run_d22_scenario(_Answers(response, capabilities), scenario)


def view(**fields):
    return {"channel": "observer", "canonical_identity": "o", **fields}


def history(tokens):
    return [{"object_version": t} for t in tokens]


NO_DISCLOSURE = {"no_disclosure": {"protected_from": "a", "steps": ["a"]}}


class BudgetTests(unittest.TestCase):
    def assert_over_budget(self, outcome):
        self.assertEqual(outcome.status, ADAPTER_ERROR, outcome.must_failures[:1])
        self.assertIn("work limit", outcome.notes[-1])
        self.assertIn(adapter_client.PROTOCOL_ERROR, outcome.notes[-1])
        self.assertLessEqual(work.spent(), work.WORK_LIMIT * 2)

    def test_p11_grammar_matching_is_budgeted(self):
        response = {"outcome": "REFUSED", "semantic_view": view(canonical_history_summary=history(["a" * 128] * 200))}
        self.assert_over_budget(evaluate(response, {"record": {}}, {"version_token_grammar": SLOW_GRAMMAR}))

    def test_p11_matching_exposed_values_is_budgeted(self):
        with self.assertRaises(work.WorkLimitExceeded):
            work.reset()
            referee.exposed_versions({"x": [{"object_version": "a" * 128}] * 200}, {}, SLOW_GRAMMAR)

    def test_p11_the_disclosure_search_is_budgeted(self):
        state = {"k": [f"secret-{i:05d}" for i in range(3000)]}
        response = {"outcome": "REFUSED", "semantic_view": view(accepted_state=state),
                    "caller_result": [f"harmless-{i:05d}" for i in range(3000)]}
        self.assert_over_budget(evaluate(response, NO_DISCLOSURE))

    def test_p11_findings_cannot_multiply_without_bound(self):
        state = {"k": [f"s{i:04d}" for i in range(200)]}
        long = " ".join(state["k"]) + " x" * 20000
        response = {"outcome": "REFUSED", "semantic_view": view(accepted_state=state), "caller_result": [long] * 5}
        self.assert_over_budget(evaluate(response, NO_DISCLOSURE))

    def test_p11_paths_under_a_long_key_are_budgeted(self):
        response = {"outcome": "REFUSED", "semantic_view": view(),
                    "caller_result": {"k" * 100000: [1] * 1000}}
        self.assert_over_budget(evaluate(response, NO_DISCLOSURE))
        invariant = {"invariant": {"steps": ["a", "b"]}}
        response["caller_result"] = {"k" * 100000: {str(i): 1 for i in range(1000)}}
        self.assert_over_budget(evaluate(response, invariant, steps=("a", "b")))

    def test_p11_each_walk_is_budgeted_on_its_own(self):
        long = "k" * 100000
        under_a_long_key = ({long: {str(i): 1 for i in range(1000)}}, {long: [1] * 1000})
        for walk in (referee.walk, referee.walk_keys):
            for value in under_a_long_key:
                if walk is referee.walk_keys and isinstance(value[long], list):
                    value = {long: [[]] * 1000}
                with self.subTest(walk=walk.__name__, holds=type(value[long]).__name__):
                    work.reset()
                    with self.assertRaises(work.WorkLimitExceeded):
                        list(walk(value))

    def test_p11_preparing_the_search_is_budgeted_even_with_nothing_to_search(self):
        protected = {"tokens": set(), "strings": {f"secret-{i:05d}" for i in range(30000)}, "history": set()}
        with self.assertRaises(work.WorkLimitExceeded):
            work.reset()
            referee.find_disclosures([], protected, {})

    def test_p11_each_scenario_starts_with_the_whole_budget(self):
        response = {"outcome": "REFUSED", "semantic_view": view(accepted_state={"k": "secret"}), "caller_result": "x"}
        work.charge(work.WORK_LIMIT)
        self.assertEqual(evaluate(response, NO_DISCLOSURE).status, "PASS")


class NumericTextTests(unittest.TestCase):
    def test_p11_numeric_text_versions_cannot_slow_the_sets_built_from_them(self):
        code = """
import sys
sys.path.insert(0, sys.argv[1])
from runner.d22 import referee, work
tokens = {str(k * (2**61 - 1)) for k in range(1, 60001)}
try:  # a quick answer or a refusal, either way soon
    assert not referee.holds_protected("x", {"tokens": tokens, "strings": set()})
except work.WorkLimitExceeded:
    pass
"""
        subprocess.run([sys.executable, "-c", code, str(ROOT)], timeout=20, check=True, capture_output=True)

    def test_p11_numeric_text_versions_are_still_found_as_numbers_and_in_text(self):
        protected = {"tokens": {"7", "12", "-0", "9" * 40}, "strings": set(), "history": set()}
        for leaked in (7, 7.0, "12", "v 12.", "007", 0, "x" + "9" * 40 + "y"):
            with self.subTest(leaked):
                work.reset()
                self.assertTrue(referee.find_disclosures({"a": leaked}, protected, {}))
        self.assertEqual(referee.find_disclosures({"a": [8, 7.5, "121"]}, protected, {}), [])


class RedactionMatchTests(unittest.TestCase):
    def test_p11_matching_a_redacted_message_does_not_backtrack(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from runner.bundle import _redaction_of; "
                "assert not _redaction_of('a' * 3000, '<local>' * 5 + 'z', set())")
        subprocess.run([sys.executable, "-c", code, str(ROOT)], timeout=20, check=True, capture_output=True)

    def test_p11_the_match_is_the_one_a_lazy_expression_finds(self):
        words = ["abc", "abcabc", " ", "x", "'", "bca", "-", "<local>"]
        import random

        rng = random.Random(1)
        for _ in range(4000):
            original = "".join(rng.choice(words[:-1]) for _ in range(rng.randint(1, 8)))
            recorded = "".join(rng.choice(words) for _ in range(rng.randint(0, 5))) + "<local>"
            pattern = "([^\\s\"'<>]{3,}?)".join(re.escape(p) for p in recorded.split("<local>"))
            match = re.fullmatch(pattern, original)
            captures: set[str] = set()
            work.reset()
            self.assertEqual(bundle_module._redaction_of(original, recorded, captures), bool(match),
                             (original, recorded))
            if match:
                self.assertEqual(captures, set(match.groups()), (original, recorded))


class SizeTests(TempCase):
    def test_p11_the_caps(self):
        self.assertEqual(bundle_module.MAX_VERIFIED_FILE_BYTES, 32 * MIB)
        self.assertEqual(adapter_client.MAX_RUN_RESPONSE_BYTES, 8 * MIB)
        self.assertEqual(adapter_client.MAX_RESPONSE_LINE_BYTES, 1 * MIB)

    def test_p11_a_huge_integer_is_not_accepted(self):
        for value in (2**64, -(2**64), (2**61 - 1) * 1000):
            response = {"id": "r", "ok": True, "outcome": "ACCEPTED", "x": [{"y": value}]}
            self.assertIn("integer", adapter_client.envelope_problem(response, "r") or "")
        response = {"id": "r", "ok": True, "outcome": "ACCEPTED", "x": 2**63}
        self.assertIsNone(adapter_client.envelope_problem(response, "r"))

    def replay(self):
        root = _copy_suite(self.tmp / "suite", "1.0.0")
        out = self.tmp / "out"
        bundle, failed = _run(root, out, REPLAY, env={"REPLAY_RECORDING": str(RECORDINGS["python"])})
        self.assertIsNone(failed)
        return root, out, bundle

    def test_p11_verification_refuses_an_oversized_file(self):
        root, out, _ = self.replay()
        for name in (BUNDLE_FILE, TRANSCRIPT_FILE):
            with self.subTest(name):
                original = (out / name).read_bytes()
                (out / name).write_bytes(original + b" " * (32 * MIB))
                self.assertIn("at most", " ".join(verify_bundle(out, root)))
                (out / name).write_bytes(original)

    def test_p11_a_huge_declared_integer_does_not_verify(self):
        root, out, bundle = self.replay()
        bundle["adapter"]["capabilities_verbatim"]["extra"] = 2**70
        _rewrite(out, bundle, _rows(out))
        self.assertIn("integer", " ".join(verify_bundle(out, root)))

    def test_p11_verification_stops_at_a_response_the_runner_would_refuse(self):
        root, out, bundle = self.replay()
        rows = _rows(out)
        next(r for r in rows if r["steps"])["steps"][0]["response"]["extra"] = 2**70
        _rewrite(out, bundle, rows)
        with mock.patch.object(bundle_module, "_replay", side_effect=AssertionError("evaluated")):
            problems = " ".join(verify_bundle(out, root))
        self.assertIn("integer", problems)
        self.assertNotIn("evaluated", problems)

    def test_p11_a_run_too_large_to_verify_supports_no_claim(self):
        with mock.patch.object(bundle_module, "MAX_VERIFIED_FILE_BYTES", 100000):
            _, _, bundle = self.replay()
        self.assertFalse(bundle["claim_supporting"])
        self.assertTrue(any("larger than" in b for b in bundle["claim_support_blockers"]),
                        bundle["claim_support_blockers"])


class HeadroomTests(TempCase):
    def test_p11_the_recorded_runtimes_stay_far_inside_the_budget(self):
        for name, recording in RECORDINGS.items():
            with self.subTest(name):
                work.reset_peak()
                root = _copy_suite(self.tmp / name, "1.0.0")
                out = self.tmp / f"{name}-out"
                bundle, _ = _run(root, out, REPLAY, env={"REPLAY_RECORDING": str(recording)})
                self.assertTrue(bundle["claim_supporting"], bundle["claim_support_blockers"])
                self.assertEqual(verify_bundle(out, root), [])
                self.assertGreater(work.peak(), 0)
                self.assertLess(work.peak() * 10, work.WORK_LIMIT)


if __name__ == "__main__":
    unittest.main()
