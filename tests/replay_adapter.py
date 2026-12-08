# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""A test adapter that answers with what a released runtime answered in a recorded run, so
the self-tests can build real result bundles without that runtime. The recordings are test
data, not evidence of conformance.

``REPLAY_RECORDING`` names the recording. A request other than the one recorded next is
answered with ``ok`` false."""

from __future__ import annotations

import gzip
import json
import os
import sys


def main() -> None:
    with gzip.open(os.environ["REPLAY_RECORDING"], "rt", encoding="utf-8") as fh:
        recording = json.load(fh)
    pending = iter(recording["responses"])
    for line in sys.stdin:
        req = json.loads(line)
        op = req["op"]
        if op == "capabilities":
            resp = {"ok": True, "outcome": "ACCEPTED", "capabilities": recording["capabilities"]}
        elif op == "reset":
            resp = {"ok": True, "outcome": "ACCEPTED"}
        elif op == "define_fixture_types":
            resp = {"ok": True, "outcome": "ACCEPTED", "fixtures_sha256": req["fixtures_sha256"]}
        else:
            step = next(pending, None)
            if step is None or step["op"] != op:
                resp = {"ok": False, "error": f"the recording has no {op} here"}
            else:
                resp = dict(step["response"])
        resp["id"] = req["id"]
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
