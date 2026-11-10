---
name: macos-sandbox-security
description: "Use for the macOS Seatbelt backend, its launcher, profile, process identity or filesystem and network guarantees."
---

# macOS sandbox security

Read [macOS backend](../../../docs/backends/macos.md), the code in
`src/isolattice/backends/macos.py` and `_macos_helper.py`, and
[threat model](../../../docs/architecture/17-security-threat-model.md).

## Workflow

1. Keep the profile deny-default; quote and validate every path (canonical
   `/private/...` paths, no quotes, backslashes or control characters).
2. Keep `process-fork` denied: the single-process boundary, PID plus start-time
   identity and verified termination depend on it.
3. Extend the launcher's self-probe for every new denial or allowance, so
   discovery fails closed when a macOS release changes Seatbelt behaviour.
4. Never kill by PID alone; check the recorded start time first.
5. Run `tests/integration/test_macos_backend.py` on every hosted macOS image
   (the `live-macos` CI job) and read denials with
   `log show --predicate 'subsystem == "com.apple.sandbox.reporting"'`.
6. Update capabilities, limitations, docs and examples together.

Seatbelt is private and undocumented; only probed behaviour counts.
Never use process groups, direct-child exit or undocumented API assumptions as
portable security claims. Do not silently switch to a container/remote service.

Done means honest capabilities and qualified evidence, or explicit unsupported
status with actionable limitations; no pretend native implementation.
