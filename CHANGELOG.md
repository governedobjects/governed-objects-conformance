# Changelog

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
