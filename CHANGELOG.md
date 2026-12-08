# Changelog

## 0.3.0 (2026-12-08)

Hardening release: enforcement points, read rules, restoration governance, transactions and resource limits, with property and fuzz testing.

### Security fixes

- Setup requests that failed without affecting the claim.
- Adapter messages that were malformed, unbounded, unread or late, and could escape the checks, crash the runner or hang it.
- Protected values in caller results that were not found.
- Declared implementation names and versions that could read as claim wording.
- Explicitly selected runs that could support a claim.
- Declared version token grammars and other untrusted input with impractical checking cost.
- Bundle verification that accepted further kinds of edit.

Found through independent reviews using other AI models, and through property-based and fuzz testing.

### Behaviour changes

Claim text and eligibility:

- Claim text now opens `Implementation "<name>" version "<version>" passes`. Anything that parses claim text needs to allow for this.
- To claim, the name and version must each start with an ASCII letter or digit and use only ASCII letters, digits and `. _ + - / @ :` (no spaces or quotes). The name is at most 128 characters and the version at most 64. A redaction label in a default bundle counts in full towards the length, and a name or version that is only labels (for example a version that is only a commit hash) supports no claim.
- Any run that uses `--scenario` is diagnostic, even if it names every scenario.
- Runner options can no longer be abbreviated.

Version token grammar:

- `version_token_grammar` takes a restricted syntax: no groups, back-references, look-arounds, or lazy or possessive repetitions; a repetition only after a single character or class; at most 3 repetitions of variable length; counts at most 128; expression at most 128 characters. Tokens over 128 characters match no grammar.

Size, line, run and work limits:

- A response line is at most 1 MiB (was 8), and the responses of a run at most 8 MiB (was 64). Standard error is limited to 16 MiB per adapter process.
- `--verify-bundle` accepts results and transcript files of at most 32 MiB.
- Responses nest at most 64 deep. Integers in responses and declarations must be under 2^64 in magnitude.
- Each scenario has a checking-work budget of 20 million units. Over it, the scenario is ADAPTER-ERROR and no claim is supported.

Protocol:

- Standard output must carry protocol messages only. Any other line, including output after the last response, is a protocol error.
- Responses must be strict UTF-8 JSON, with the schema's types for observer and history fields.
- `reset` must answer `ok: true` and `ACCEPTED`, and `define_fixture_types` must answer `ok: true` and `ACCEPTED` with the digest. A failure at startup stops a full run; before a scenario it makes the scenario ADAPTER-ERROR. `capabilities` with `ok: false`, at startup or after a restart, stops any run.

Stricter disclosure checks:

- Text is searched at any depth of the accepted state.
- A text token that spells an integer is found when it comes back as a number.
- Only whole UUID and timestamp strings written with ASCII digits are treated as volatile.
- A value the runner sends back is examined inside UUID and timestamp shapes. A never-issued token must not contain an Object Version's digits: `never-0004` fails the disclosure scenarios when 4 is a protected Object Version.

Verification:

- `--verify-bundle` requires exactly the keys the suite writes, with no repeated key or `NaN`, and matching `environment` and `integrity` fields. It applies the response nesting limit to the recorded capabilities.

### Upgrade notes

- The two reference adapters need no change. Another adapter needs one only if it breaks a rule above.
- A product name with spaces cannot be claimed as written.
- An honest runtime may newly fail a disclosure scenario; see the adapter guide for what counts as protected.

### Documented limitations

See `docs/limitations.md`: the limits tagged `LIM-`, the cost of checking untrusted input, and text that is not valid Unicode.

### Known issues

- On a machine whose user or host name is a word the suite uses (for example `writer`), the default bundle does not verify.
- An adapter that exits after answering the last request of the last scenario is not recorded.

### Claims

Claims made under suite 0.2.x, or earlier, stay claims of that version. New claims name suite 0.3.0.

## 0.2.1 (2026-12-04)

Completes the security fixes in 0.2.0; an independent follow-up review found that several applied only to some entry points.

### Security fixes

- Adapter-declared and adapter-reported values that could hide a disclosure or satisfy a check.
- Values sent back by the runner that could exempt other protected information.
- Disclosure and invariance checks that did not cover dictionary keys, or that masked protected values.
- Adapter exits and changed declarations during a run that did not affect the claim.
- Bundle verification that accepted further kinds of edit.

Found through independent reviews using other AI models, and by follow-up testing.

### Behaviour changes

- Echo rule: a value the runner takes from an adapter and sends back counts as requester content only for itself, only as a single token, and, unless it is a revision in observed history, only if it holds no other protected information.
- Masking rule: a UUID- or timestamp-shaped string equal to a protected Object Version or string is no longer masked.
- Masking rule: text such as `<requester>` returned by an adapter is ordinary content in invariance checks.
- Dictionary keys in caller results are searched for protected values.
- An unusable `never_issued_version_token` or `version_token_grammar` is a declaration problem: a full run stops.
- A never-issued token that is or contains protected information fails the disclosure scenarios.
- A declared token grammar must match every Object Version observed in history.
- An adapter exit during a run, or different capabilities after a restart, is a protocol error: no claim, and the run exits with a failure.
- `--verify-bundle` checks response envelopes, message and note text, ADAPTER-ERROR evidence, redaction labels and the recorded diagnostic request.
- Bundles have a new field, `run_options.diagnostic_requested`. Bundles produced by suite 0.2.0 do not verify with suite 0.2.1.

### New documented limitations

See `docs/limitations.md`.

- UUID- and timestamp-shaped values can carry encoded information.
- A version token grammar fitted to the observed history narrows the lineage check.
- Conditional scenarios are skipped when their capability is not claimed, including the disclosure scenario `D22-CS2-RESTORED`; a claim is still possible.
- Values the runner sends back rely on adapter-reported history, so invented history entries could exempt such a value.
- A failed scenario whose recorded steps are deleted and relabelled ADAPTER-ERROR still verifies. No claim is possible from such a bundle; closing this needs a bundle format change.

### Known issues

- On a machine whose user or host name is a word the suite uses (for example `writer`), the default bundle does not verify. This was already so in 0.2.0; 0.2.1 reports more problems for such a bundle.
- An adapter that exits after answering the last request of the last scenario is not recorded.

### Claims

Claims made under suite 0.1.0 or 0.2.0 stay claims of that version. New claims name suite 0.2.1.

## 0.2.0 (2026-12-04)

### Security fixes

- Suite checks that could be satisfied by adapter-supplied values.
- Adapter responses that were not checked against the requests they answered.
- Bundle verification that did not derive results and claim fields again.
- Claim text that did not state SHOULD deviations or that declared profiles were untested.

Found through independent reviews using other AI models, and by follow-up testing.

### Behaviour changes

- In disclosure checks, only what the runner itself sent counts as supplied by the requester. An adapter's `native_request` is recorded for diagnosis only. An adapter that returns names or values of its own in a denial can now fail.
- Every adapter response must be a JSON object that matches its request. After a protocol error the remaining scenarios run on a restarted adapter, the bundle and reports are written as evidence, and the run exits with a failure.
- `--verify-bundle` evaluates the transcript again and derives the results and claim fields from it. Bundles produced by suite 0.1.0 do not verify with suite 0.2.0.
- The claim text names SHOULD deviations and marks declared profiles as untested.
- The two scenarios the suite cannot yet execute are now described as planned for a later suite version.

### Claims

Claims made under suite 0.1.0 stay 0.1.0 claims. New claims name suite 0.2.0.
