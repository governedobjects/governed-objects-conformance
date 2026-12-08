# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""A fake adapter that corrupts the protocol once, used to test that the runner turns every
such fault into a result that supports no claim.

``FAULT`` names the fault and ``FAULT_AT`` the request (counted from 1) at which it is
injected; ``last`` means the last request of a full run (``FAULT_LAST``). A fault that needs
an observer view is injected at the first response from that request on that has one.
``FAULT_SIZE`` sizes the oversized faults. An empty ``FAULT`` is an honest adapter. ``FAULT_MARK`` names a file that records the
injection; a restarted adapter that finds it does not inject again."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_runtime import FakeClient  # noqa: E402

# Faults that replace the response line with these bytes.
RAW = {
    "garbage": b"hello\n",
    "empty-line": b"\n",
    "truncated": b'{"id": "adapter-1", "ok": tr\n',
    "non-utf8": b"\xff\xfe\x00garbage\n",
    "array": b"[1, 2]\n",
    "scalar": b"7\n",
}
# Faults that change one field of a well-formed response.
FIELD = {
    "wrong-id": ("id", "someone-else-1"),
    "missing-id": ("id", None),
    "ok-not-boolean": ("ok", "yes"),
    "unknown-outcome": ("outcome", "FINE"),
    "huge-integer": ("extra", "@HUGE_INTEGER@"),
    "not-a-number": ("extra", float("nan")),
    "lone-surrogate": ("outcome_detail", "\ud800"),
    "deep-nesting": ("extra", "@DEEP@"),
}
# Faults in the shape of the observer view.
SHAPE = {
    "view-not-object": lambda r: r.update(semantic_view="gone"),
    "state-not-object": lambda r: r["semantic_view"].update(accepted_state=["x"]),
    "relationships-not-list": lambda r: r["semantic_view"].update(relationships="x"),
    "relationship-not-object": lambda r: r["semantic_view"].update(relationships=["x"]),
    "history-entry-not-object": lambda r: r["semantic_view"].update(canonical_history_summary=[1]),
    "canonical-history-not-list": lambda r: r.update(canonical_history={"a": 1}),
}
SEQUENCE = ("duplicate", "extra-line", "future-id", "previous-response", "oversized-line", "endless-line",
            "line-flood", "stderr-flood")
FAULTS = (*RAW, *FIELD, *SHAPE, *SEQUENCE)


def main() -> None:
    fault = os.environ.get("FAULT", "")
    wanted = os.environ.get("FAULT_AT", "1")
    at = int(os.environ.get("FAULT_LAST", "0") if wanted == "last" else wanted)
    size = int(os.environ.get("FAULT_SIZE", "400000"))
    client = FakeClient()
    client.capabilities.update(
        {
            "implementation": {"name": "faulty-probe", "version": "1.0.0"},
            "spec_version": "v0alpha1",
            "spec_revision": "draft2.2",
            "core_claimed": True,
            "profiles_claimed": [],
        }
    )
    out = sys.stdout.buffer
    count = 0
    mark = os.environ.get("FAULT_MARK")
    done = bool(mark) and Path(mark).exists()  # once per run, restarts included
    previous = b""
    for line in sys.stdin:
        req = json.loads(line)
        count += 1
        resp = dict(client.request(req))
        resp["id"] = req.get("id")
        if req["op"] == "define_fixture_types":
            resp["fixtures_sha256"] = req.get("fixtures_sha256")
        inject = bool(fault) and not done and count >= at
        if inject and fault in SHAPE:
            inject = isinstance(resp.get("semantic_view"), dict)
        data = None
        after = b""
        if inject:
            done = True
            if mark:
                Path(mark).write_text(f"{count} {req['op']}\n")
            if fault in RAW:
                data = RAW[fault]
            elif fault in FIELD:
                key, value = FIELD[fault]
                resp[key] = value
                if value is None:
                    del resp[key]
            elif fault in SHAPE:
                resp = json.loads(json.dumps(resp))
                SHAPE[fault](resp)
            elif fault == "future-id":
                resp["id"] = f"adapter-{count + 1}"
            elif fault == "previous-response":
                data = previous or b"{}\n"
        if data is None:
            text = json.dumps(resp)
            text = text.replace('"@HUGE_INTEGER@"', "7" * 5000).replace('"@DEEP@"', "[" * 5000 + "]" * 5000)
            data = text.encode("ascii") + b"\n"
        if inject and fault == "duplicate":
            after = data
        elif inject and fault == "extra-line":
            after = b'{"event": "log"}\n'
        elif inject and fault == "oversized-line":
            data = json.dumps({**resp, "padding": "x" * size}).encode("ascii") + b"\n"
        elif inject and fault == "line-flood":
            after = b"{}\n" * (size // 3)
        elif inject and fault == "stderr-flood":
            sys.stderr.buffer.write(b"e" * size)
            sys.stderr.flush()
        previous = data
        try:
            if inject and fault == "endless-line":
                out.write(b"x" * size)
                out.flush()
                time.sleep(3600)
            out.write(data + after)
            out.flush()
        except BrokenPipeError:
            return


if __name__ == "__main__":
    main()
