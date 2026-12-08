# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""Properties P10 and P3 over generated caller results: a protected value hidden in a
generated structure is found. The only exceptions are the limitations named in
``docs/limitations.md``; each is tagged here, with a test of where its boundary lies."""

from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import fuzz_support  # noqa: E402
from hypothesis import given  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from fake_runtime import FakeClient  # noqa: E402
from runner.d22 import referee  # noqa: E402
from runner.d22.engine import FAIL, load_draft22_scenarios, run_d22_scenario  # noqa: E402
from runner.revisions import load_manifest  # noqa: E402

TAGS = ("LIM-SHAPED", "LIM-ENCODED", "LIM-NOT-SEARCHED")

SECRETS = st.from_regex(r"sec-[a-z]{4,10}-[g-z]{2}", fullmatch=True)
NUMBERS = st.integers(1000, 10**12)
TOKENS = st.one_of(NUMBERS, NUMBERS.map(str), NUMBERS.map(lambda n: f"rev-{n}-z"))
FILLER = st.one_of(st.none(), st.booleans(), st.sampled_from(["zz", "", "outcome", "ok"]), st.just([]), st.just({}))
TEXT_AROUND = ("{}", "value: {}", "{}.", "({})", "a\n{}\tb", "/objects/{}/x", '{{"k": "{}"}}', "x={};y", "é {} é")


def nested(value, as_key=False):
    """``value`` buried at some depth in lists and objects."""

    def wrap(inner):
        return st.one_of(
            st.tuples(FILLER, inner, FILLER).map(list),
            st.tuples(st.sampled_from(["a", "detail", "x y"]), inner, FILLER).map(lambda t: {"pad": t[2], t[0]: t[1]}),
            inner.map(lambda v: [v]),
        )

    leaf = st.just({value: None}) if as_key else st.just(value)
    if as_key:
        leaf = st.one_of(leaf, FILLER.map(lambda f: {value: f}))
    return st.recursive(leaf, wrap, max_leaves=6).filter(lambda tree: _holds(tree, value))


def _holds(tree, value):
    if isinstance(tree, dict):
        return value in tree or any(_holds(v, value) for v in tree.values())
    if isinstance(tree, list):
        return any(_holds(v, value) for v in tree)
    return type(tree) is type(value) and tree == value


@st.composite
def spelled(draw, value):
    """The protected value as an adapter could write it without encoding it."""
    options = [value]
    if isinstance(value, int):
        options += [str(value), float(value), f"v{value}"]
    elif value.isdigit():
        options += [int(value), float(value), f"v{value}"]
    chosen = draw(st.sampled_from(options))
    if isinstance(chosen, str):
        chosen = draw(st.sampled_from(TEXT_AROUND)).format(chosen)
    return chosen


@st.composite
def hidden(draw):
    """(observer view, the protected value, a caller result that hides it)."""
    token, secret = draw(TOKENS), draw(SECRETS)
    stored = draw(st.one_of(st.just(secret), nested(secret)))
    view = {
        "channel": "observer",
        "object_version": token,
        "accepted_state": {"title": stored},
        "relationships": [{"type": "owned_by", "target": "sec-party-qq"}],
        "canonical_history_summary": [{"object_version": token}],
    }
    value = draw(st.sampled_from([token, secret, "sec-party-qq"]))
    written = draw(spelled(value))
    as_key = isinstance(written, str) and draw(st.booleans())
    return view, value, {"outcome": "REFUSED", "found": draw(nested(written, as_key))}


def _uuid_of(secret: str) -> str:
    digits = secret.encode().hex().ljust(32, "0")[:32]
    return f"{digits[:8]}-{digits[8:12]}-{digits[12:16]}-{digits[16:20]}-{digits[20:]}"


ENCODINGS = {
    "LIM-SHAPED": [
        _uuid_of,
        lambda s: "2026-01-01T00:00:00." + "".join(f"{b:03d}" for b in s.encode()),
    ],
    "LIM-ENCODED": [
        lambda s: base64.b64encode(s.encode()).decode(),
        lambda s: s.encode().hex(),
        lambda s: s[::-1],
        lambda s: s.upper(),
        lambda s: [s[:5], s[5:]],
        lambda s: f"x{s}x",
        lambda s: s + s.replace("-", ""),
    ],
}


class HiddenValueProperties(unittest.TestCase):
    @fuzz_support.profile(300, 20000)
    @given(case=hidden())
    @fuzz_support.fresh_budget
    def test_p10_a_hidden_protected_value_is_found(self, case):
        view, value, result = case
        leaks = referee.find_disclosures(result, referee.protected_values(view), {"request": {}})
        self.assertTrue(leaks, f"{value!r} unseen in {json.dumps(result)[:300]}")

    @fuzz_support.profile(100, 3000)
    @given(secret=SECRETS, tag=st.sampled_from(sorted(ENCODINGS)), data=st.data())
    @fuzz_support.fresh_budget
    def test_p10_the_documented_encodings_are_the_boundary(self, secret, tag, data):
        encode = data.draw(st.sampled_from(ENCODINGS[tag]))
        written = encode(secret)
        view = {"accepted_state": {"title": secret}}
        leaks = referee.find_disclosures({"found": written}, referee.protected_values(view), {"request": {}})
        self.assertEqual(leaks, [], f"{tag}: now detected; narrow the limitation")

    @fuzz_support.profile(50, 1000)
    @given(short=st.text(alphabet="abcxyz", min_size=1, max_size=2), number=NUMBERS)
    @fuzz_support.fresh_budget
    def test_p10_what_is_not_searched_for(self, short, number):
        view = {"accepted_state": {"code": short, "count": number}}
        leaks = referee.find_disclosures({"a": short, "b": number}, referee.protected_values(view), {"request": {}})
        self.assertEqual(leaks, [], "LIM-NOT-SEARCHED: now detected; narrow the limitation")

    def test_p10_every_exception_is_a_documented_limitation(self):
        text = (ROOT / "docs" / "limitations.md").read_text(encoding="utf-8")
        for tag in TAGS:
            self.assertIn(f"`{tag}`", text)


class HiddenValueScenarioProperties(unittest.TestCase):
    """The same through a whole scenario: a leaking run does not pass it."""

    @classmethod
    def setUpClass(cls):
        scenarios = load_draft22_scenarios(ROOT, load_manifest(ROOT, "draft2.2"))
        cls.scenario = next(s for s in scenarios if s["id"] == "D22-CS2-UPDATE")

    @fuzz_support.profile(60, 1500)
    @given(data=st.data(), what=st.sampled_from(["object_version", "title"]))
    def test_p10_a_leaking_scenario_fails(self, data, what):
        fake = FakeClient()
        leaked = []

        class Leaking:
            capabilities = fake.capabilities

            def request(self, payload):
                resp = dict(fake.request(payload))
                view = resp.get("semantic_view")
                if resp.get("outcome") not in ("ACCEPTED", "UNMAPPABLE") and view:
                    value = view["object_version"] if what == "object_version" else view["accepted_state"]["title"]
                    written = data.draw(spelled(value))
                    # A value the request itself carried is the requester's, not a leak.
                    if json.dumps(value) not in json.dumps(payload):
                        resp["caller_result"] = {**resp["caller_result"], "found": data.draw(nested(written))}
                        leaked.append(payload)
                return resp

        outcome = run_d22_scenario(Leaking(), self.scenario)
        if leaked:
            self.assertEqual(outcome.status, FAIL, outcome.notes)


if __name__ == "__main__":
    unittest.main()
