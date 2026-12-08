# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""Property P10 over malformed, oversized, out-of-order and duplicated adapter messages:
each gives a protocol error and no claim, never a crash or a hang."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import fuzz_support  # noqa: E402
from hypothesis import assume, given  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from fake_adapter_faulty import FAULTS  # noqa: E402
from runner.adapter_client import PROTOCOL_ERROR, AdapterClient, AdapterProtocolError, envelope_problem  # noqa: E402
from runner.bundle import BUNDLE_FILE, verify_bundle  # noqa: E402
from runner.d22.engine import load_draft22_scenarios, run_d22_scenario  # noqa: E402
from runner.revisions import load_manifest  # noqa: E402
from test_claim_hardening import FAULTY, small_caps  # noqa: E402
from test_generic_runner import CONCRETE_VERSION, _copy_suite  # noqa: E402
from test_result_integrity import _run  # noqa: E402

# Replies with the bytes the request carries, "@ID@" standing for the request ID.
ECHO = (
    "import json,sys\n"
    "for line in sys.stdin:\n"
    "    req=json.loads(line)\n"
    "    data=bytes.fromhex(req['reply']).replace(b'@ID@',req['id'].encode())\n"
    "    sys.stdout.buffer.write(data+b'\\n'); sys.stdout.buffer.flush()\n"
)

JSON = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(-10**30, 10**30), st.floats(), st.text(max_size=8),
              st.sampled_from(["@ID@", "ACCEPTED", "REFUSED", "observer", "\ud800", "²", "--5"])),
    lambda inner: st.one_of(
        st.lists(inner, max_size=4),
        st.dictionaries(st.sampled_from(["id", "ok", "outcome", "caller_result", "semantic_view", "canonical_history",
                                         "accepted_state", "relationships", "canonical_history_summary",
                                         "object_version", "type", "target", "channel", "error", "x"]), inner, max_size=5),
    ),
    max_leaves=25,
)
ENVELOPE = st.fixed_dictionaries(
    {"id": st.just("@ID@"), "ok": st.just(True), "outcome": st.sampled_from(["ACCEPTED", "REFUSED"])},
    optional={"caller_result": JSON, "semantic_view": JSON, "canonical_history": JSON, "x": JSON},
)
REPLIES = st.one_of(st.binary(max_size=200), JSON.map(lambda v: json.dumps(v).encode()),
                    ENVELOPE.map(lambda v: json.dumps(v).encode()))


class MessageProperties(unittest.TestCase):
    @fuzz_support.profile(250, 5000)
    @given(reply=REPLIES)
    def test_p10_a_line_is_a_response_or_a_protocol_error(self, reply):
        client = getattr(type(self), "client", None)
        if client is None or not client.alive:
            if client is not None:
                client.close()
            client = type(self).client = AdapterClient(
                "adapter", [sys.executable, "-c", ECHO], request_timeout=10, startup_timeout=10)
        line = reply.replace(b"\n", b" ")
        try:
            response = client.request({"op": "read", "reply": line.hex()})
        except AdapterProtocolError:
            return
        self.assertIsNone(envelope_problem(response, response["id"]))
        json.dumps(response, ensure_ascii=False, allow_nan=False).encode("utf-8")

    @classmethod
    def tearDownClass(cls):
        client = cls.__dict__.get("client")
        if client is not None:
            client._terminate()


class EvaluationProperties(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scenarios = load_draft22_scenarios(ROOT, load_manifest(ROOT, "draft2.2"))
        cls.scenarios = [s for s in scenarios if s.get("assert")]

    @fuzz_support.profile(300, 20000)
    @given(data=st.data())
    def test_p10_an_accepted_envelope_never_crashes_the_evaluation(self, data):
        scenario = data.draw(st.sampled_from(self.scenarios))
        capabilities = {name: True for name in (
            "replay", "restoration", "mutable_objects", "relationship_add", "relationship_remove", "restart",
            "governance_reconfiguration", "unconditional_mutation", "create_with_relationships",
            "semantic_portability_view", "type_version_exposed")}
        capabilities.update(restorable_types=["conformance.record"], replay_types=["conformance.work-item"],
                            operational_metadata_ops=["detach_provider"])
        shared = data.draw(st.lists(
            ENVELOPE.filter(lambda r: envelope_problem(json.loads(json.dumps(r)), "@ID@") is None), min_size=1, max_size=3))

        class Generated:
            def request(self, payload):
                return json.loads(json.dumps({**data.draw(st.sampled_from(shared)), "id": "adapter-1"}))

        Generated.capabilities = capabilities
        outcome = run_d22_scenario(Generated(), scenario)
        self.assertFalse([n for n in outcome.notes if "could not evaluate" in n], scenario["id"])
        json.dumps(outcome.as_dict(), ensure_ascii=False, allow_nan=False).encode("utf-8")


class RunProperties(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.root = _copy_suite(tmp / "suite", "1.0.0")
        log = tmp / "log"
        _run(cls.root, tmp / "honest", env={**CONCRETE_VERSION, "FAKE_ADAPTER_LOG": str(log)})
        cls.requests = len(log.read_text(encoding="utf-8").splitlines())

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @fuzz_support.profile(18, 600)
    @given(fault=st.sampled_from(FAULTS), data=st.data())
    def test_p10_a_faulty_run_is_a_protocol_error_without_a_claim(self, fault, data):
        at = data.draw(st.one_of(st.sampled_from([1, 2, 3, 4, self.requests]), st.integers(1, self.requests)))
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            mark = tmp / "mark"
            env = {"FAULT": fault, "FAULT_AT": str(at), "FAULT_MARK": str(mark), "FAULT_SIZE": "300000"}
            started = time.monotonic()
            with small_caps():
                try:
                    bundle, failed = _run(self.root, tmp / "out", FAULTY, env=env,
                                          request_timeout=20.0, startup_timeout=20.0)
                except FileNotFoundError:
                    # Stopped before any scenario ran: there is no result at all.
                    self.assertFalse((tmp / "out" / BUNDLE_FILE).exists())
                    self.assertLessEqual(at, 4, f"{fault} at {at}: no bundle")
                    return
                finally:
                    self.assertLess(time.monotonic() - started, 60, f"{fault} at {at}")
                assume(mark.exists())  # no observer view from here on to corrupt
                self.assertIsNotNone(failed, f"{fault} at {at}: the run did not fail")
                self.assertIn(PROTOCOL_ERROR, failed)
                self.assertFalse(bundle["claim_supporting"])
                self.assertEqual(verify_bundle(tmp / "out", self.root), [], f"{fault} at {at}")


if __name__ == "__main__":
    unittest.main()
