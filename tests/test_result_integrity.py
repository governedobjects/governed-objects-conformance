# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""Self-tests for the integrity of a conformance result: what may exempt a value from the
disclosure checks, response correlation, what ``--verify-bundle`` checks, and what the claim
text must say about untested profiles and SHOULD deviations."""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from runner import suite  # noqa: E402
from runner.adapter_client import AdapterClient, AdapterError  # noqa: E402
from runner.bundle import BUNDLE_FILE, TRANSCRIPT_FILE, body_digest, verify_bundle  # noqa: E402
from runner.d22.cli import run_draft22  # noqa: E402
from runner.d22.engine import load_draft22_scenarios  # noqa: E402
from runner.revisions import load_manifest  # noqa: E402
from test_generic_runner import CONCRETE_VERSION, FAKE, _copy_suite  # noqa: E402

HOSTILE = f"{sys.executable} {ROOT / 'tests' / 'fake_adapter_hostile.py'}"
MINCAPS = f"{sys.executable} {ROOT / 'tests' / 'fake_adapter_mincaps.py'}"


def _run(root: Path, out: Path, command: str = FAKE, *, env=None, scenario=None, **opts):
    """Run the suite and return (bundle, exit message or None)."""
    args = argparse.Namespace(
        adapter_command=command, adapter_cwd=None, output_dir=str(out), diagnostic=False, scenario=scenario, **opts
    )
    old = dict(os.environ)
    os.environ.update(env or {})
    failed = None
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            run_draft22(root, load_manifest(root, "draft2.2"), args)
    except SystemExit as exc:
        failed = str(exc)
    finally:
        os.environ.clear()
        os.environ.update(old)
    return json.loads((out / BUNDLE_FILE).read_text(encoding="utf-8")), failed


def _hostile(tmp: Path, mode: str):
    root = _copy_suite(tmp / "suite", "1.0.0")
    out = tmp / "out"
    bundle, failed = _run(root, out, HOSTILE, env={"HOSTILE_MODE": mode, "HOSTILE_MARK": str(tmp / "mark")})
    return root, out, bundle, failed


def _disclosure_ids() -> list[str]:
    scenarios = load_draft22_scenarios(ROOT, load_manifest(ROOT, "draft2.2"))
    return sorted(s["id"] for s in scenarios if any("no_disclosure" in a for a in s.get("assert", [])))


class TempCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


class RequesterSuppliedValueTests(TempCase):
    """Only values the runner itself sent are the requester's. Nothing the adapter says exempts a value."""

    def test_values_listed_by_the_adapter_do_not_exempt_leaks(self):
        _, _, bundle, _ = _hostile(self.tmp, "leak-with-native-request")
        statuses = {sid: bundle["results"][sid]["status"] for sid in _disclosure_ids()}
        ran = {sid: st for sid, st in statuses.items() if st != "NOT APPLICABLE"}
        self.assertGreater(len(ran), 5, statuses)
        self.assertEqual({sid: st for sid, st in ran.items() if st != "FAIL"}, {})
        self.assertFalse(bundle["claim_supporting"])

    def test_a_declared_never_issued_token_does_not_exempt_a_current_version(self):
        _, _, bundle, _ = _hostile(self.tmp, "never-issued-is-current")
        result = bundle["results"]["D22-CS2-UPDATE"]
        self.assertEqual(result["status"], "FAIL", result)
        self.assertTrue(any("never_issued_version_token" in f for f in result["must_failures"]), result["must_failures"])
        self.assertFalse(bundle["claim_supporting"])


def _scripted(reply: str) -> list[str]:
    """An adapter whose reply to every request is computed by the expression ``reply``."""
    code = (
        "import json,sys\n"
        "prev=None\n"
        "for line in sys.stdin:\n"
        "    req=json.loads(line)\n"
        f"    out={reply}\n"
        "    prev=req\n"
        "    sys.stdout.write(out+'\\n'); sys.stdout.flush()\n"
    )
    return [sys.executable, "-c", code]


GOOD = "json.dumps({'id':req['id'],'ok':True,'outcome':'ACCEPTED'})"


