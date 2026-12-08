# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""Property P10 over generated declarations and selections: no declared name or version adds
words to a claim, no explicit selection supports one, and no accepted token grammar is slow
to match (P11)."""

from __future__ import annotations

import copy
import json
import re
import signal
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import fuzz_support  # noqa: E402
from hypothesis import assume, example, given  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from runner.bundle import verify_bundle  # noqa: E402
from runner.d22 import referee, work  # noqa: E402
from test_claim_hardening import RECORDINGS, REPLAY  # noqa: E402
from test_claim_inputs import SCENARIO_IDS  # noqa: E402
from test_generic_runner import _copy_suite  # noqa: E402
from test_result_integrity import _rewrite, _rows, _run  # noqa: E402

# What a name or version may be, written down here independently of the runner.
FIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+/@:-]*")
LABELS = ("<abs-path>", "<local>", "<commit-hash>")
LIMITS = {"name": 128, "version": 64}
PIECES = ("a", "B", "7", ".", "_", "-", "+", "/", "@", ":", " ", '"', "'", "`", "\n", "\t", "(", ")", "<", ">",
          "|", "*", "é", "‮", "certified", *LABELS)
VALUES = st.one_of(
    st.lists(st.sampled_from(PIECES), max_size=12).map("".join),
    st.from_regex(FIT, fullmatch=True),
    st.integers(60, 135).map(lambda n: "a" * n),
    st.text(max_size=20),
)


def fit(field: str, value: str) -> bool:
    if len(value) > LIMITS[field] or not re.sub("|".join(LABELS), "", value).strip():
        return False
    for label in LABELS:
        value = value.replace(label, "x")
    if not FIT.fullmatch(value):
        return False
    return field == "name" or not value.lower().startswith(("unversioned", "unknown", "dev"))


class _Recorded(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.root = _copy_suite(tmp / "suite", "1.0.0")
        cls.out = tmp / "good"
        cls.bundle, failed = _run(cls.root, cls.out, REPLAY, env={"REPLAY_RECORDING": str(RECORDINGS["python"])})
        assert failed is None and cls.bundle["claim_supporting"], (failed, cls.bundle["claim_support_blockers"])
        cls.rows = _rows(cls.out)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()


class IdentityProperties(_Recorded):
    @fuzz_support.profile(30, 1500)
    @given(field=st.sampled_from(sorted(LIMITS)), value=VALUES)
    @example(field="name", value="<local>")
    @example(field="version", value="<commit-hash>" * 5)
    def test_p10_a_claim_holds_a_name_and_version_only_quoted_and_in_the_safe_form(self, field, value):
        """A bundle rewritten consistently to declare another name or version verifies with a
        claim exactly when the value is in the safe form, and then the claim only quotes it."""
        bundle = copy.deepcopy(self.bundle)
        implementation = bundle["adapter"]["capabilities_verbatim"]["implementation"]
        implementation[field] = value
        bundle["adapter"]["declaration"]["implementation"][field] = value
        assume(value.strip())  # an empty value is an incomplete declaration
        rest = bundle["claim_text"].split(" passes ", 1)[1]
        bundle["claim_text"] = (f'Implementation "{implementation["name"]}" version "{implementation["version"]}" '
                                f"passes {rest}")
        _rewrite(self.out, bundle, self.rows)
        problems = verify_bundle(self.out, self.root)
        self.assertEqual(problems == [], fit(field, value), (value, problems[:3]))


class SelectionProperties(_Recorded):
    @fuzz_support.profile(6, 150)
    @given(selection=st.one_of(st.just(list(SCENARIO_IDS)), st.permutations(SCENARIO_IDS),
                               st.lists(st.sampled_from(SCENARIO_IDS), min_size=1, max_size=8)))
    def test_p10_an_explicit_selection_never_supports_a_claim(self, selection):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            bundle, _ = _run(self.root, out, REPLAY, env={"REPLAY_RECORDING": str(RECORDINGS["python"])},
                             scenario=list(selection))
            self.assertFalse(bundle["claim_supporting"])
            self.assertEqual(bundle["mode"], "diagnostic")


FRAGMENTS = ("a", "1", "!", ".", "^", "$", "|", "(", ")", "(?:", "(?=", "*", "+", "?", "{2}", "{1,3}", "{,}",
             "{128}", "{999}", "[a1]", "[^b]", "[]", "[", "]", r"\d", r"\w", r"\.", r"\1", r"\b", "a*", "a+",
             "[a1]*", "(a+)+", "(a|a)*", " ")
# Tokens that make a backtracking expression try its alternatives and still fail.
TOKENS = ("a" * 128 + "~", "1" * 127 + "~", "a1" * 63 + "~", "a" * 4096)
# Accepted, and more than the work budget to match against those tokens.
OVER_BUDGET = "a*a*a*" + "a{128}" * 5


@contextmanager
def seconds(limit: float):
    def stop(signum, frame):
        raise TimeoutError(f"matching took more than {limit} s")

    old = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, limit)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def refused_for_work(grammar: str) -> bool:
    """Match the grammar against the tokens, soon either way: False if the matching finished,
    True if the work budget refused it. Any other exception is an error."""
    history = [{"object_version": t} for t in TOKENS]
    with seconds(2.0):
        try:
            referee.grammar_violations([{"canonical_history": history}], grammar)
        except work.WorkLimitExceeded:
            return True
    return False


class ExampleBudgetTests(unittest.TestCase):
    def test_p11_each_example_starts_with_the_whole_budget(self):
        self.addCleanup(work.reset)
        spend = fuzz_support.fresh_budget(work.charge)
        work.reset()
        work.charge(work.WORK_LIMIT)  # left over from earlier work
        spend(work.WORK_LIMIT)
        self.assertEqual(work.spent(), 0)
        with self.assertRaises(work.WorkLimitExceeded):
            spend(work.WORK_LIMIT + 1)
        self.assertEqual(work.spent(), 0)


@unittest.skipUnless(hasattr(signal, "setitimer"), "needs an interval timer")
class GrammarProperties(unittest.TestCase):
    @fuzz_support.profile(400, 20000)
    @given(grammar=st.lists(st.sampled_from(FRAGMENTS), min_size=1, max_size=24).map("".join))
    @example(grammar=OVER_BUDGET)
    @fuzz_support.fresh_budget
    def test_p11_every_accepted_grammar_is_quick_to_match(self, grammar):
        assume(grammar.split())
        _, problem = referee.compile_grammar(grammar)
        assume(problem is None)
        refused_for_work(grammar)

    @fuzz_support.fresh_budget
    def test_p11_a_grammar_over_the_budget_is_refused_quickly(self):
        self.assertIsNone(referee.compile_grammar(OVER_BUDGET)[1])
        self.assertTrue(refused_for_work(OVER_BUDGET))

    def test_p11_only_a_budget_refusal_is_accepted(self):
        with mock.patch.object(referee, "grammar_violations", side_effect=ValueError("other")):
            with self.assertRaises(ValueError):
                refused_for_work("a")


if __name__ == "__main__":
    unittest.main()
