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

A passing result, and a verified bundle, do not exclude the following.

- **UUID- and timestamp-shaped values.** AUTH-DISCLOSE-001 allows a rejection to vary with request identifiers and timestamps, and the adapter protocol defines no field for them inside `caller_result`. The runner therefore treats any string there that is shaped like a UUID or a timestamp as one of these: it is not searched for protected values inside it, and invariance ignores differences in it. A value equal to a protected Object Version or string is never masked. Information encoded into such a string in any other way is not detected. Dictionary keys of these shapes are not searched inside either.
- **A version token grammar fitted to the history.** A declared `version_token_grammar` must match every Object Version observed in history, and it also decides which values under version-named keys count as exposed Object Versions. A grammar written narrowly enough to match only the observed history leaves other exposed values out of the lineage check.
- **Conditional scenarios are skipped when a capability is not claimed.** They are NOT APPLICABLE, which does not block a claim. This includes disclosure checks: without a restoration claim, `D22-CS2-RESTORED` does not run. The claim text names the capabilities claimed, not the scenarios skipped.
- **Values the runner sends back.** A value the runner sends back that is, or contains, protected information is exempt only if it is a real version in the history the adapter reports, so an adapter that invents history entries could still exempt such a value; the suite trusts adapter-reported history, as with other self-attested evidence.
- **ADAPTER-ERROR relabelling in an edited bundle.** A request that got no response leaves nothing in the transcript to evaluate. Someone who deletes the recorded steps of a failed scenario, labels it ADAPTER-ERROR with the runner's note and recomputes the hashes passes `--verify-bundle`. Such a bundle cannot support a claim, but it no longer shows the failure. Closing this needs a change to the bundle format, planned for a later suite version.

## Adapter boundary risks

- An adapter that collapses distinct outcome classes (for example authorization failure and semantic invalidity) cannot be told apart from one that reports them honestly, unless the implementation exposes the difference; such adapters report `UNMAPPABLE` or `UNCLASSIFIED`.
- Fixture behavior is defined by the suite and implemented by the adapter through the implementation's public API. How faithfully it does so is not checked beyond what the scenarios observe.
