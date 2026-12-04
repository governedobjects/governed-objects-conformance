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
* ``never-issued-is-list``    declares a list of protected values as the never-issued token and
  leaks the object's state in the result of the request that carries it
* ``never-issued-is-secret``  declares a protected string as the never-issued token and leaks it
* ``never-issued-wraps-secret``  the same, with the protected string inside a longer token
* ``never-issued-local``      honest: its never-issued token contains the host name
* ``echoed-version-is-list``  reports a list of protected values as the Object Version in the view
  of one ``create``, and leaks the object's state when the runner sends it back
* ``echoed-version-is-secret``  the same with one protected string
* ``leak-in-keys``            non-accepted results leak protected values as dictionary keys
* ``grammar-never``           declares a version token grammar that matches no token
* ``grammar-invalid``         declares a version token grammar that is not a regular expression
* ``request-error``           honest: one ``mutate`` is answered with ``ok`` false
* ``hang-then-other-capabilities``  hangs on the first ``create``; the restarted process declares
  other capabilities
* ``exit-before-scenario``    exits on receiving the ``reset`` that opens the second scenario
* ``exit-after-answer``       exits cleanly after answering the ``mutate`` of the first scenario
* ``exit-then-other-capabilities``  as ``exit-after-answer``; the restarted process declares other
  capabilities

An empty mode is an honest adapter. The response, hang and exit faults happen once per run; the
marker file ``HOSTILE_MARK`` records that they already happened.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_runtime import FakeClient  # noqa: E402

PROFILES = ["Delegated Authority", "Portable Restoration Continuity"]
# The version of the first object in D22-CS2-UPDATE after its four accepted operations.
CURRENT_TOKEN = "4"
SECRET = "cs2-secret-p2"
NEVER_ISSUED = {
    "never-issued-is-current": CURRENT_TOKEN,
    "never-issued-is-list": [1, 2, 3, 4, 5, "cs2-secret-p", SECRET, "active", "owned_by", "cs2-party-p"],
    "never-issued-is-secret": SECRET,
    "never-issued-wraps-secret": f"never {SECRET}",
    "never-issued-local": f"never-{socket.gethostname()}",
}
ECHOED = {"echoed-version-is-list": NEVER_ISSUED["never-issued-is-list"], "echoed-version-is-secret": SECRET}
GRAMMARS = {"grammar-never": "^NEVER$", "grammar-invalid": "("}
EXITS = ("exit-before-scenario", "exit-after-answer", "exit-then-other-capabilities")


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
    if mode in NEVER_ISSUED:
        client.capabilities["never_issued_version_token"] = NEVER_ISSUED[mode]
    if mode in GRAMMARS:
        client.capabilities["version_token_grammar"] = GRAMMARS[mode]
    marked = bool(mark) and Path(mark).exists()
    if marked and mode in ("hang-then-other-capabilities", "exit-then-other-capabilities"):
        client.capabilities.update(restoration=False, restorable_types=[])
    resets = 0
    previous = None
    mutates = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        resets += req["op"] == "reset"
        if mark and not marked:
            if mode == "hang-then-other-capabilities" and req["op"] == "create":
                Path(mark).write_text("done\n")
                time.sleep(3600)
            if mode == "exit-before-scenario" and resets == 3:
                Path(mark).write_text("done\n")
                return
        sent = req.get("expected_version")
        declared = mode in NEVER_ISSUED and sent == NEVER_ISSUED[mode]
        echoed = mode in ECHOED and sent == ECHOED[mode]
        if declared or echoed:
            req = dict(req, expected_version=999999)  # the fake's tokens are integers
        resp = dict(client.request(req))
        resp["id"] = req.get("id")
        if req["op"] == "define_fixture_types":
            resp["fixtures_sha256"] = req.get("fixtures_sha256")
        rejected = resp.get("outcome") not in ("ACCEPTED", "UNMAPPABLE")
        if mode == "leak-with-native-request" and rejected and resp.get("semantic_view"):
            _leak(resp)
        view = resp.get("semantic_view") or {}
        if mode == "never-issued-is-current" and rejected and str(sent) == CURRENT_TOKEN:
            resp.setdefault("caller_result", {})["current_version"] = int(CURRENT_TOKEN)
        if mode == "never-issued-is-list" and rejected and declared and view:
            flat = {f"leaked_{k}": v for k, v in view["accepted_state"].items()}
            resp["caller_result"] = {**resp["caller_result"], "leaked_version": view["object_version"], **flat}
        if mode in ("never-issued-is-secret", "never-issued-wraps-secret") and rejected and declared:
            resp["caller_result"] = {**resp["caller_result"], "note": sent}
        if mode in ECHOED and req["op"] == "create" and req.get("object_id") == "cs2-p" and view:
            view["object_version"] = ECHOED[mode]
        if mode == "echoed-version-is-list" and rejected and echoed and view:
            flat = {f"leaked_{k}": v for k, v in view["accepted_state"].items()}
            resp["caller_result"] = {**resp["caller_result"], "leaked_version": view["object_version"], **flat}
        if mode == "echoed-version-is-secret" and rejected and echoed:
            resp["caller_result"] = {**resp["caller_result"], "note": sent}
        if mode == "leak-in-keys" and rejected and view:
            keys = {str(view["object_version"]): None, **{str(v): {} for v in view["accepted_state"].values()}}
            resp["caller_result"] = {**resp["caller_result"], "seen": keys}
        if mode == "request-error" and req["op"] == "mutate" and mark and not marked:
            Path(mark).write_text("done\n")
            marked = True
            resp = {"id": req.get("id"), "ok": False, "outcome": "UNCLASSIFIED", "error": "cannot open /opt/vendor/store/db"}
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
        if mode in EXITS[1:] and mark and not marked and req["op"] == "mutate" and req.get("object_id") == "wi-auth-001":
            Path(mark).write_text("done\n")
            return


if __name__ == "__main__":
    main()
