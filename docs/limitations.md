# Limitations

The suite is experimental. The authoritative, per-requirement list of what is and is not tested is the [gap table](gap-table.md). General limits:

- **Core only.** Optional profiles are out of scope. Restoration is used only as a path to reach Core behavior.
- **Black-box, through an adapter.** The suite observes what an adapter reports. The adapter is written by the implementer and its declaration is self-declared; the suite cannot verify that the adapter is honest or that it drives the implementation it names.
- **Self-attested results.** Hash integrity detects accidental or careless edits to a bundle, not deliberate ones. Signing is not part of this suite.
- **No concurrency or clock control.** Concurrent invocation (`D22-CON-001`) and native timestamp independence (`D22-CS4-003`) are scenarios that define no assertions yet. The runner records any such scenario as NOT EXECUTABLE for every adapter, whatever it declares, and does not send its steps. They are planned for a later suite version. Single-lineage and conflict behavior is checked sequentially, so results say nothing about thread safety.
- **Process boundary.** The suite cannot prove the absence of in-process mutable aliases, and timing and other side channels are outside the disclosure checks and are not measured.
- **No interchange or wire format.** The adapter protocol is test infrastructure. Passing the suite does not demonstrate interoperability.
- **Object Versions are opaque.** The suite compares them for equality only.

## Gaps in the disclosure and claim checks

A passing result, and a verified bundle, do not exclude the following. The tags (`LIM-…`) are the names the self-tests use for these limits.

- **UUID- and timestamp-shaped values** (`LIM-SHAPED`). AUTH-DISCLOSE-001 allows a rejection to vary with request identifiers and timestamps, and the adapter protocol defines no field for them inside `caller_result`. The runner therefore treats any string there that is shaped like a UUID or a timestamp as one of these: it is not searched for protected values inside it, and invariance ignores differences in it. A value equal to a protected Object Version or string is never masked. Information encoded into such a string in any other way is not detected. Dictionary keys of these shapes are not searched inside either. Only a whole string of the shape, written with ASCII digits, is treated this way.
- **Encoded or rewritten values** (`LIM-ENCODED`). The disclosure checks look for protected values as they are written: as a value or a dictionary key, or inside text, where a protected string must not be joined to a letter, digit or underscore on either side and an Object Version number must not be joined to another digit. A protected value that is Base64- or hex-encoded, reversed, changed in case, split across several values, joined to other letters or digits, or otherwise transformed is not detected.
- **What is not searched for** (`LIM-NOT-SEARCHED`). Protected strings are the text values of the Accepted Canonical State at any depth and the types and targets of relationships. Strings shorter than three characters are not searched for. Numbers, booleans and other values in the state that are not text are not treated as protected; Object Versions are protected whether they are numbers or text.
- **Text that is not valid Unicode.** No scenario checks how an implementation treats it. An adapter's JSON parsing may replace such text before the implementation sees it (the Go reference adapter's does), so a scenario for it would need the adapter to refuse the text instead.
- **A version token grammar fitted to the history.** A declared `version_token_grammar` must match every Object Version observed in history, and it also decides which values under version-named keys count as exposed Object Versions. A grammar written narrowly enough to match only the observed history leaves other exposed values out of the lineage check.
- **Conditional scenarios are skipped when a capability is not claimed.** They are NOT APPLICABLE, which does not block a claim. This includes disclosure checks: without a restoration claim, `D22-CS2-RESTORED` does not run. The claim text names the capabilities claimed, not the scenarios skipped.
- **Values the runner sends back.** A value the runner sends back that is, or contains, protected information is exempt only if it is a real version in the history the adapter reports, so an adapter that invents history entries could still exempt such a value; the suite trusts adapter-reported history, as with other self-attested evidence.
- **ADAPTER-ERROR relabelling in an edited bundle.** A request that got no response leaves nothing in the transcript to evaluate. Someone who deletes the recorded steps of a failed scenario, labels it ADAPTER-ERROR with the runner's note and recomputes the hashes passes `--verify-bundle`. Such a bundle cannot support a claim, but it no longer shows the failure. Closing this needs a change to the bundle format, planned for a later suite version. The same is true of the note for output after the last request of a run, which verification accepts only on the last scenario.

## What bundle verification takes as recorded

`--verify-bundle` rejects an edit, with the hashes recomputed, that would leave a claim-supporting bundle, except as follows. It checks `results-bundle.json` and the transcript, not the human-readable reports.

- **Run metadata** (`LIM-RUN-METADATA`). The generation time, the adapter command and working-directory label, the runner's Python version, operating-system family and architecture, local detail, the request and startup timeouts and whether local detail was included.
- **The request for diagnostic mode** (`LIM-DIAGNOSTIC`). A default bundle records `--diagnostic` or `--scenario` only in `run_options.diagnostic_requested`. Someone who turns that off in the bundle of a diagnostic run that covered every scenario, and rewrites the fields derived from it, passes verification. A bundle that includes local detail also records the invocation, and the two must agree.
- **The declaration** (`LIM-DECLARATION`). The declared capabilities are the adapter's own statement. Verification rejects a bundle whose declared capabilities, claim text (the conditional capabilities claimed included), recorded applicability of each scenario or other derived fields disagree. A change to the declaration that affects none of these, or a declaration rewritten consistently with all of them, passes.
- **What the adapter answered** (`LIM-TRANSCRIPT`). The recorded responses, the fixture acknowledgement among them, are what was observed. An edit of a response that leaves every derived result and message the same passes, as does a transcript rewritten consistently with its results.
- **Local redaction** (`LIM-LOCAL`). A default bundle replaces a user name, host name or home directory with `<local>`, and the verifier cannot know what the value was. It accepts the label in a recorded request or result message only for a few distinct values, none of which the transcript or a result message still records. Someone who replaces every occurrence of some other word there in the same way passes verification.

## Cost of checking untrusted input

The runner and `--verify-bundle` bound what they spend on an adapter or a bundle:

- `--verify-bundle` refuses a results file or transcript over 32 MiB. A run whose results would be larger supports no claim.
- A run accepts at most 1 MiB in a response line and 8 MiB of responses, and no integer of 2^64 or more in magnitude.
- The checks whose cost can outgrow their input have a budget of 20 million work units for each scenario. Work is counted in operations, not time, so a given bundle is accepted or refused alike on every machine. A scenario that needs more ends as ADAPTER-ERROR, and neither the run nor the bundle supports a claim.

The slowest bundle found at the size limit took about 41 seconds to verify, using about 1.2 GB of memory, on one core of one development machine. That is a measurement, not a guarantee: other machines are slower or faster, and slower input may exist. For comparison, the two first-party runtimes use about 1.2 MB of transcript and under 5% of the budget.

## Adapter boundary risks

- An adapter that collapses distinct outcome classes (for example authorization failure and semantic invalidity) cannot be told apart from one that reports them honestly, unless the implementation exposes the difference; such adapters report `UNMAPPABLE` or `UNCLASSIFIED`.
- Fixture behavior is defined by the suite and implemented by the adapter through the implementation's public API. How faithfully it does so is not checked beyond what the scenarios observe.
