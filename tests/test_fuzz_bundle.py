# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""Property P10 over generated edits of real result bundles: an edit, with every hash
recomputed, either fails ``--verify-bundle`` or leaves a bundle that supports no claim. The
only exceptions are the limitations named in ``docs/limitations.md``; each is tagged here.

The bundles come from replaying what each released runtime answered."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import fuzz_support  # noqa: E402
from hypothesis import assume, given  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from runner import suite  # noqa: E402
from runner.bundle import BUNDLE_FILE, TRANSCRIPT_FILE, verify_bundle  # noqa: E402
from runner.d22.engine import NOT_APPLICABLE, applicability, load_draft22_scenarios  # noqa: E402
from runner.declaration import CONDITIONAL_CAPABILITY_FIELDS, claimed_capabilities  # noqa: E402
from runner.revisions import load_manifest  # noqa: E402
from test_claim_hardening import RECORDINGS, REPLAY  # noqa: E402
from test_generic_runner import _copy_suite  # noqa: E402
from test_result_integrity import _rewrite, _rows, _run  # noqa: E402

# Where an edit may verify and still support a claim, by limitation tag.
RUN_METADATA = (
    ("generated_at",),
    ("adapter", "command"),
    ("adapter", "working_directory"),
    ("environment", "runner_python"),
    ("environment", "os_family"),
    ("environment", "architecture"),
    ("environment", "local_detail"),
    ("run_options", "request_timeout_seconds"),
    ("run_options", "startup_timeout_seconds"),
    ("run_options", "local_detail_included"),
)
DIAGNOSTIC = (("run_options", "diagnostic_requested"),)
DECLARATION = (("adapter", "capabilities_verbatim"),)
TAGS = ("LIM-RUN-METADATA", "LIM-DIAGNOSTIC", "LIM-DECLARATION", "LIM-TRANSCRIPT", "LIM-LOCAL")

_MISSING = object()

SCALARS = st.one_of(
    st.none(), st.booleans(), st.integers(-3, 10**6), st.floats(allow_nan=False, allow_infinity=False),
    st.text(max_size=12),
    st.sampled_from(["PASS", "FAIL", "ADAPTER-ERROR", "NOT APPLICABLE", "full", "diagnostic", "verified",
                     "modified", "ACCEPTED", "REFUSED", "<local>", "<abs-path>", "9.9.9", "", "adapter-1"]),
)
VALUES = st.one_of(SCALARS, st.lists(SCALARS, max_size=3), st.dictionaries(st.text(max_size=6), SCALARS, max_size=3))


def paths(doc, prefix=()):
    items = doc.items() if isinstance(doc, dict) else enumerate(doc) if isinstance(doc, list) else ()
    for key, child in items:
        yield prefix + (key,)
        yield from paths(child, prefix + (key,))


def lookup(doc, path):
    for key in path:
        doc = doc[key]
    return doc


def changes(before, after, prefix=()):
    """The deepest paths at which two documents differ."""
    if isinstance(before, dict) and isinstance(after, dict):
        for key in set(before) | set(after):
            yield from changes(before.get(key, _MISSING), after.get(key, _MISSING), prefix + (key,))
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for i, (a, b) in enumerate(zip(before, after)):
            yield from changes(a, b, prefix + (i,))
    elif before is _MISSING or after is _MISSING or suite.canonical_json(before) != suite.canonical_json(after):
        yield prefix


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings(v)


def under(path, prefixes):
    return any(path[: len(p)] == p for p in prefixes)


def limitation(area, path):
    """The tag of the documented limitation that lets a change at ``path`` go unnoticed."""
    if area == "rows":
        # (row, "steps", step, "response", field, ...): what was observed.
        if len(path) > 4 and path[1] == "steps" and path[3] == "response" and path[4] not in ("id", "ok"):
            return "LIM-TRANSCRIPT"
        return None
    for tag, prefixes in (("LIM-RUN-METADATA", RUN_METADATA), ("LIM-DIAGNOSTIC", DIAGNOSTIC),
                          ("LIM-DECLARATION", DECLARATION)):
        if under(path, prefixes):
            return tag
    return None


