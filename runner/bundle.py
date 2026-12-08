# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""Self-attested results bundle.

Any implementer can produce a bundle with the generic runner. A bundle records what was
run (suite version and integrity, targeted spec revision, scenario set hash, the adapter's
self-declaration, the runner environment), what happened (per-scenario results, MUST and
SHOULD separately, NOT APPLICABLE and NOT EXECUTABLE never counted as PASS) and hashes of
the transcripts. It is self-attested: the suite does not certify anything.

``claim_supporting`` is true only for a complete, non-diagnostic run of an unmodified
release of the suite, with a complete adapter declaration, acknowledged fixture
definitions and no FAIL or ADAPTER-ERROR. A pre-release suite version never supports a
claim.

``verify_bundle`` derives every claim-relevant field again, from this suite's files, the
declared capabilities and the recorded transcript, and compares. What the adapter and the
runner observed stays self-attested."""

from __future__ import annotations

import copy
import json
import platform
import re
from bisect import bisect_left
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from runner import suite
from runner.adapter_client import PROTOCOL_ERROR, capabilities_depth_problem, envelope_problem, integer_problem
from runner.declaration import claimed_capabilities, extract_declaration, identity_problem, version_problem
from runner.privacy import ABS_PATH_LABEL, LOCAL_LABEL, RUNNER_NAME, WORKDIR_LABEL, Redactor, environment_block, redact_paths
from runner.revisions import load_manifest
from runner.d22 import work
from runner.d22.engine import (
    ADAPTER_ERROR,
    FAIL,
    NOT_APPLICABLE,
    NOT_EXECUTABLE,
    NOT_EXECUTABLE_ADAPTER,
    NOT_EXECUTABLE_SUITE,
    PASS,
    RESULT_KEY,
    STATUSES,
    load_draft22_scenarios,
    run_d22_scenario,
)
from runner.d22.report import adapter_counts, scenario_class

BUNDLE_FORMAT = "governed-objects-conformance-results/1"
BUNDLE_FILE = "results-bundle.json"
TRANSCRIPT_FILE = "transcripts/adapter.jsonl"
# No bundle this runner writes comes near this; a larger file is not read.
MAX_VERIFIED_FILE_BYTES = 32 * 1024 * 1024
# Starts the note on the last scenario of a run for an error that followed its last request.
AFTER_RUN_NOTE = "after the last request of the run: "
# Everything a bundle and its transcript hold: no other key is accepted.
_BUNDLE_KEYS = set(
    "bundle_format attestation mode claim_supporting claim_support_blockers label claim_text "
    "not_executed_statement generated_at suite spec scenario_manifest fixtures adapter environment "
    "run_options summary results transcripts integrity".split()
)
_SECTION_KEYS = {
    "adapter": set(
        "command working_directory declaration declaration_valid declaration_problems capabilities_verbatim".split()
    ),
    "run_options": set(
        "request_timeout_seconds startup_timeout_seconds local_detail_included diagnostic_requested".split()
    ),
    "transcripts": set("file sha256 scenario_line_sha256".split()),
    "integrity": set("algorithm bundle_body_sha256".split()),
}
_ENVIRONMENT_KEYS = set("runner runner_python os_family architecture suite_version".split())
_LOCAL_DETAIL_KEYS = set("platform invocation".split())
_RESULT_KEYS = set("class status must_failures should_deviations notes".split())
_ROW_KEYS = set("scenario status steps".split())
_STEP_KEYS = set("name op request response".split())
ATTESTATION = (
    "SELF-ATTESTED. These results were produced and reported by the party that ran the suite. "
    "They are not certification, not endorsement and not a production-readiness finding."
)
DIAGNOSTIC_LABEL = "DIAGNOSTIC RUN: not evidence supporting a conformance claim."


def _summary(scenarios: list[dict[str, Any]], per: dict[str, Any]) -> dict[str, Any]:
    counts = adapter_counts(scenarios, per)
    must: Counter = Counter()
    should: Counter = Counter()
    for s in scenarios:
        (should if scenario_class(s) == "SHOULD" else must)[per[s["id"]]["status"]] += 1
    return {
        "must": {k: must.get(k, 0) for k in STATUSES},
        "should": {k: should.get(k, 0) for k in STATUSES},
        "total": counts["by_status"],
        "must_failures_total": counts["must_failures_total"],
        "mandatory_not_executed": counts["mandatory_not_executed"],
        "mandatory_not_executable": not_executed_mandatory(scenarios, per),
        "results_support_claim": counts["claim_supported"],
        "claim_blockers_in_results": counts["claim_blockers"],
        "adapter_caused_not_executable_blockers": counts["adapter_caused_not_executable_blockers"],
    }


def not_executed_mandatory(scenarios: list[dict[str, Any]], per: dict[str, Any]) -> list[str]:
    """Mandatory (MUST, including conditional MUST) scenarios the suite could not execute,
    for any reason (suite- or adapter-caused; see ``not_executed_mandatory_by_cause``)."""
    return sorted(
        s["id"]
        for s in scenarios
        if scenario_class(s) in ("MUST", "MUST-conditional") and per[s["id"]]["status"] == NOT_EXECUTABLE
    )


def not_executed_mandatory_by_cause(
    scenarios: list[dict[str, Any]], per: dict[str, Any], cause: str
) -> list[str]:
    """Mandatory NOT EXECUTABLE scenarios of one cause (IR-003): ``NOT_EXECUTABLE_SUITE``
    (no executable assertions; compatible with a claim) or ``NOT_EXECUTABLE_ADAPTER`` (a
    missing harness capability or an UNMAPPABLE step; blocks a claim)."""
    return sorted(
        s["id"]
        for s in scenarios
        if scenario_class(s) in ("MUST", "MUST-conditional")
        and per[s["id"]]["status"] == NOT_EXECUTABLE
        and per[s["id"]].get("not_executable_cause") == cause
    )


def not_executed_statement(version: str, suite_ids: list[str], adapter_ids: list[str]) -> str | None:
    """Claim text naming untested mandatory scenarios, worded differently by cause (IR-003):
    suite-caused (no executable assertions yet) versus adapter-caused (the adapter did not
    declare a capability the scenario needs), for example
    "Not executed by suite 0.3.0: D22-CON-001, D22-CS4-003."."""
    parts = []
    if suite_ids:
        parts.append(f"Not executed by suite {version}: {', '.join(suite_ids)}.")
    if adapter_ids:
        parts.append(
            "Not executed because the adapter did not declare a capability the scenario needs: "
            + ", ".join(adapter_ids)
            + "."
        )
    return " ".join(parts) if parts else None


def claim_blockers(
    *,
    diagnostic_requested: bool,
    complete_scenario_set: bool,
    declaration_problems: list[str],
    acknowledged: bool,
    integrity: dict[str, Any],
    version: str,
    implementation: dict[str, Any],
    summary: dict[str, Any],
    results: dict[str, Any],
) -> list[str]:
    """Why a run cannot support a claim; empty means it can."""
    blockers: list[str] = []
    if diagnostic_requested:
        blockers.append("diagnostic mode requested")
    if not complete_scenario_set:
        blockers.append("not every Core scenario was selected")
    if declaration_problems:
        blockers.append("adapter declaration incomplete: " + "; ".join(declaration_problems))
    if not acknowledged:
        blockers.append("adapter did not acknowledge the suite fixture definitions")
    if integrity["status"] != "verified":
        blockers.append(f"suite integrity {integrity['status']}: " + "; ".join(integrity["differences"][:5]))
    if suite.is_prerelease(version):
        blockers.append(f"suite version {version} is a pre-release")
    for problem in (identity_problem("name", implementation.get("name")),
                    version_problem(implementation.get("version"))):
        if problem:
            blockers.append(problem)
    desynchronized = sorted(
        sid for sid, r in results.items()
        if r["status"] == ADAPTER_ERROR and any(PROTOCOL_ERROR in note for note in r["notes"])
    )
    if desynchronized:
        blockers.append("adapter protocol error: " + ", ".join(desynchronized))
    if summary["claim_blockers_in_results"]:
        blockers.append("FAIL or ADAPTER-ERROR results: " + ", ".join(summary["claim_blockers_in_results"]))
    if summary["adapter_caused_not_executable_blockers"]:
        blockers.append(
            "mandatory scenarios not executed because the adapter did not declare a required capability: "
            + ", ".join(summary["adapter_caused_not_executable_blockers"])
        )
    return blockers


def build_claim_text(
    *,
    implementation: dict[str, Any],
    version: str,
    manifest: dict[str, Any],
    statement: str | None,
    capabilities: dict[str, Any],
    profiles: list[str],
    results: dict[str, Any],
) -> str:
    """Wording for a claim. It also names what the claim does not cover: SHOULD deviations
    and declared optional profiles, none of which this Core suite tests."""
    claimed = claimed_capabilities(capabilities)
    parts = [
        # claim_blockers has refused any name or version that could close the quotes.
        f'Implementation "{implementation["name"]}" version "{implementation["version"]}" '
        "passes the Governed Objects Conformance Suite "
        f"{version} for {manifest['spec_version']} {manifest['spec_revision_label']} {manifest['profile_scope']} "
        "(self-attested; not certified)."
    ]
    if statement:
        parts.append(statement)
    parts.append("Conditional capabilities claimed: " + (", ".join(claimed) if claimed else "none") + ".")
    deviations = sorted(sid for sid, r in results.items() if r["should_deviations"])
    if deviations:
        parts.append(f"SHOULD deviations: {', '.join(deviations)}.")
    if profiles:
        # Quoted: profile names are adapter-supplied free text.
        names = ", ".join(json.dumps(p, ensure_ascii=False) for p in profiles)
        parts.append(f"Profiles declared but not tested by this suite: {names}.")
    return " ".join(parts)


def bundle_label(claim_supporting: bool, diagnostic: bool) -> str | None:
    if claim_supporting:
        return None
    return DIAGNOSTIC_LABEL if diagnostic else "NOT CLAIM-SUPPORTING: see claim_support_blockers."


def body_digest(bundle: dict[str, Any]) -> str:
    body = {k: v for k, v in bundle.items() if k != "integrity"}
    return suite.sha256_bytes(suite.canonical_json(body))


def build_bundle(
    *,
    root: Path,
    manifest: dict[str, Any],
    scenarios: list[dict[str, Any]],
    per: dict[str, Any],
    steps: dict[str, Any],
    adapter: dict[str, Any],
    fixtures: dict[str, Any],
    complete_scenario_set: bool,
    diagnostic_requested: bool,
    invocation: list[str],
    include_local_detail: bool = False,
    request_timeout: float | None = None,
    startup_timeout: float | None = None,
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    redact = Redactor(enabled=not include_local_detail)
    steps = redact.apply(steps)
    per = redact.apply(per)
    adapter = {
        **adapter,
        "command": redact.apply(adapter["command"]),
        "cwd": (adapter["cwd"] if include_local_detail else (WORKDIR_LABEL if adapter["cwd"] else None)),
        "declaration": redact.metadata(adapter["declaration"]),
        "declaration_problems": redact.apply(adapter["declaration_problems"]),
        "capabilities": redact.metadata(adapter["capabilities"]),
    }
    version = suite.read_version(root)
    integrity = suite.check_integrity(root)
    lines: list[str] = []
    line_hashes: dict[str, str] = {}
    for sid in sorted(per):
        line = json.dumps({"scenario": sid, "status": per[sid]["status"], "steps": steps[sid]}, sort_keys=True, default=str)
        lines.append(line)
        line_hashes[sid] = suite.sha256_bytes(line.encode("utf-8"))
    transcript_text = "\n".join(lines) + "\n"

    summary = _summary(scenarios, per)
    impl = adapter["declaration"]["implementation"]
    blockers = claim_blockers(
        diagnostic_requested=diagnostic_requested,
        complete_scenario_set=complete_scenario_set,
        declaration_problems=adapter["declaration_problems"],
        acknowledged=fixtures["acknowledged"],
        integrity=integrity,
        version=version,
        implementation=impl,
        summary=summary,
        results=per,
    )
    claim_supporting = not blockers
    statement = not_executed_statement(
        version,
        not_executed_mandatory_by_cause(scenarios, per, NOT_EXECUTABLE_SUITE),
        not_executed_mandatory_by_cause(scenarios, per, NOT_EXECUTABLE_ADAPTER),
    )
    claim_text = (
        build_claim_text(
            implementation=impl,
            version=version,
            manifest=manifest,
            statement=statement,
            capabilities=adapter["capabilities"],
            profiles=adapter["declaration"]["profiles_claimed"],
            results=per,
        )
        if claim_supporting
        else None
    )
    bundle: dict[str, Any] = {
        "bundle_format": BUNDLE_FORMAT,
        "attestation": {"kind": "self-attested", "certification": "none", "statement": ATTESTATION},
        "mode": "diagnostic" if (diagnostic_requested or not complete_scenario_set) else "full",
        "claim_supporting": claim_supporting,
        "claim_support_blockers": blockers,
        "label": bundle_label(claim_supporting, diagnostic_requested or not complete_scenario_set),
        "claim_text": claim_text,
        "not_executed_statement": statement,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "suite": {
            "name": suite.read_suite(root)["name"],
            "version": version,
            "version_source": "VERSION",
            "prerelease": suite.is_prerelease(version),
            "integrity": integrity,
        },
        "spec": {
            "version": manifest["spec_version"],
            "revision": manifest["spec_revision_label"],
            "profile_scope": manifest["profile_scope"],
        },
        "scenario_manifest": {
            "path": manifest["manifest_path"],
            "scenario_count": len(scenarios),
            **{f"scenario_set_{k}": v for k, v in suite.scenario_set_digest(root, manifest).items()},
        },
        "fixtures": fixtures,
        "adapter": {
            "command": adapter["command"],
            "working_directory": adapter["cwd"],
            "declaration": adapter["declaration"],
            "declaration_valid": not adapter["declaration_problems"],
            "declaration_problems": adapter["declaration_problems"],
            "capabilities_verbatim": adapter["capabilities"],
        },
        "environment": environment_block(
            suite_version=version,
            local_detail=include_local_detail,
            invocation=invocation,
            platform_string=platform.platform(),
        ),
        "run_options": {
            "request_timeout_seconds": request_timeout,
            "startup_timeout_seconds": startup_timeout,
            "local_detail_included": include_local_detail,
            "diagnostic_requested": diagnostic_requested,
        },
        "summary": summary,
        "results": {
            sid: {
                "class": scenario_class(next(s for s in scenarios if s["id"] == sid)),
                "status": per[sid]["status"],
                "must_failures": per[sid]["must_failures"],
                "should_deviations": per[sid]["should_deviations"],
                "notes": per[sid]["notes"],
            }
            for sid in sorted(per)
        },
        "transcripts": {"file": TRANSCRIPT_FILE, "sha256": suite.sha256_bytes(transcript_text.encode("utf-8")), "scenario_line_sha256": line_hashes},
    }
    bundle["integrity"] = {"algorithm": "sha256", "bundle_body_sha256": body_digest(bundle)}
    if max(len(transcript_text.encode("utf-8")), len(_bundle_text(bundle).encode("utf-8"))) > MAX_VERIFIED_FILE_BYTES:
        # Verification refuses files this large, so the run can support nothing.
        blockers = [*blockers, f"the results are larger than the {MAX_VERIFIED_FILE_BYTES} bytes verification accepts"]
        bundle.update(claim_supporting=False, claim_support_blockers=blockers, claim_text=None,
                      label=bundle_label(False, bundle["mode"] == "diagnostic"))
        bundle["integrity"]["bundle_body_sha256"] = body_digest(bundle)
    return bundle, transcript_text, per


def _bundle_text(bundle: dict[str, Any]) -> str:
    return json.dumps(bundle, indent=2, sort_keys=True, default=str) + "\n"


def write_bundle(bundle: dict[str, Any], transcript_text: str, out: Path) -> None:
    (out / "transcripts").mkdir(parents=True, exist_ok=True)
    (out / TRANSCRIPT_FILE).write_text(transcript_text, encoding="utf-8")
    (out / BUNDLE_FILE).write_text(_bundle_text(bundle), encoding="utf-8")


class _TranscriptReplay:
    """Answers the scenario engine from one recorded transcript line."""

    def __init__(self, capabilities: dict[str, Any], steps: list[dict[str, Any]], captures: set[str]):
        self.capabilities = capabilities
        self.steps = steps
        self.captures = captures
        self.used = 0
        self.differs = False
        self.exhausted: tuple[str, str] | None = None  # (note prefix text, op) of the first missing step

    def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.used >= len(self.steps):
            self.exhausted = (_NO_STEP, payload["op"])
            raise ValueError(_NO_STEP)
        step = self.steps[self.used]
        self.used += 1
        if not _same_request(payload, step["request"], self.captures):
            self.differs = True
        return copy.deepcopy(step["response"])


_NO_STEP = "the transcript has no further step"
# What a redaction label may stand for: a user name, host name or home directory, of at
# least this many characters and none of these.
_MIN_LOCAL = 3
_NOT_LOCAL = re.compile("[\\s\"'<>]")
# The most distinct local values one redactor replaces (user, host, node and two home forms).
_MAX_LOCAL_LITERALS = 5
# Runner options that make a run diagnostic.
_DIAGNOSTIC_OPTIONS = ("--diagnostic", "--scenario")
# Request fields that name protocol things. Local redaction never legitimately erases them.
_PROTOCOL_KEYS = {"op", "actor", "object_id", "type", "to", "effect", "canonical_identity", "type_identity"}


def _redaction_of(original: str, recorded: str, captures: set[str]) -> bool:
    """Whether ``recorded`` is ``original`` as the default redaction writes it. Path
    redaction must match exactly. ``<local>`` stands for a machine-local value this
    verifier cannot know; what it replaced is collected in ``captures`` and checked by
    ``_local_redaction_problems``."""
    by_path = redact_paths(original)
    if recorded in (original, by_path):
        return True
    if LOCAL_LABEL not in recorded:
        return False
    parts = recorded.split(LOCAL_LABEL)
    for text in (by_path, original):
        found = _local_values(text, parts)
        if found is not None:
            captures.update(found)
            return True
    return False


def _local_values(text: str, parts: list[str]) -> list[str] | None:
    """What each ``<local>`` between ``parts`` stands for if they are a redaction of
    ``text``, each value as short as possible from the left; otherwise None. This is a full
    match of the parts joined by ``_LOCAL_LITERAL``, found without backtracking: first the
    places each part can start so that the rest still matches, then one pass forwards."""
    first, last = parts[0], parts[-1]
    if not text.startswith(first) or not text.endswith(last):
        return None
    work.charge(len(parts) * 100 + len(text) // 4)
    stops = [found.start() for found in _NOT_LOCAL.finditer(text)]

    def next_part(starts: list[int], begin: int) -> int | None:
        """The nearest of ``starts`` that a value beginning at ``begin`` can reach."""
        at = bisect_left(starts, begin + _MIN_LOCAL)
        stop = bisect_left(stops, begin)
        reach = stops[stop] if stop < len(stops) else len(text)
        return starts[at] if at < len(starts) and starts[at] <= reach else None

    places = [[len(text) - len(last)]]
    for part in reversed(parts[1:-1]):
        starts = []
        at = text.find(part)
        while at != -1:
            work.charge(200)
            if at + len(part) <= len(text) and next_part(places[-1], at + len(part)) is not None:
                starts.append(at)
            at = text.find(part, at + 1) if at < len(text) else -1
        places.append(starts)
    values = []
    position = len(first)
    for part, starts in zip(parts[1:], reversed(places)):
        end = next_part(starts, position)
        if end is None:
            return None
        values.append(text[position:end])
        position = end + len(part)
    return values


def _same_request(sent: Any, recorded: Any, captures: set[str], key: str | None = None) -> bool:
    """Whether a recorded request is the one the scenario produces, allowing for redaction
    outside protocol fields. (Evaluation uses ``sent``, never the recorded copy.)"""
    if isinstance(sent, dict) and isinstance(recorded, dict):
        return sent.keys() == recorded.keys() and all(
            _same_request(v, recorded[k], captures, k) for k, v in sent.items()
        )
    if isinstance(sent, list) and isinstance(recorded, list):
        return len(sent) == len(recorded) and all(_same_request(a, b, captures, key) for a, b in zip(sent, recorded))
    if isinstance(sent, str) and isinstance(recorded, str) and key not in _PROTOCOL_KEYS:
        return _redaction_of(sent, recorded, captures)
    return suite.canonical_json(sent) == suite.canonical_json(recorded)


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _local_redaction_problems(
    rows: dict[str, dict[str, Any]], results: dict[str, Any], captures: set[str]
) -> list[str]:
    """The redactor replaces every occurrence of a few local values. So ``<local>`` may stand
    for only a few distinct values, none of which the transcript or a result message still
    records."""
    if len(captures) > _MAX_LOCAL_LITERALS:
        return [f"{LOCAL_LABEL} stands for more distinct values than local redaction replaces"]
    recorded: list[Any] = [row["steps"] for row in rows.values()]
    recorded += [[r["must_failures"], r["should_deviations"], r["notes"]] for r in results.values()]
    kept = [s.replace(LOCAL_LABEL, "\0").replace(ABS_PATH_LABEL, "\0") for s in _strings(recorded)]
    if any(value in text for value in captures for text in kept):
        return [f"{LOCAL_LABEL} replaces a value that the bundle also records unredacted"]
    return []


def _envelope_problems(rows: dict[str, dict[str, Any]], captures: set[str]) -> list[str]:
    """Every recorded response must be a well-formed envelope carrying a request ID the
    runner could have sent: consecutive within a scenario, increasing across the run."""
    problems: list[str] = []
    last = 0
    for sid in sorted(rows):
        previous = None
        for step in rows[sid]["steps"]:
            work.reset()
            response = step["response"]
            echoed = response.get("id") if isinstance(response, dict) else None
            problem = envelope_problem(response, echoed)
            if problem is None:
                number = re.search(r"-([1-9][0-9]*)$", echoed)
                n = int(number.group(1)) if number else 0
                expected_n = previous + 1 if previous is not None else max(n, last + 1)
                if not number or n != expected_n or not _redaction_of(f"{RESULT_KEY}-{n}", echoed, captures):
                    problem = f"the response id {echoed!r:.80} is not the ID of the request in this position"
                previous = last = n
            if problem:
                problems.append(f"{sid}: transcript step {step.get('name')!r:.40}: {problem}")
                break
    return problems


# Notes the runner writes when no response exists to record.
_NOT_RUN_NOTES = ("adapter unavailable before the scenario could run: ", "adapter not restarted after repeated failures: ")
_NO_ANSWER = (PROTOCOL_ERROR, "did not answer", "closed stdin", "closed stdout")


def _same_messages(derived: list[str], recorded: Any, captures: set[str]) -> bool:
    def same(message: str, copy_of_it: str) -> bool:
        work.reset()
        return _redaction_of(message, copy_of_it, captures)

    return (
        isinstance(recorded, list)
        and len(recorded) == len(derived)
        and all(isinstance(r, str) and same(d, r) for d, r in zip(derived, recorded))
    )


def _replay(
    scenario: dict[str, Any],
    row: dict[str, Any],
    result: dict[str, Any],
    capabilities: dict[str, Any],
    comparison: str,
    captures: set[str],
    last: bool,
) -> tuple[str | None, list[str]]:
    """Evaluate a recorded scenario again. Returns (not-executable cause, problems)."""
    sid = scenario["id"]
    errored = result["status"] == ADAPTER_ERROR
    # Output after the last request leaves nothing to evaluate. Its note, on the last
    # scenario only, turns that result into ADAPTER-ERROR and keeps everything else.
    notes = result["notes"]
    after = bool(last and errored and notes and isinstance(notes[-1], str)
                 and notes[-1].startswith(AFTER_RUN_NOTE) and PROTOCOL_ERROR in notes[-1])
    if after:
        result = {**result, "notes": notes[:-1]}
    if errored and not row["steps"] and len(result["notes"]) == 1 and result["notes"][0].startswith(_NOT_RUN_NOTES):
        found = [f"{sid}: an ADAPTER-ERROR result records failures"] if (
            result["must_failures"] or result["should_deviations"]) else []
        return None, found
    work.reset()  # for matching the first recorded request
    client = _TranscriptReplay(capabilities, row["steps"], captures)
    outcome = run_d22_scenario(client, scenario, relationship_comparison=comparison)
    problems = []
    if client.differs or client.used != len(row["steps"]) or [
        (s["name"], s["op"]) for s in outcome.steps
    ] != [(s["name"], s["op"]) for s in row["steps"]]:
        problems.append(f"{sid}: transcript steps differ from the steps the scenario sends")
    if after:
        errored = client.exhausted is not None or not row["steps"]
    if outcome.status != result["status"] and not after:
        problems.append(f"{sid}: recorded status {result['status']}, but the transcript evaluates to {outcome.status}")
    keys = ["must_failures", "should_deviations", "notes"]
    if errored and client.exhausted:
        # The failing request has no response to record. The transcript must stop short of
        # the scenario's steps and the note must name the first missing one.
        keys.remove("notes")
        op = client.exhausted[1]
        notes = result["notes"]
        if not (len(notes) == 1 and re.match(rf"step \S+ \({re.escape(op)}\): ", notes[0])
                and any(marker in notes[0] for marker in _NO_ANSWER)):
            problems.append(f"{sid}: ADAPTER-ERROR without a note of the request that got no response")
    elif client.exhausted:
        problems.append(f"{sid}: {_NO_STEP}")
    for key in keys:
        if not _same_messages(getattr(outcome, key), result[key], captures):
            problems.append(f"{sid}: recorded {key} differ from what the transcript evaluates to")
    return outcome.not_executable_cause, problems


def verify_bundle(out: Path, root: Path) -> list[str]:
    """Return the list of problems; empty means the bundle is internally consistent, its
    claim-relevant fields follow from its transcript and declared capabilities, and it was
    produced by this exact suite."""
    try:
        return _verify(out, root)
    except work.WorkLimitExceeded as exc:
        return [f"refused: {exc}"]
    except Exception as exc:  # noqa: BLE001
        return [f"malformed bundle or transcript: {type(exc).__name__}: {str(exc)[:300]}"]


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        repeated = sorted(k for k, n in Counter(k for k, _ in pairs).items() if n > 1)
        raise ValueError(f"a key is repeated: {repeated[0]!r:.80}")
    return out


def _load(text: str) -> Any:
    """JSON that every reader takes the same way: no repeated key, no ``NaN`` or infinity."""

    def refuse(name: str) -> Any:
        raise ValueError(f"{name} is not JSON")

    return json.loads(text, object_pairs_hook=_unique_keys, parse_constant=refuse)


def _read(path: Path) -> bytes:
    if not path.is_file() or path.stat().st_size > MAX_VERIFIED_FILE_BYTES:
        raise OSError(f"not a regular file of at most {MAX_VERIFIED_FILE_BYTES} bytes")
    return path.read_bytes()


def _keys(name: str, value: Any, expected: set[str]) -> list[str]:
    if not isinstance(value, dict):
        return [f"{name} is not an object"]
    if set(value) == expected:
        return []
    extra, missing = sorted(set(value) - expected), sorted(expected - set(value))
    return [f"{name} does not hold what this suite writes (unknown: {extra!r:.120}; missing: {missing!r:.120})"]


def _layout_problems(bundle: dict[str, Any], rows: dict[str, dict[str, Any]]) -> list[str]:
    """A bundle holds only what the runner writes, so that nothing in it goes unexamined."""
    problems = _keys("the bundle", bundle, _BUNDLE_KEYS)
    for name, expected in _SECTION_KEYS.items():
        problems += _keys(name, bundle[name], expected)
    environment = bundle["environment"]
    local = bundle["run_options"]["local_detail_included"]
    if not isinstance(local, bool):
        problems.append("run_options.local_detail_included is not a boolean")
    problems += _keys("environment", environment, _ENVIRONMENT_KEYS | ({"local_detail"} if local else set()))
    if local:
        problems += _keys("environment.local_detail", environment.get("local_detail"), _LOCAL_DETAIL_KEYS)
    for sid, result in bundle["results"].items():
        problems += _keys(f"results.{sid}", result, _RESULT_KEYS)
    for sid, row in rows.items():
        problems += _keys(f"{sid}: transcript row", row, _ROW_KEYS)
        for step in row["steps"]:
            problems += _keys(f"{sid}: transcript step", step, _STEP_KEYS)
    if bundle["integrity"].get("algorithm") != "sha256":
        problems.append("integrity.algorithm is not sha256")
    if set(bundle["transcripts"]["scenario_line_sha256"]) != set(rows):
        problems.append("transcript line hashes name other scenarios than the transcript")
    if environment.get("runner") != RUNNER_NAME or environment.get("suite_version") != bundle["suite"]["version"]:
        problems.append("environment names another runner or suite version")
    return problems


def _verify(out: Path, root: Path) -> list[str]:
    problems: list[str] = []
    try:
        bundle = _load(_read(out / BUNDLE_FILE).decode("utf-8"))
    except (OSError, ValueError) as exc:
        return [f"cannot read {BUNDLE_FILE}: {exc}"]
    if bundle.get("bundle_format") != BUNDLE_FORMAT:
        problems.append(f"unknown bundle_format {bundle.get('bundle_format')!r}")
    if bundle.get("integrity", {}).get("bundle_body_sha256") != body_digest(bundle):
        problems.append("bundle body hash mismatch: the bundle was edited after it was written")
    if bundle["transcripts"]["file"] != TRANSCRIPT_FILE:
        problems.append(f"transcript file is not {TRANSCRIPT_FILE}")
    try:
        raw = _read(out / TRANSCRIPT_FILE)
    except OSError as exc:
        return problems + [f"cannot read transcripts: {exc}"]
    if suite.sha256_bytes(raw) != bundle["transcripts"]["sha256"]:
        problems.append("transcript file hash mismatch")
    seen: dict[str, str] = {}
    rows: dict[str, dict[str, Any]] = {}
    for line in raw.decode("utf-8").removesuffix("\n").split("\n"):
        row = _load(line)
        if row["scenario"] in rows:
            problems.append(f"transcript repeats {row['scenario']}")
        rows[row["scenario"]] = row
        seen[row["scenario"]] = row["status"]
        if suite.sha256_bytes(line.encode("utf-8")) != bundle["transcripts"]["scenario_line_sha256"].get(row["scenario"]):
            problems.append(f"transcript line hash mismatch for {row['scenario']}")
    results = bundle.get("results", {})
    if set(seen) != set(results):
        problems.append("transcript scenarios differ from result scenarios")
    for sid, res in results.items():
        if seen.get(sid) != res["status"]:
            problems.append(f"{sid}: result status {res['status']} differs from transcript status {seen.get(sid)}")
    recomputed: Counter = Counter(r["status"] for r in results.values())
    if {k: recomputed.get(k, 0) for k in STATUSES} != bundle["summary"]["total"]:
        problems.append("summary totals do not match per-scenario results")
    if bundle.get("claim_supporting"):
        if bundle.get("mode") != "full" or bundle.get("claim_support_blockers"):
            problems.append("claim_supporting is true although the bundle records blockers or a non-full mode")
        if any(r["status"] in (FAIL, ADAPTER_ERROR) for r in results.values()):
            problems.append("claim_supporting is true although results contain FAIL or ADAPTER-ERROR")
        if bundle.get("summary", {}).get("adapter_caused_not_executable_blockers"):
            problems.append(
                "claim_supporting is true although a mandatory scenario was not executed because the "
                "adapter did not declare a required capability"
            )
        if suite.is_prerelease(bundle["suite"]["version"]):
            problems.append("claim_supporting is true although the suite version is a pre-release")
        impl_version = bundle["adapter"]["declaration"]["implementation"].get("version")
        if version_problem(impl_version):
            problems.append("claim_supporting is true although " + version_problem(impl_version))
    unexecuted = bundle.get("summary", {}).get("mandatory_not_executable", [])
    statement = bundle.get("not_executed_statement")
    if unexecuted and not all(i in (statement or "") for i in unexecuted):
        problems.append("mandatory scenarios were not executed but the bundle does not name them")
    if bundle.get("claim_supporting") and unexecuted and not all(i in (bundle.get("claim_text") or "") for i in unexecuted):
        problems.append("claim text does not name the mandatory scenarios that were not executed")
    # Same suite? Compare with the live suite checkout.
    live = suite.check_integrity(root)
    if bundle["suite"]["version"] != suite.read_version(root):
        problems.append(f"bundle suite version {bundle['suite']['version']} != this suite {suite.read_version(root)}")
    if bundle["suite"]["integrity"]["live_sha256"] != live["live_sha256"]:
        problems.append("suite files differ from those that produced the bundle (suite hash mismatch)")
    manifest = load_manifest(root, bundle["spec"]["revision"])
    if bundle["scenario_manifest"]["scenario_set_sha256"] != suite.scenario_set_digest(root, manifest)["sha256"]:
        problems.append("scenario set differs from the one that produced the bundle")
    problems += _layout_problems(bundle, rows)
    return problems + _derived_problems(bundle, rows, root, manifest, live)


def _derived_problems(
    bundle: dict[str, Any],
    rows: dict[str, dict[str, Any]],
    root: Path,
    manifest: dict[str, Any],
    integrity: dict[str, Any],
) -> list[str]:
    """Derive the claim-relevant fields again and compare them with the recorded ones."""
    problems: list[str] = []

    def expect(name: str, recorded: Any, derived: Any) -> None:
        if suite.canonical_json(recorded) != suite.canonical_json(derived):
            problems.append(f"{name} differs from what this suite derives")

    version = suite.read_version(root)
    expect("attestation", bundle["attestation"],
           {"kind": "self-attested", "certification": "none", "statement": ATTESTATION})
    expect("suite", bundle["suite"], {
        "name": suite.read_suite(root)["name"],
        "version": version,
        "version_source": "VERSION",
        "prerelease": suite.is_prerelease(version),
        "integrity": integrity,
    })
    expect("spec", bundle["spec"], {
        "version": manifest["spec_version"],
        "revision": manifest["spec_revision_label"],
        "profile_scope": manifest["profile_scope"],
    })
    all_scenarios = load_draft22_scenarios(root, manifest)
    results = bundle["results"]
    scenarios = [s for s in all_scenarios if s["id"] in results]
    if len(scenarios) != len(results) or set(rows) != set(results):
        return problems + ["results name scenarios this suite or the transcript does not have"]
    complete = len(scenarios) == len(all_scenarios)
    expect("scenario_manifest", bundle["scenario_manifest"], {
        "path": manifest["manifest_path"],
        "scenario_count": len(scenarios),
        **{f"scenario_set_{k}": v for k, v in suite.scenario_set_digest(root, manifest).items()},
    })
    definition, fixtures_sha = suite.load_fixtures(root)
    fixtures = bundle["fixtures"]
    acknowledged = fixtures["acknowledged"]
    expect("fixtures", fixtures, {
        "sha256": fixtures_sha,
        "fixtures_version": definition.get("fixtures_version"),
        "types": sorted(definition["types"]),
        "acknowledged": acknowledged is True,
    })
    adapter = bundle["adapter"]
    capabilities = adapter["capabilities_verbatim"]
    problem = capabilities_depth_problem(capabilities) or integer_problem(capabilities)
    if problem:
        return problems + [f"adapter.capabilities_verbatim: {problem}"]
    declaration, declaration_problems = extract_declaration(capabilities, manifest)
    expect("adapter.declaration", adapter["declaration"], declaration)
    expect("adapter.declaration_problems", adapter["declaration_problems"], declaration_problems)
    expect("adapter.declaration_valid", adapter["declaration_valid"], not declaration_problems)

    per: dict[str, Any] = {}
    captures: set[str] = set()
    refused = _envelope_problems(rows, captures)
    if refused:
        return problems + refused  # nothing the runner would not have accepted is evaluated
    comparison = manifest.get("relationship_comparison", "set_with_uniqueness")
    for scenario in scenarios:
        sid = scenario["id"]
        result = results[sid]
        expect(f"{sid}: class", result["class"], scenario_class(scenario))
        cause, found = _replay(scenario, rows[sid], result, capabilities, comparison, captures, sid == max(results))
        problems += found
        per[sid] = {**result, "not_executable_cause": cause}
    problems += _local_redaction_problems(rows, results, captures)
    summary = _summary(scenarios, per)
    expect("summary", bundle["summary"], summary)

    mode = bundle["mode"]
    requested = bundle["run_options"]["diagnostic_requested"]
    if not isinstance(requested, bool):
        problems.append("run_options.diagnostic_requested is not a boolean")
    invocation = bundle["environment"].get("local_detail", {}).get("invocation", [])
    options = [str(a).split("=", 1)[0] for a in invocation]
    if any(o in _DIAGNOSTIC_OPTIONS for o in options) and requested is not True:
        problems.append("the recorded invocation asked for diagnostic mode but the run options do not")
    if any(len(o) > 2 and o not in _DIAGNOSTIC_OPTIONS and any(full.startswith(o) for full in _DIAGNOSTIC_OPTIONS)
           for o in options):
        problems.append("the recorded invocation abbreviates --diagnostic or --scenario, which the runner does not accept")
    diagnostic = requested or not complete
    expect("mode", mode, "diagnostic" if diagnostic else "full")
    blockers = claim_blockers(
        diagnostic_requested=requested,
        complete_scenario_set=complete,
        declaration_problems=declaration_problems,
        acknowledged=acknowledged is True,
        integrity=integrity,
        version=version,
        implementation=declaration["implementation"],
        summary=summary,
        results=per,
    )
    expect("claim_support_blockers", bundle["claim_support_blockers"], blockers)
    expect("claim_supporting", bundle["claim_supporting"], not blockers)
    expect("label", bundle["label"], bundle_label(not blockers, diagnostic))
    statement = not_executed_statement(
        version,
        not_executed_mandatory_by_cause(scenarios, per, NOT_EXECUTABLE_SUITE),
        not_executed_mandatory_by_cause(scenarios, per, NOT_EXECUTABLE_ADAPTER),
    )
    expect("not_executed_statement", bundle["not_executed_statement"], statement)
    claim = None
    if not blockers:
        claim = build_claim_text(
            implementation=declaration["implementation"],
            version=version,
            manifest=manifest,
            statement=statement,
            capabilities=capabilities,
            profiles=declaration["profiles_claimed"],
            results=per,
        )
    expect("claim_text", bundle["claim_text"], claim)
    return problems


__all__ = ["build_bundle", "write_bundle", "verify_bundle", "BUNDLE_FILE", "PASS", "NOT_APPLICABLE", "NOT_EXECUTABLE"]
