# Audit, redaction and diagnostics

These helpers are part of the core package and need no extra. They complement the
[event model](events.md); none of them is a confidentiality boundary for the
workload itself.

## Event sinks

`FanOutEventSink` delivers each event to several sinks and re-raises their failures
together. `RecordingEventSink` keeps the newest events up to a fixed capacity and
counts evicted ones. `RedactingEventSink` redacts string detail values before
forwarding.

::: isolattice.FanOutEventSink

::: isolattice.FanOutEventSinkConfiguration

::: isolattice.RecordingEventSink

::: isolattice.RecordingEventSinkConfiguration

::: isolattice.RedactingEventSinkConfiguration

::: isolattice.RedactingEventSink

## Audit log

`AuditLogEventSink` appends one JSON record per event to a file created with mode
`0600`. Each record contains the previous record's digest, so editing, reordering,
inserting or removing a record inside the file breaks the chain. With a key of at
least 32 bytes, digests are HMAC-SHA256 and cannot be recomputed without it.
Records are written from a bounded queue by a background task; when the queue is
full, the dropped count is written as an `audit.gap` record instead of blocking
the event loop. A write failure is raised on the next `emit` and when the sink
closes.

Removing whole records from the end of the file cannot be detected from the file
alone. Store `AuditLogSummary.last_digest` elsewhere and compare it on
verification. A partially written final line fails verification.

::: isolattice.AuditLogConfiguration

::: isolattice.AuditLogEventSink

::: isolattice.AuditLogVerification

::: isolattice.verify_audit_log

::: isolattice.AuditLogSummary

::: isolattice.AuditLogError

## Redaction

A `Redactor` finds byte spans to replace. `redact_output` redacts an output stream
while holding back at most `max_match - 1` bytes per stream, so a secret split
across chunks is still replaced and the result equals whole-buffer redaction.
Redaction only replaces exact or pattern matches: encoded, compressed or otherwise
transformed secrets pass through.

::: isolattice.RedactionRequest

::: isolattice.Redactor

::: isolattice.RedactorConfiguration

::: isolattice.OutputRedactionRequest

::: isolattice.SecretRedactorConfiguration

::: isolattice.SecretRedactor

::: isolattice.RegexRedactorConfiguration

::: isolattice.RegexRedactor

## Diagnostics

`Sandbox.diagnostics()` returns a snapshot of runtime state: the owner state,
backend, package version and, per tracked instance, active executions, pending late
cleanups, unobserved failures and cleanup failures. It contains no argv,
environment values or output.

::: isolattice.SandboxDiagnostics

::: isolattice.InstanceDiagnostics

See the runnable
[`podman_audit_log.py`](https://github.com/smuniharish/isolattice/blob/main/examples/15-observability/podman_audit_log.py)
example.