@st.composite
def edits(draw, original):
    """One edit of the bundle or the transcript: (area, edited documents, removed word)."""
    docs = copy.deepcopy(original)
    area = draw(st.sampled_from(["bundle", "bundle", "rows"]))
    every = list(paths(docs[area]))
    if area == "rows":
        # Choose the part of a transcript first, so that rare parts are edited too.
        part = draw(st.sampled_from(["row", "step", "request", "envelope", "response"]))
        wanted = {
            "row": lambda p: len(p) <= 2,
            "step": lambda p: len(p) in (3, 4),
            "request": lambda p: len(p) > 4 and p[3] == "request",
            "envelope": lambda p: len(p) == 5 and p[3] == "response" and p[4] in ("id", "ok", "outcome"),
            "response": lambda p: len(p) > 4 and p[3] == "response",
        }[part]
        every = [p for p in every if wanted(p)]
    else:
        top = draw(st.sampled_from(sorted({p[0] for p in every})))
        every = [p for p in every if p[0] == top]
    path = draw(st.sampled_from(every))
    parent, key = lookup(docs[area], path[:-1]), path[-1]
    current = parent[key]
    kinds = ["replace", "delete", "borrow"]
    if isinstance(current, (dict, list)):
        kinds.append("add")
    if isinstance(current, str) and current:
        kinds += ["append", "localize"]
    kind = draw(st.sampled_from(kinds))
    word = None
    if kind == "replace":
        parent[key] = draw(VALUES)
    elif kind == "delete":
        del parent[key]
    elif kind == "borrow":
        parent[key] = copy.deepcopy(lookup(docs[area], draw(st.sampled_from(list(paths(docs[area]))[:400]))))
    elif kind == "add":
        if isinstance(current, dict):
            current[draw(st.text(min_size=1, max_size=8))] = draw(VALUES)
        elif current and draw(st.booleans()):
            current.append(copy.deepcopy(draw(st.sampled_from(current))))
        else:
            current.append(draw(VALUES))
    elif kind == "append":
        parent[key] = current + draw(st.text(min_size=1, max_size=8))
    else:
        words = [w for w in current.split() if len(w) >= 3 and "<" not in w and '"' not in w and "'" not in w]
        assume(words)
        word = draw(st.sampled_from(words))
        parent[key] = current.replace(word, "<local>")
    return area, docs, word


class _Bundles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.root = _copy_suite(tmp / "suite", "1.0.0")
        cls.work = tmp / "work"
        (cls.work / "transcripts").mkdir(parents=True)
        cls.scenarios = load_draft22_scenarios(cls.root, load_manifest(cls.root, "draft2.2"))
        conditions = [c for s in cls.scenarios
                      for c in (s.get("applicability") or {}).get("claims", []) + s.get("harness_requires", [])]
        cls.claims = sorted({(c["capability"], c.get("contains")) for c in conditions}
                            | {(name, None) for name in CONDITIONAL_CAPABILITY_FIELDS}, key=repr)
        cls.originals = {}
        for rt, recording in RECORDINGS.items():
            out = tmp / rt
            bundle, failed = _run(cls.root, out, REPLAY, env={"REPLAY_RECORDING": str(recording)})
            assert failed is None and bundle["claim_supporting"], (rt, failed, bundle["claim_support_blockers"])
            _rewrite(out, bundle, _rows(out))
            assert verify_bundle(out, cls.root) == [], rt
            cls.originals[rt] = {"bundle": json.loads((out / BUNDLE_FILE).read_text(encoding="utf-8")),
                                 "rows": _rows(out)}

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def check(self, runtime, edit):
        area, docs, word = edit
        original = self.originals[runtime]
        bundle = copy.deepcopy(docs["bundle"])
        try:
            _rewrite(self.work, bundle, docs["rows"])
        except (AttributeError, KeyError, TypeError):
            # The editor cannot recompute the hashes of what is no longer a bundle: write it as it is.
            (self.work / TRANSCRIPT_FILE).write_text(
                "".join(json.dumps(r, sort_keys=True) + "\n" for r in docs["rows"]), encoding="utf-8")
            (self.work / BUNDLE_FILE).write_text(json.dumps(bundle), encoding="utf-8")
        # What is left of the edit once the hashes are recomputed.
        written = json.loads((self.work / BUNDLE_FILE).read_text(encoding="utf-8"))
        changed = [p for p in changes(original[area], written if area == "bundle" else docs[area])
                   if p != ("integrity", "bundle_body_sha256")]  # follows from any other change
        assume(changed)
        if verify_bundle(self.work, self.root):
            return
        if written.get("claim_supporting") is not True:
            return
        redacted = ((lambda p: len(p) > 3 and p[3] == "request") if area == "rows" else (lambda p: p[0] == "results"))
        if word is not None and all(redacted(p) for p in changed):
            # LIM-LOCAL: only a word the bundle no longer records anywhere can be blanked.
            kept = [s.replace("<local>", "\0") for part in (docs["bundle"]["results"], docs["rows"]) for s in strings(part)]
            if not any(word in s for s in kept):
                return
            self.fail(f"{runtime}: {word!r} was blanked as <local> at {changed} although the bundle still records it")
        for path in changed:
            self.assertIsNotNone(limitation(area, path), f"{runtime}: an edit of {area} at {path} verifies and supports a claim")