class ResponseCorrelationTests(TempCase):
    def _client(self, reply: str) -> AdapterClient:
        client = AdapterClient("t", _scripted(reply), request_timeout=10, startup_timeout=10)
        self.addCleanup(client.close)
        return client

    def test_matching_response_is_accepted(self):
        client = self._client(GOOD)
        self.assertEqual(client.request({"op": "reset"})["outcome"], "ACCEPTED")
        self.assertEqual(client.request({"op": "reset"})["outcome"], "ACCEPTED")

    def test_bad_envelopes_are_protocol_errors(self):
        cases = {
            "wrong id": "json.dumps({'id':'other','ok':True,'outcome':'ACCEPTED'})",
            "missing id": "json.dumps({'ok':True,'outcome':'ACCEPTED'})",
            "id of another type": "json.dumps({'id':[req['id']],'ok':True,'outcome':'ACCEPTED'})",
            "id with padding": "json.dumps({'id':req['id']+' ','ok':True,'outcome':'ACCEPTED'})",
            "not an object": "json.dumps([req['id']])",
            "ok not boolean": "json.dumps({'id':req['id'],'ok':'yes','outcome':'ACCEPTED'})",
            "missing outcome": "json.dumps({'id':req['id'],'ok':True})",
            "unknown outcome": "json.dumps({'id':req['id'],'ok':True,'outcome':'FINE'})",
            "not JSON": "'hello'",
        }
        for name, reply in cases.items():
            with self.subTest(name):
                client = self._client(reply)
                with self.assertRaisesRegex(AdapterError, "protocol error"):
                    client.request({"op": "reset"})
                self.assertFalse(client.alive, "a desynchronized adapter must not be read from again")

    def test_a_duplicate_line_is_not_attributed_to_the_next_request(self):
        client = self._client(f"{GOOD}+'\\n'+{GOOD}")
        client.request({"op": "reset"})
        with self.assertRaisesRegex(AdapterError, "protocol error"):
            client.request({"op": "reset"})

    def test_a_request_error_response_is_still_delivered(self):
        client = self._client("json.dumps({'id':req['id'],'ok':False,'error':'no'})")
        self.assertFalse(client.request({"op": "reset"})["ok"])

    def test_a_full_run_with_a_mismatched_response_fails_and_supports_no_claim(self):
        for mode in ("wrong-id", "missing-id", "repeat-response"):
            with self.subTest(mode), tempfile.TemporaryDirectory() as tmp:
                root, out, bundle, failed = _hostile(Path(tmp), mode)
                self.assertIsNotNone(failed, "the run must fail")
                self.assertIn("protocol error", failed)
                self.assertEqual(bundle["summary"]["total"]["ADAPTER-ERROR"], 1, bundle["summary"]["total"])
                self.assertFalse(bundle["claim_supporting"])
                self.assertTrue(any("protocol error" in b for b in bundle["claim_support_blockers"]),
                                bundle["claim_support_blockers"])
                self.assertEqual(verify_bundle(out, root), [])


def _rewrite(out: Path, bundle: dict, rows: list[dict] | None = None) -> None:
    """Write an edited bundle the way a careful editor would: every hash recomputed."""
    if rows is not None:
        lines = [json.dumps(r, sort_keys=True) for r in rows]
        text = "\n".join(lines) + "\n"
        (out / TRANSCRIPT_FILE).write_text(text, encoding="utf-8")
        bundle["transcripts"]["sha256"] = suite.sha256_bytes(text.encode("utf-8"))
        bundle["transcripts"]["scenario_line_sha256"] = {
            r["scenario"]: suite.sha256_bytes(line.encode("utf-8")) for r, line in zip(rows, lines)
        }
    bundle["integrity"]["bundle_body_sha256"] = body_digest(bundle)
    (out / BUNDLE_FILE).write_text(json.dumps(bundle), encoding="utf-8")


def _rows(out: Path) -> list[dict]:
    return [json.loads(x) for x in (out / TRANSCRIPT_FILE).read_text(encoding="utf-8").splitlines()]


def _set(path: str, value):
    def edit(bundle):
        *parents, last = path.split("/")
        cur = bundle
        for key in parents:
            cur = cur[key]
        cur[last] = value

    return edit


class VerifyBundleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.root = _copy_suite(tmp / "suite", "1.0.0")
        cls.good = tmp / "good"
        cls.good_bundle, _ = _run(cls.root, cls.good, env=CONCRETE_VERSION)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _copy(self, source: Path) -> tuple[Path, dict]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = Path(tmp.name)
        (out / "transcripts").mkdir()
        (out / TRANSCRIPT_FILE).write_bytes((source / TRANSCRIPT_FILE).read_bytes())
        return out, json.loads((source / BUNDLE_FILE).read_text(encoding="utf-8"))

    def _assert_rejected(self, out: Path):
        self.assertNotEqual(verify_bundle(out, self.root), [], "the edited bundle still verifies")

    def test_the_unedited_bundle_verifies(self):
        self.assertTrue(self.good_bundle["claim_supporting"])
        self.assertEqual(verify_bundle(self.good, self.root), [])
        out, bundle = self._copy(self.good)
        _rewrite(out, bundle, _rows(out))
        self.assertEqual(verify_bundle(out, self.root), [])

    def test_edited_claim_fields_are_rejected(self):
        a_pass = "C-ID-001"
        edits = {
            "fixtures not acknowledged": _set("fixtures/acknowledged", False),
            "fixture digest": _set("fixtures/sha256", "0" * 64),
            "fixture types": _set("fixtures/types", []),
            "fixture version": _set("fixtures/fixtures_version", "99"),
            "declaration invalid": _set("adapter/declaration_valid", False),
            "declaration problems": _set("adapter/declaration_problems", ["capabilities.core_claimed must be true"]),
            "declared name": _set("adapter/declaration/implementation/name", "another-product"),
            "declared version": _set("adapter/declaration/implementation/version", "2.0.0"),
            "declared profiles": _set("adapter/declaration/profiles_claimed", ["Delegated Authority"]),
            "capabilities": _set("adapter/capabilities_verbatim/replay", True),
            "core not claimed": _set("adapter/capabilities_verbatim/core_claimed", False),
            "integrity status": _set("suite/integrity/status", "modified"),
            "integrity differences": _set("suite/integrity/differences", ["modified: runner/d22/engine.py"]),
            "integrity recorded hash": _set("suite/integrity/recorded_sha256", "0" * 64),
            "suite name": _set("suite/name", "another-suite"),
            "suite prerelease flag": _set("suite/prerelease", True),
            "spec version": _set("spec/version", "v1"),
            "profile scope": _set("spec/profile_scope", "All profiles"),
            "scenario count": _set("scenario_manifest/scenario_count", 500),
            "summary failures": _set("summary/must_failures_total", 999),
            "summary must counts": _set("summary/must", {}),
            "summary support": _set("summary/results_support_claim", False),
            "summary not executable": _set("summary/mandatory_not_executable", []),
            "result class": _set(f"results/{a_pass}/class", "SHOULD"),
            "result failure text": _set(f"results/{a_pass}/must_failures", ["x"]),
            "claim text extended": lambda b: b.update(claim_text=b["claim_text"] + " Also passes every profile."),
            "claim text removed": _set("claim_text", None),
            "claim not supported": _set("claim_supporting", False),
            "blockers": _set("claim_support_blockers", ["something"]),
            "label": _set("label", "CERTIFIED"),
            "not executed statement": _set("not_executed_statement", None),
            "certification": _set("attestation/certification", "certified"),
            "transcript path": _set("transcripts/file", "../good/" + TRANSCRIPT_FILE),
        }
        for name, edit in edits.items():
            with self.subTest(name):
                out, bundle = self._copy(self.good)
                before = copy.deepcopy(bundle)
                edit(bundle)
                self.assertNotEqual(bundle, before)
                _rewrite(out, bundle)
                self._assert_rejected(out)

    def test_a_dropped_scenario_is_rejected(self):
        out, bundle = self._copy(self.good)
        del bundle["results"]["C-ID-001"]
        for key in ("total", "must"):
            bundle["summary"][key]["PASS"] -= 1
        _rewrite(out, bundle, [r for r in _rows(out) if r["scenario"] != "C-ID-001"])
        self._assert_rejected(out)

    def test_an_edited_request_in_the_transcript_is_rejected(self):
        out, bundle = self._copy(self.good)
        rows = _rows(out)
        row = next(r for r in rows if r["scenario"] == "D22-CS2-UPDATE")
        step = next(s for s in row["steps"] if s["name"] == "p_none")
        step["request"]["note_to_self"] = "cs2-secret-p2"
        _rewrite(out, bundle, rows)
        self._assert_rejected(out)

    def test_an_edited_response_that_changes_the_result_is_rejected(self):
        out, bundle = self._copy(self.good)
        rows = _rows(out)
        row = next(r for r in rows if r["scenario"] == "D22-CS2-UPDATE")
        step = next(s for s in row["steps"] if s["name"] == "p_none")
        step["response"]["caller_result"] = {"leak": "cs2-secret-p2"}
        _rewrite(out, bundle, rows)
        self._assert_rejected(out)

    def _forge_support(self, source: Path, change: dict[str, str]) -> Path:
        """Rewrite a non-claim-supporting bundle as a supporting one, consistently."""
        out, bundle = self._copy(source)
        rows = _rows(out)
        good = self.good_bundle
        for sid, status in change.items():
            bundle["results"][sid].update(status=status, must_failures=[], notes=[])
            next(r for r in rows if r["scenario"] == sid)["status"] = status
        for key in ("summary", "claim_text", "claim_supporting", "claim_support_blockers", "label", "not_executed_statement"):
            bundle[key] = copy.deepcopy(good[key])
        _rewrite(out, bundle, rows)
        return out

    def test_failures_rewritten_as_passes_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad"
            bundle, _ = _run(self.root, bad, env={**CONCRETE_VERSION, "FAKE_ADAPTER_FAULTS": "leak_version"})
            failed = [s for s, r in bundle["results"].items() if r["status"] == "FAIL"]
            self.assertTrue(failed)
            self.assertEqual(verify_bundle(bad, self.root), [])
            self._assert_rejected(self._forge_support(bad, {s: "PASS" for s in failed}))

    def test_an_adapter_caused_gap_hidden_from_the_summary_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad"
            bundle, _ = _run(self.root, bad, MINCAPS)
            self.assertTrue(bundle["summary"]["adapter_caused_not_executable_blockers"])
            self.assertEqual(verify_bundle(bad, self.root), [])
            out, forged = self._copy(bad)
            forged["summary"].update(adapter_caused_not_executable_blockers=[], results_support_claim=True)
            forged.update(claim_supporting=True, claim_support_blockers=[], label=None,
                          claim_text=f"mincaps-probe 1.0.0 passes. {forged['not_executed_statement']}")
            _rewrite(out, forged)
            self._assert_rejected(out)

    def test_a_modified_suite_cannot_be_rewritten_as_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _copy_suite(Path(tmp) / "suite", "1.0.0")
            with (root / "protocol" / "README.md").open("a", encoding="utf-8") as fh:
                fh.write("\nlocal edit\n")
            out = Path(tmp) / "out"
            bundle, _ = _run(root, out, env=CONCRETE_VERSION)
            self.assertEqual(bundle["suite"]["integrity"]["status"], "modified")
            self.assertEqual(verify_bundle(out, root), [])
            bundle["suite"]["integrity"].update(status="verified", differences=[])
            bundle.update(claim_supporting=True, claim_support_blockers=[], label=None,
                          claim_text=self.good_bundle["claim_text"])
            _rewrite(out, bundle)
            self.assertNotEqual(verify_bundle(out, root), [])

    def test_a_malformed_bundle_is_a_problem_not_a_crash(self):
        for key in ("summary", "suite", "adapter", "results", "fixtures", "spec"):
            with self.subTest(key):
                out, bundle = self._copy(self.good)
                bundle[key] = None
                _rewrite(out, bundle)
                self._assert_rejected(out)

    def test_honest_runs_that_support_no_claim_still_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "subset"
            _run(self.root, out, env=CONCRETE_VERSION, scenario=["C-ID-001", "D22-CS2-UPDATE"])
            self.assertEqual(verify_bundle(out, self.root), [])


