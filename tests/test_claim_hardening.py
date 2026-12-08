# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""Property P10, claims are earned: fixed cases for each way a failed setup, a malformed or
unbounded adapter message, a hidden value or an edited bundle must not leave a result that
supports a claim."""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from runner import adapter_client  # noqa: E402
from runner.adapter_client import PROTOCOL_ERROR, AdapterClient, AdapterError  # noqa: E402
from runner.bundle import BUNDLE_FILE, TRANSCRIPT_FILE, verify_bundle  # noqa: E402
from runner.d22 import referee  # noqa: E402
from runner.d22.cli import run_draft22  # noqa: E402
from runner.revisions import load_manifest  # noqa: E402
from test_generic_runner import CONCRETE_VERSION, _copy_suite  # noqa: E402
from test_result_integrity import TempCase, _rewrite, _rows, _run, _scripted  # noqa: E402

REPLAY = f"{sys.executable} {ROOT / 'tests' / 'replay_adapter.py'}"
FAULTY = f"{sys.executable} {ROOT / 'tests' / 'fake_adapter_faulty.py'}"
RECORDINGS = {rt: ROOT / "tests" / "data" / f"recorded-{rt}.json.gz" for rt in ("python", "go")}
# Small caps for the tests; the runner's own values are far larger.
SMALL = {"MAX_RESPONSE_LINE_BYTES": 100_000, "MAX_RUN_RESPONSE_BYTES": 4_000_000, "MAX_STDERR_BYTES": 100_000}


def small_caps():
    patches = [mock.patch.object(adapter_client, name, value, create=True) for name, value in SMALL.items()]

    class _All:
        def __enter__(self):
            for p in patches:
                p.start()

        def __exit__(self, *exc):
            for p in reversed(patches):
                p.stop()

    return _All()


def setup_adapter(rules: str) -> str:
    """An otherwise silent adapter that answers setup requests, except where ``rules``
    (Python statements that may change ``out``; ``n`` counts requests of that op) says
    otherwise."""
    return (
        "import json,sys\n"
        "seen={}\n"
        "for line in sys.stdin:\n"
        "    req=json.loads(line); op=req['op']; n=seen[op]=seen.get(op,0)+1\n"
        "    out={'id':req['id'],'ok':True,'outcome':'ACCEPTED'}\n"
        "    if op=='capabilities': out['capabilities']={'implementation':{'name':'setup-probe','version':'1.0.0'},"
        "'spec_version':'v0alpha1','spec_revision':'draft2.2','core_claimed':True,'profiles_claimed':[]}\n"
        "    if op=='define_fixture_types': out['fixtures_sha256']=req['fixtures_sha256']\n"
        f"{rules}"
        "    sys.stdout.write(json.dumps(out)+'\\n'); sys.stdout.flush()\n"
    )


class SetupFailureTests(TempCase):
    """A reset or fixture definition that did not happen blocks a claim (P10)."""

    SCENARIO = "D22-CON-001"  # sends no step, so only the setup requests are at work

    def _run_rules(self, rules: str, scenario=(SCENARIO,)):
        root = _copy_suite(self.tmp / "suite", "1.0.0")
        script = self.tmp / "adapter.py"
        script.write_text(setup_adapter(rules), encoding="utf-8")
        out = self.tmp / "out"
        bundle, failed = _run(root, out, f"{sys.executable} {script}", scenario=list(scenario) if scenario else None)
        self.assertEqual(verify_bundle(out, root), [])
        return bundle

    def _assert_scenario_fails(self, bundle):
        result = bundle["results"][self.SCENARIO]
        self.assertEqual(result["status"], "ADAPTER-ERROR", result)
        self.assertTrue(any("FAIL or ADAPTER-ERROR" in b for b in bundle["claim_support_blockers"]))
        self.assertFalse(bundle["claim_supporting"])

    def test_p10_a_failed_reset_fails_the_scenario(self):
        self._assert_scenario_fails(self._run_rules(
            "    if op=='reset' and n>1: out={'id':req['id'],'ok':False,'error':'reset failed'}\n"))

    def test_p10_a_refused_fixture_definition_fails_the_scenario(self):
        for name, change in {
            "refused": "out['outcome']='REFUSED'",
            "not ok": "out={'id':req['id'],'ok':False,'error':'no','outcome':'ACCEPTED','fixtures_sha256':req['fixtures_sha256']}",
        }.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                self.tmp = Path(tmp)
                bundle = self._run_rules(f"    if op=='define_fixture_types' and n>1: {change}\n")
                self._assert_scenario_fails(bundle)
                self.assertFalse(bundle["fixtures"]["acknowledged"])

    def test_p10_a_reset_that_is_not_accepted_fails_the_scenario(self):
        for name, change in {"refused": "out['outcome']='REFUSED'", "no outcome": "del out['outcome']"}.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                self.tmp = Path(tmp)
                self._assert_scenario_fails(self._run_rules(f"    if op=='reset' and n>1: {change}\n"))

    def test_p10_a_wrong_or_missing_fixture_digest_fails_the_scenario(self):
        for name, change in {"wrong": "out['fixtures_sha256']='0'*64", "missing": "del out['fixtures_sha256']"}.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                self.tmp = Path(tmp)
                bundle = self._run_rules(f"    if op=='define_fixture_types' and n>1: {change}\n")
                self._assert_scenario_fails(bundle)
                self.assertFalse(bundle["fixtures"]["acknowledged"])

    def test_p10_a_refused_capabilities_request_after_a_restart_stops_the_run(self):
        mark, starts = self.tmp / "restarted", self.tmp / "starts"
        rules = (
            "    import os\n"
            "    if op=='capabilities':\n"
            "        open('@STARTS@','a').write('x')\n"
            "        if os.path.exists('@MARK@'): out['ok']=False\n"
            "    if op=='read' and not os.path.exists('@MARK@'): open('@MARK@','w').close(); sys.exit(0)\n"
        ).replace("@MARK@", str(mark)).replace("@STARTS@", str(starts))
        root = _copy_suite(self.tmp / "suite", "1.0.0")
        script = self.tmp / "adapter.py"
        script.write_text(setup_adapter(rules), encoding="utf-8")
        args = argparse.Namespace(adapter_command=f"{sys.executable} {script}", adapter_cwd=None,
                                  output_dir=str(self.tmp / "out"), diagnostic=False,
                                  scenario=["C-AUTH-002", "C-ID-001", self.SCENARIO])
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as stopped:
            run_draft22(root, load_manifest(root, "draft2.2"), args)
        self.assertIn("could not declare", str(stopped.exception))
        self.assertEqual(starts.read_text(), "xx", "the adapter was started again after the refusal")
        self.assertFalse((self.tmp / "out").exists())  # as at startup, no bundle is written

    def test_p10_a_failed_startup_request_stops_a_full_run(self):
        for op in ("capabilities", "reset", "define_fixture_types"):
            with self.subTest(op), tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                root = _copy_suite(tmp / "suite", "1.0.0")
                script = tmp / "adapter.py"
                script.write_text(setup_adapter(f"    if op=='{op}' and n==1: out['ok']=False\n"), encoding="utf-8")
                with self.assertRaises((FileNotFoundError,)):  # no bundle is written
                    _run(root, tmp / "out", f"{sys.executable} {script}")

    def test_p10_a_startup_reset_or_digest_that_is_wrong_stops_a_full_run(self):
        for op, change in (("reset", "out['outcome']='REFUSED'"),
                           ("define_fixture_types", "out['fixtures_sha256']='0'*64")):
            with self.subTest(op), tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                root = _copy_suite(tmp / "suite", "1.0.0")
                script = tmp / "adapter.py"
                script.write_text(setup_adapter(f"    if op=='{op}' and n==1: {change}\n"), encoding="utf-8")
                with self.assertRaises((FileNotFoundError,)):  # no bundle is written
                    _run(root, tmp / "out", f"{sys.executable} {script}")


class AllowAbbreviationTests(TempCase):
    """A diagnostic request is recorded however it was made (P10)."""

    def test_p10_an_abbreviated_option_is_refused(self):
        for option in ("--diag", "--diagnosti", "--include-local", "--scen"):
            with self.subTest(option):
                proc = subprocess.run(
                    [sys.executable, "-m", "runner", option, "--adapter-command", "true", "--output-dir", str(self.tmp)],
                    cwd=ROOT, capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(proc.returncode, 2, proc.stderr[-300:])
                self.assertIn("unrecognized arguments", proc.stderr)


class HoldsProtectedTests(unittest.TestCase):
    """A shape does not hide a protected value inside a token (P10, P3)."""

    PROTECTED = {"tokens": {4}, "strings": {"cafe"}, "history": {4}}

    def test_p10_a_uuid_or_timestamp_shape_masks_nothing(self):
        for token in ("00000000-0000-0000-0000-000000000004", "2026-01-04T00:00:00Z",
                      "00000000-cafe-0000-0000-000000000000"):
            with self.subTest(token):
                self.assertTrue(referee.holds_protected(token, self.PROTECTED))
        self.assertFalse(referee.holds_protected("11111111-1111-1111-1111-111111111111", self.PROTECTED))


class HiddenValueTests(unittest.TestCase):
    """Places a protected value could sit unseen (P10, P3)."""

    def _leaks(self, view, result):
        return referee.find_disclosures(result, referee.protected_values(view), {})

    def test_p10_a_nested_state_value_is_protected(self):
        view = {"accepted_state": {"tags": ["hidden-tag"], "meta": {"note": "hidden-note"}}}
        self.assertTrue(self._leaks(view, {"x": "hidden-tag"}))
        self.assertTrue(self._leaks(view, {"x": "hidden-note"}))

    def test_p10_a_text_token_returned_as_a_number_is_found(self):
        view = {"object_version": "7041"}
        for result in ({"v": 7041}, {"v": 7041.0}, {"v": "r7041"}):
            with self.subTest(result=result):
                self.assertTrue(self._leaks(view, result))

    def test_p10_digit_like_text_is_text(self):
        view = {"object_version": 2}
        for text in ("²", "--5", "9" * 5000):
            with self.subTest(text[:8]):
                referee.find_disclosures({"v": text}, referee.protected_values(view), {"request": {"v": text + "x"}})

    def test_p10_only_a_whole_ascii_shape_is_volatile(self):
        view = {"object_version": 4}
        for text in ("2026-01-01T00:00:00.4\n", "2026-01-01T00:00:00.٤ 4Z",
                     "2026-01-01T00:00:00.٤٤Z v4"):
            with self.subTest(text=text):
                self.assertTrue(self._leaks(view, {"v": text}))
        self.assertFalse(referee._volatile("2026-01-01T00:00:00Z\n"))
        self.assertFalse(referee._volatile("٢026-01-01T00:00:00Z"))


class ProtocolBoundTests(TempCase):
    """Every malformed or unbounded message is a protocol error (P10, P11)."""

    def _fault(self, fault: str, at="12", **env):
        root = _copy_suite(self.tmp / "suite", "1.0.0")
        out = self.tmp / "out"
        mark = self.tmp / "mark"
        with small_caps():
            bundle, failed = _run(root, out, FAULTY, request_timeout=20.0, startup_timeout=20.0,
                                  env={"FAULT": fault, "FAULT_AT": str(at), "FAULT_MARK": str(mark), **env})
        self.assertTrue(mark.exists(), "the fault was not injected")
        self.assertIsNotNone(failed, "the run must fail")
        self.assertIn(PROTOCOL_ERROR, failed)
        self.assertFalse(bundle["claim_supporting"])
        self.assertTrue(any("protocol error" in b for b in bundle["claim_support_blockers"]),
                        bundle["claim_support_blockers"])
        with small_caps():
            self.assertEqual(verify_bundle(out, root), [])
        return bundle

    def _requests_in_an_honest_run(self) -> int:
        root = _copy_suite(self.tmp / "count", "1.0.0")
        log = self.tmp / "log"
        _run(root, self.tmp / "count-out", env={**CONCRETE_VERSION, "FAKE_ADAPTER_LOG": str(log)})
        return len(log.read_text(encoding="utf-8").splitlines())

    def test_p10_output_after_the_last_response_is_seen(self):
        last = self._requests_in_an_honest_run()
        for fault in ("duplicate", "extra-line"):
            with self.subTest(fault), tempfile.TemporaryDirectory() as tmp:
                self.tmp = Path(tmp)
                self._fault(fault, "last", FAULT_LAST=str(last))

    def test_p10_unusable_content_is_a_protocol_error_not_a_crash(self):
        for fault in ("huge-integer", "lone-surrogate", "deep-nesting", "not-a-number", "state-not-object",
                      "relationship-not-object", "history-entry-not-object", "view-not-object"):
            with self.subTest(fault), tempfile.TemporaryDirectory() as tmp:
                self.tmp = Path(tmp)
                self._fault(fault)

    def test_p10_an_oversized_or_endless_line_is_a_protocol_error(self):
        for fault in ("oversized-line", "endless-line"):
            with self.subTest(fault), tempfile.TemporaryDirectory() as tmp:
                self.tmp = Path(tmp)
                bundle = self._fault(fault, FAULT_SIZE="300000")
                notes = [n for r in bundle["results"].values() for n in r["notes"]]
                self.assertTrue(any("a response line is longer than" in n for n in notes), notes[-3:])

    def test_p10_responses_the_runner_cannot_evaluate_are_a_protocol_error(self):
        """Should a check ever fail on what an adapter sent, the run still ends with results."""
        root = _copy_suite(self.tmp / "suite", "1.0.0")
        with mock.patch.object(referee, "protected_values", side_effect=ValueError("unexpected")):
            bundle, failed = _run(root, self.tmp / "out", env=CONCRETE_VERSION)
        self.assertIn(PROTOCOL_ERROR, failed or "")
        self.assertFalse(bundle["claim_supporting"])
        notes = [n for r in bundle["results"].values() if r["status"] == "ADAPTER-ERROR" for n in r["notes"]]
        self.assertTrue(any("could not evaluate" in n for n in notes), notes[:3])

    def test_p10_too_much_stderr_is_a_protocol_error(self):
        self._fault("stderr-flood", FAULT_SIZE="300000")

    def test_p10_too_much_output_in_a_run_is_a_protocol_error(self):
        root = _copy_suite(self.tmp / "suite", "1.0.0")
        with small_caps(), mock.patch.object(adapter_client, "MAX_RUN_RESPONSE_BYTES", 200_000, create=True):
            bundle, failed = _run(root, self.tmp / "out", FAULTY, env={"FAULT": ""})
        self.assertIn(PROTOCOL_ERROR, failed or "")
        self.assertFalse(bundle["claim_supporting"])

    def test_p10_unread_output_does_not_grow_without_bound(self):
        client = AdapterClient("t", [sys.executable, "-c",
                                     "import sys\nsys.stdin.readline()\n"
                                     "while True: sys.stdout.write('{}\\n'*1000)\n"],
                               request_timeout=5, startup_timeout=5)
        self.addCleanup(client._terminate)
        with self.assertRaises(AdapterError):
            client.request({"op": "reset"})
        client._start()
        client._proc.stdin.write(b"go\n")
        client._proc.stdin.flush()
        threading.Event().wait(1.0)
        self.assertLessEqual(client._lines.qsize(), 4)

    def test_p10_an_adapter_that_stops_reading_cannot_hang_the_runner(self):
        client = AdapterClient("t", [sys.executable, "-c", "import time; time.sleep(60)"],
                               request_timeout=2, startup_timeout=2)
        self.addCleanup(client._terminate)
        raised = []

        def send():
            try:
                client.request({"op": "reset", "padding": "x" * 1_000_000})
            except AdapterError as exc:
                raised.append(exc)

        thread = threading.Thread(target=send, daemon=True)
        thread.start()
        thread.join(15)
        self.assertFalse(thread.is_alive(), "the write never returned")
        self.assertTrue(raised)


class EditedBundleTests(unittest.TestCase):
    """Edits that must not verify (P10). Built from the recorded run of a released runtime."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.root = _copy_suite(tmp / "suite", "1.0.0")
        cls.good = tmp / "good"
        cls.bundle, _ = _run(cls.root, cls.good, REPLAY, env={"REPLAY_RECORDING": str(RECORDINGS["python"])})

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _copy(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = Path(tmp.name)
        (out / "transcripts").mkdir()
        (out / TRANSCRIPT_FILE).write_bytes((self.good / TRANSCRIPT_FILE).read_bytes())
        return out, copy.deepcopy(self.bundle)

    def test_p10_the_recorded_runs_support_a_claim_here(self):
        expected = {"python": (76, 0), "go": (74, 2)}
        for rt, (passes, not_applicable) in expected.items():
            with self.subTest(rt), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "out"
                bundle, failed = _run(self.root, out, REPLAY, env={"REPLAY_RECORDING": str(RECORDINGS[rt])})
                self.assertIsNone(failed)
                total = bundle["summary"]["total"]
                self.assertEqual((total["PASS"], total["NOT APPLICABLE"], total["NOT EXECUTABLE"], total["FAIL"]),
                                 (passes, not_applicable, 2, 0))
                self.assertTrue(bundle["claim_supporting"], bundle["claim_support_blockers"])
                self.assertEqual(verify_bundle(out, self.root), [])

    def test_p10_local_redaction_cannot_erase_words_of_a_message(self):
        out, bundle = self._copy()
        notes = bundle["results"]["D22-CON-001"]["notes"]
        notes[0] = notes[0].replace("assertions); planned", "<local> <local>")
        self.assertIn("<local>", notes[0])
        _rewrite(out, bundle, _rows(out))
        self.assertNotEqual(verify_bundle(out, self.root), [])

    def test_p10_an_abbreviated_diagnostic_request_is_recognised(self):
        for option in ("--diag", "--diagnosti"):
            with self.subTest(option):
                out, bundle = self._copy()
                bundle["environment"]["local_detail"] = {"platform": "p", "invocation": ["runner", option]}
                bundle["run_options"]["local_detail_included"] = True
                _rewrite(out, bundle)
                self.assertNotEqual(verify_bundle(out, self.root), [])

    def test_p10_a_bundle_holds_nothing_the_suite_does_not_write(self):
        places = {
            "top level": lambda b, r: b.update(certification="gold"),
            "result row": lambda b, r: b["results"]["C-ID-001"].update(waived=True),
            "integrity": lambda b, r: b["integrity"].update(signature="x"),
            "integrity algorithm": lambda b, r: b["integrity"].update(algorithm="none"),
            "transcripts": lambda b, r: b["transcripts"].update(extra=1),
            "adapter": lambda b, r: b["adapter"].update(verified=True),
            "environment": lambda b, r: b["environment"].update(certified_by="x"),
            "environment suite version": lambda b, r: b["environment"].update(suite_version="9.9.9"),
            "environment runner": lambda b, r: b["environment"].update(runner="another runner"),
            "run options": lambda b, r: b["run_options"].update(waivers=["C-ID-001"]),
            "transcript row": lambda b, r: r[0].update(note="reviewed"),
            "transcript step": lambda b, r: next(x for x in r if x["steps"])["steps"][0].update(skipped=True),
        }
        for name, edit in places.items():
            with self.subTest(name):
                out, bundle = self._copy()
                rows = _rows(out)
                edit(bundle, rows)
                _rewrite(out, bundle, rows)
                self.assertNotEqual(verify_bundle(out, self.root), [])
        with self.subTest("extra line hash"):
            out, bundle = self._copy()
            bundle["transcripts"]["scenario_line_sha256"]["X-1"] = "0" * 64
            _rewrite(out, bundle)
            self.assertNotEqual(verify_bundle(out, self.root), [])

    def test_p10_a_recorded_response_the_runner_could_not_have_received_is_refused(self):
        """Verification applies to a recorded response the rules that apply to a live one."""
        out, bundle = self._copy()
        rows = _rows(out)
        next(r for r in rows if r["steps"])["steps"][0]["response"]["extra"] = "\ud800"
        _rewrite(out, bundle, rows)
        problems = verify_bundle(out, self.root)
        self.assertTrue(any("not JSON text" in p for p in problems), problems)

    def test_p10_a_repeated_key_is_refused(self):
        out, bundle = self._copy()
        _rewrite(out, bundle)
        text = (out / BUNDLE_FILE).read_text(encoding="utf-8")
        (out / BUNDLE_FILE).write_text('{"claim_text": "certified for every profile", ' + text[1:], encoding="utf-8")
        self.assertNotEqual(verify_bundle(out, self.root), [])


if __name__ == "__main__":
    unittest.main()
