# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""A deliberately misbehaving fake adapter, used to test that the suite is not misled.

``HOSTILE_MODE`` selects one behaviour:

* ``leak-with-native-request``  non-accepted results leak the object's state and Object Version,
  and the same values are listed in ``native_request``
* ``never-issued-is-current``   declares a current Object Version as the never-issued token and
  leaks it in the result of any request that carries it
* ``wrong-id``                  one ``mutate`` response carries another request ID
* ``missing-id``                one ``mutate`` response carries no ID
* ``repeat-response``           one ``mutate`` is answered with the previous response again
* ``profiles``                  declares optional profiles
* ``should-deviation``          reports CONFLICT before AUTHORIZATION_DENIED to a reader who
  sends a stale token with a state update

An empty mode is an honest adapter. The three response faults happen once per run; the marker
file ``HOSTILE_MARK`` records that they already happened.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_runtime import FakeClient  # noqa: E402

PROFILES = ["Delegated Authority", "Portable Restoration Continuity"]
# The version of the first object in D22-CS2-UPDATE after its four accepted operations.
CURRENT_TOKEN = "4"


def _leak(resp: dict) -> None:
    view = resp.get("semantic_view") or {}
    values = [view.get("object_version"), *(view.get("accepted_state") or {}).values()]
    resp.setdefault("caller_result", {})["detail"] = {"version": values[0], "values": values[1:]}
    resp["native_request"] = {"echo": values}


def main() -> None:
    mode = os.environ.get("HOSTILE_MODE", "")
    mark = os.environ.get("HOSTILE_MARK")
    client = FakeClient()
    client.capabilities.update(
        {
            "implementation": {"name": "hostile-probe", "version": "1.0.0"},
            "spec_version": "v0alpha1",
            "spec_revision": "draft2.2",
            "core_claimed": True,
            "profiles_claimed": PROFILES if mode == "profiles" else [],
        }
    )
    if mode == "never-issued-is-current":
        client.capabilities["never_issued_version_token"] = CURRENT_TOKEN
    previous = None
    mutates = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        resp = dict(client.request(req))
        resp["id"] = req.get("id")
        if req["op"] == "define_fixture_types":
            resp["fixtures_sha256"] = req.get("fixtures_sha256")
        rejected = resp.get("outcome") not in ("ACCEPTED", "UNMAPPABLE")
        if mode == "leak-with-native-request" and rejected and resp.get("semantic_view"):
            _leak(resp)
        if mode == "never-issued-is-current" and rejected and str(req.get("expected_version")) == CURRENT_TOKEN:
            resp.setdefault("caller_result", {})["current_version"] = int(CURRENT_TOKEN)
        if mode == "should-deviation" and req["op"] == "mutate" and req.get("actor") == "reader" and "expected_version" in req:
            resp["outcome"] = "CONFLICT"
        if req["op"] == "mutate":
            mutates += 1
            if mutates == 1 and mark and not Path(mark).exists():
                if mode in ("wrong-id", "missing-id", "repeat-response"):
                    Path(mark).write_text("done\n")
                if mode == "wrong-id":
                    resp["id"] = "someone-else-1"
                elif mode == "missing-id":
                    del resp["id"]
                elif mode == "repeat-response":
                    resp = previous
        previous = resp
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