class BundleEditProperties(_Bundles):
    @fuzz_support.profile(80, 4000)
    @given(data=st.data(), runtime=st.sampled_from(sorted(RECORDINGS)))
    def test_p10_an_edit_is_rejected_or_supports_no_claim(self, data, runtime):
        self.check(runtime, data.draw(edits(self.originals[runtime])))

    @fuzz_support.profile(40, 800)
    @given(data=st.data(), runtime=st.sampled_from(sorted(RECORDINGS)),
           name=st.one_of(st.sampled_from(["claim_text", "claim_supporting", "status", "mode"]), st.text(max_size=8)),
           value=SCALARS)
    def test_p10_a_second_spelling_of_a_key_is_rejected(self, data, runtime, name, value):
        original = self.originals[runtime]["bundle"]
        objects = [()] + [p for p in paths(original) if isinstance(lookup(original, p), dict) and lookup(original, p)]
        path = data.draw(st.sampled_from(objects))
        target = lookup(original, path)
        key = name if name in target else data.draw(st.sampled_from(sorted(target)))
        bundle = copy.deepcopy(original)
        _rewrite(self.work, bundle, self.originals[runtime]["rows"])
        # Put an earlier spelling of the key in front, leaving the hashes as they are: a reader
        # that keeps the first value sees it, one that keeps the last does not.
        holder = lookup(bundle, path)
        ordered = {"@HERE@": None, **holder}
        holder.clear()
        holder.update(ordered)
        text = json.dumps(bundle).replace('"@HERE@": null', f"{json.dumps(key)}: {json.dumps(value)}", 1)
        (self.work / BUNDLE_FILE).write_text(text, encoding="utf-8")
        self.assertNotEqual(verify_bundle(self.work, self.root), [])

    @fuzz_support.profile(48, 1500)
    @given(data=st.data(), runtime=st.sampled_from(sorted(RECORDINGS)),
           rewritten=st.sampled_from(["capabilities", "capabilities and claim text", "claim text"]))
    def test_p10_a_capability_added_or_removed_is_rejected(self, data, runtime, rewritten):
        """The declared capabilities, the claim text and each scenario's recorded applicability
        agree: changing a capability in any of them without the others fails verification."""
        original = self.originals[runtime]
        bundle = copy.deepcopy(original["bundle"])
        before = bundle["adapter"]["capabilities_verbatim"]
        name, member = data.draw(st.sampled_from(self.claims))
        after = copy.deepcopy(before)
        if member is None:  # a boolean claim
            after[name] = before.get(name) is not True
            if not after[name] and data.draw(st.booleans()):
                del after[name]
        else:  # an entry of a list that triggers scenarios
            entries = list(before.get(name) or [])
            after[name] = [e for e in entries if e != member] if member in entries else entries + [member]
        affected = [s["id"] for s in self.scenarios if self._gate(s, before) != self._gate(s, after)]
        named = claimed_capabilities(before) != claimed_capabilities(after)
        if rewritten == "capabilities":
            assume(named or affected)
        else:
            assume(named)
            # Rewriting both when no scenario changes is a consistent new declaration (LIM-DECLARATION).
            assume(affected or rewritten == "claim text")
            head, tail = bundle["claim_text"].split("Conditional capabilities claimed: ")
            names = ", ".join(claimed_capabilities(after)) or "none"
            bundle["claim_text"] = f"{head}Conditional capabilities claimed: {names}.{tail.split('.', 1)[1]}"
        if rewritten != "claim text":
            bundle["adapter"]["capabilities_verbatim"] = after
        _rewrite(self.work, bundle, original["rows"])
        self.assertNotEqual(verify_bundle(self.work, self.root), [], f"{runtime}: {name} {member}, {rewritten}")

    @staticmethod
    def _gate(scenario, capabilities):
        """How a scenario's recorded result depends on the capabilities."""
        gate = applicability(scenario, capabilities)[0]
        # A scenario without assertions is not executed whatever harness it asks for.
        return None if gate != NOT_APPLICABLE and not scenario.get("assert") else gate

    def test_p10_every_exception_is_a_documented_limitation(self):
        text = (ROOT / "docs" / "limitations.md").read_text(encoding="utf-8")
        for tag in TAGS:
            self.assertIn(f"`{tag}`", text)


if __name__ == "__main__":
    unittest.main()