class ClaimTextScopeTests(TempCase):
    PROFILE_CLAUSE = (
        'Profiles declared but not tested by this suite: "Delegated Authority", "Portable Restoration Continuity".'
    )

    def _assert_clause_is_verified(self, root: Path, out: Path, bundle: dict, clause: str):
        self.assertTrue(bundle["claim_supporting"], bundle["claim_support_blockers"])
        self.assertIn(clause, bundle["claim_text"])
        self.assertIn(clause, (out / "latest.md").read_text(encoding="utf-8"))
        self.assertEqual(verify_bundle(out, root), [])
        bundle["claim_text"] = bundle["claim_text"].replace(" " + clause, "")
        _rewrite(out, bundle)
        self.assertNotEqual(verify_bundle(out, root), [])

    def test_declared_profiles_are_marked_untested(self):
        root, out, bundle, _ = _hostile(self.tmp, "profiles")
        self._assert_clause_is_verified(root, out, bundle, self.PROFILE_CLAUSE)

    def test_should_deviations_are_named(self):
        root, out, bundle, _ = _hostile(self.tmp, "should-deviation")
        deviating = sorted(s for s, r in bundle["results"].items() if r["should_deviations"])
        self.assertTrue(deviating)
        self._assert_clause_is_verified(root, out, bundle, f"SHOULD deviations: {', '.join(deviating)}.")

    def test_neither_clause_appears_when_there_is_nothing_to_say(self):
        _, _, bundle, _ = _hostile(self.tmp, "")
        self.assertTrue(bundle["claim_supporting"], bundle["claim_support_blockers"])
        self.assertNotIn("Profiles declared", bundle["claim_text"])
        self.assertNotIn("SHOULD deviations", bundle["claim_text"])


if __name__ == "__main__":
    unittest.main()
