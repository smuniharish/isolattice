"""Strict JSON encoding of the models exchanged by the remote protocol.

Decoding rebuilds every value through the validating model constructors and rejects
unknown or missing fields, so a peer can never smuggle an unchecked value in.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import TYPE_CHECKING, Literal, cast

from ..models import (
    BackendReport,
    Capability,
    CapabilityEvidence,
    CapabilityState,
    EgressRule,
    ExecutionRequest,
    NetworkAccess,
    ResourceBudget,
    ResourceUsage,
    SandboxPolicy,
    TerminationPolicy,
    TerminationReport,
    TransportProtocol,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

PROTOCOL_VERSION = 1
ID = re.compile(r"[0-9a-f]{32}")
IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9_-]{16,128}")
MAX_NOTE_LENGTH = 4096
TICKET_HEADER = "X-Isolattice-Attach-Ticket"
CHUNK_SIZE = 65536
# aiohttp refuses a message whose size equals its limit, so allow headroom.
MAX_FRAME = CHUNK_SIZE + 16
CHANNEL_STDIN = 0
CHANNEL_STDOUT = 1
CHANNEL_STDERR = 2
CHANNEL_STDIN_EOF = 3
CHANNEL_EXIT = 4
CHANNEL_FAILED = 5
# Attach helper environment and exit codes; the ticket never appears in argv.
ATTACH_URL = "ISOLATTICE_REMOTE_ATTACH_URL"
ATTACH_TICKET = "ISOLATTICE_REMOTE_ATTACH_TICKET"
ATTACH_STDIN = "ISOLATTICE_REMOTE_ATTACH_STDIN"
ATTACH_CA_FILE = "ISOLATTICE_REMOTE_ATTACH_CA_FILE"
ATTACH_CERTIFICATE = "ISOLATTICE_REMOTE_ATTACH_CERTIFICATE"
ATTACH_KEY = "ISOLATTICE_REMOTE_ATTACH_KEY"
ATTACH_EXITED = 0
ATTACH_LOST = 3
ATTACH_FAILED = 4
# Checkpoint archives move outside the JSON API, bounded like local artifacts.
DIGEST_HEADER = "X-Isolattice-Sha256"
MAX_ARTIFACT_BYTES = 16 * 1024**3
SHA256 = re.compile(r"[0-9a-f]{64}")
MAX_ENVIRONMENT_ENTRIES = 32
RESTORED_ARGV = "isolattice-restored-checkpoint"

type JSON = dict[str, object]


class WireError(ValueError):
    """A peer sent a value that does not match the protocol schema."""


def file_digest(path: Path) -> tuple[int, str]:
    """Return the size and SHA-256 of a file; blocking, run it in a thread."""
    with path.open("rb") as handle:
        return path.stat().st_size, hashlib.file_digest(handle, "sha256").hexdigest()


def digest(value: object) -> str:
    """Return the SHA-256 digest of a canonical JSON encoding."""
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def identifier(value: object, context: str) -> str:
    if not isinstance(value, str) or ID.fullmatch(value) is None:
        raise WireError(f"{context} must be 32 lowercase hexadecimal characters")
    return value


def fields(value: object, context: str, *names: str) -> JSON:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise WireError(f"{context} must be a JSON object")
    data = cast("JSON", value)
    if set(data) != set(names):
        raise WireError(f"{context} must have exactly the fields {', '.join(sorted(names))}")
    return data


def _integer(value: object, name: str) -> int:
    if type(value) is not int:
        raise WireError(f"{name} must be an integer")
    return value


def _optional_integer(value: object, name: str) -> int | None:
    return None if value is None else _integer(value, name)


def _number(value: object, name: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(cast("float", value)):
        raise WireError(f"{name} must be a finite number")
    return float(cast("float", value))


def _optional_number(value: object, name: str) -> float | None:
    return None if value is None else _number(value, name)


def _boolean(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise WireError(f"{name} must be a boolean")
    return value


def string(value: object, name: str, limit: int = MAX_NOTE_LENGTH) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise WireError(f"{name} must be a string of at most {limit} characters")
    return value


def _list(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise WireError(f"{name} must be a list")
    return cast("list[object]", value)


def _enum[E](kind: Callable[[str], E], value: object, name: str) -> E:
    try:
        return kind(string(value, name, 64))
    except ValueError as error:
        raise WireError(f"{name} has an unknown value") from error


def _build[T](factory: Callable[[], T], context: str) -> T:
    try:
        return factory()
    except WireError:
        raise
    except (TypeError, ValueError) as error:
        raise WireError(f"invalid {context}: {error}") from error


def encode_termination_policy(policy: TerminationPolicy) -> JSON:
    return {
        "attempts": policy.attempts,
        "graceful_timeout": policy.graceful_timeout,
        "force_timeout": policy.force_timeout,
        "verification_interval": policy.verification_interval,
        "retry_delay": policy.retry_delay,
        "total_timeout": policy.total_timeout,
        "cleanup_deadline": policy.cleanup_deadline,
    }


def decode_termination_policy(value: object) -> TerminationPolicy:
    data = fields(value, "termination policy", *encode_termination_policy(TerminationPolicy()))
    return _build(
        lambda: TerminationPolicy(
            attempts=_integer(data["attempts"], "attempts"),
            graceful_timeout=_number(data["graceful_timeout"], "graceful_timeout"),
            force_timeout=_number(data["force_timeout"], "force_timeout"),
            verification_interval=_number(data["verification_interval"], "verification_interval"),
            retry_delay=_number(data["retry_delay"], "retry_delay"),
            total_timeout=_number(data["total_timeout"], "total_timeout"),
            cleanup_deadline=_number(data["cleanup_deadline"], "cleanup_deadline"),
        ),
        "termination policy",
    )


def _encode_rule(rule: EgressRule) -> JSON:
    return {"cidr": rule.cidr, "ports": list(rule.ports), "protocol": rule.protocol.value}


def _decode_rule(value: object) -> EgressRule:
    data = fields(value, "egress rule", "cidr", "ports", "protocol")
    return _build(
        lambda: EgressRule(
            string(data["cidr"], "cidr", 64),
            ports=tuple(_integer(port, "port") for port in _list(data["ports"], "ports")),
            protocol=_enum(TransportProtocol, data["protocol"], "protocol"),
        ),
        "egress rule",
    )


def _encode_budget(budget: ResourceBudget | None) -> JSON | None:
    if budget is None:
        return None
    return {
        "memory_bytes": budget.memory_bytes,
        "cpu_cores": budget.cpu_cores,
        "process_limit": budget.process_limit,
    }


def _decode_budget(value: object) -> ResourceBudget | None:
    if value is None:
        return None
    data = fields(value, "instance budget", "memory_bytes", "cpu_cores", "process_limit")
    return _build(
        lambda: ResourceBudget(
            memory_bytes=_optional_integer(data["memory_bytes"], "memory_bytes"),
            cpu_cores=_optional_number(data["cpu_cores"], "cpu_cores"),
            process_limit=_optional_integer(data["process_limit"], "process_limit"),
        ),
        "instance budget",
    )


def encode_policy(policy: SandboxPolicy) -> JSON:
    return {
        "network": policy.network.value,
        "egress_allowlist": [_encode_rule(rule) for rule in policy.egress_allowlist],
        "read_only_root": policy.read_only_root,
        "memory_bytes": policy.memory_bytes,
        "cpu_cores": policy.cpu_cores,
        "process_limit": policy.process_limit,
        "instance_budget": _encode_budget(policy.instance_budget),
        "scratch_bytes": policy.scratch_bytes,
        "scratch_inodes": policy.scratch_inodes,
        "workspace": policy.workspace,
        "workspace_bytes": policy.workspace_bytes,
        "required_capabilities": [item.value for item in policy.required_capabilities],
        "execution_timeout": policy.execution_timeout,
        "startup_timeout": policy.startup_timeout,
        "max_concurrent_executions": policy.max_concurrent_executions,
        "output_queue_chunks": policy.output_queue_chunks,
        "stdout_limit": policy.stdout_limit,
        "stderr_limit": policy.stderr_limit,
        "termination": encode_termination_policy(policy.termination),
    }


def decode_policy(value: object) -> SandboxPolicy:
    data = fields(value, "policy", *encode_policy(SandboxPolicy()))
    rules = _list(data["egress_allowlist"], "egress_allowlist")
    required = _list(data["required_capabilities"], "required_capabilities")
    if len(rules) > 256 or len(required) > 64:
        raise WireError("a policy has too many entries")
    return _build(
        lambda: SandboxPolicy(
            network=_enum(NetworkAccess, data["network"], "network"),
            egress_allowlist=tuple(_decode_rule(rule) for rule in rules),
            read_only_root=_boolean(data["read_only_root"], "read_only_root"),
            memory_bytes=_optional_integer(data["memory_bytes"], "memory_bytes"),
            cpu_cores=_optional_number(data["cpu_cores"], "cpu_cores"),
            process_limit=_optional_integer(data["process_limit"], "process_limit"),
            instance_budget=_decode_budget(data["instance_budget"]),
            scratch_bytes=_optional_integer(data["scratch_bytes"], "scratch_bytes"),
            scratch_inodes=_optional_integer(data["scratch_inodes"], "scratch_inodes"),
            workspace=_boolean(data["workspace"], "workspace"),
            workspace_bytes=_optional_integer(data["workspace_bytes"], "workspace_bytes"),
            required_capabilities=tuple(
                _enum(Capability, item, "required capability") for item in required
            ),
            execution_timeout=_number(data["execution_timeout"], "execution_timeout"),
            startup_timeout=_number(data["startup_timeout"], "startup_timeout"),
            max_concurrent_executions=_integer(
                data["max_concurrent_executions"], "max_concurrent_executions"
            ),
            output_queue_chunks=_integer(data["output_queue_chunks"], "output_queue_chunks"),
            stdout_limit=_integer(data["stdout_limit"], "stdout_limit"),
            stderr_limit=_integer(data["stderr_limit"], "stderr_limit"),
            termination=decode_termination_policy(data["termination"]),
        ),
        "policy",
    )


def encode_request(request: ExecutionRequest) -> JSON:
    """Encode a request; stdin bytes are streamed separately, only their presence is sent."""
    return {
        "argv": list(request.argv),
        "stdin": request.stdin is not None,
        "environment": dict(request.environment),
        "cwd": request.cwd,
        "timeout": request.timeout,
    }


def decode_request(value: object) -> ExecutionRequest:
    data = fields(value, "request", "argv", "stdin", "environment", "cwd", "timeout")
    argv = _list(data["argv"], "argv")
    environment = data["environment"]
    if not isinstance(environment, dict):
        raise WireError("environment must be a JSON object")
    if len(argv) > 4096 or len(environment) > 4096:
        raise WireError("a request has too many arguments or environment variables")
    return _build(
        lambda: ExecutionRequest(
            argv=tuple(string(item, "argument", 1 << 20) for item in argv),
            stdin=b"" if _boolean(data["stdin"], "stdin") else None,
            environment={
                string(key, "environment name", 4096): string(item, "environment value", 1 << 20)
                for key, item in cast("Mapping[object, object]", environment).items()
            },
            cwd=string(data["cwd"], "cwd"),
            timeout=_optional_number(data["timeout"], "timeout"),
        ),
        "request",
    )


def encode_report(report: TerminationReport) -> JSON:
    return {
        "boundary_id": report.boundary_id,
        "attempts": report.attempts,
        "observations": report.observations,
        "state": report.state,
        "resources_released": report.resources_released,
        "notes": list(report.notes),
    }


def decode_report(value: object) -> TerminationReport:
    data = fields(
        value,
        "termination report",
        "boundary_id",
        "attempts",
        "observations",
        "state",
        "resources_released",
        "notes",
    )
    state = data["state"]
    if state not in ("terminated", "non_empty", "unknown"):
        raise WireError("termination state has an unknown value")
    notes = _list(data["notes"], "notes")
    if len(notes) > 64:
        raise WireError("a termination report has too many notes")
    return TerminationReport(
        boundary_id=string(data["boundary_id"], "boundary_id", 256),
        attempts=_integer(data["attempts"], "attempts"),
        observations=_integer(data["observations"], "observations"),
        state=cast("Literal['terminated', 'non_empty', 'unknown']", state),
        resources_released=_boolean(data["resources_released"], "resources_released"),
        notes=tuple(string(note, "note") for note in notes),
    )


def encode_backend_report(report: BackendReport) -> JSON:
    return {
        "name": report.name,
        "available": report.available,
        "capabilities": {
            capability.value: {"state": evidence.state.value, "detail": evidence.detail}
            for capability, evidence in report.capabilities.items()
        },
        "limitations": list(report.limitations),
        "error": report.error,
    }


def decode_backend_report(value: object) -> BackendReport:
    data = fields(
        value, "backend report", "name", "available", "capabilities", "limitations", "error"
    )
    capabilities = data["capabilities"]
    if not isinstance(capabilities, dict):
        raise WireError("capabilities must be a JSON object")
    evidence: dict[Capability, CapabilityEvidence] = {}
    for name, item in cast("Mapping[object, object]", capabilities).items():
        entry = fields(item, "capability evidence", "state", "detail")
        evidence[_enum(Capability, name, "capability")] = CapabilityEvidence(
            _enum(CapabilityState, entry["state"], "capability state"),
            string(entry["detail"], "capability detail"),
        )
    limitations = _list(data["limitations"], "limitations")
    if len(limitations) > 64:
        raise WireError("a backend report has too many limitations")
    error = data["error"]
    return BackendReport(
        name=string(data["name"], "name", 64),
        available=_boolean(data["available"], "available"),
        capabilities=evidence,
        limitations=tuple(string(item, "limitation") for item in limitations),
        error=None if error is None else string(error, "error"),
    )


def encode_usage(usage: ResourceUsage) -> JSON:
    return {
        "memory_bytes": usage.memory_bytes,
        "memory_peak_bytes": usage.memory_peak_bytes,
        "cpu_seconds": usage.cpu_seconds,
        "processes": usage.processes,
        "observed_at": usage.observed_at,
    }


def decode_usage(value: object) -> ResourceUsage:
    data = fields(value, "resource usage", *encode_usage(ResourceUsage()))
    return _build(
        lambda: ResourceUsage(
            memory_bytes=_optional_integer(data["memory_bytes"], "memory_bytes"),
            memory_peak_bytes=_optional_integer(data["memory_peak_bytes"], "memory_peak_bytes"),
            cpu_seconds=_optional_number(data["cpu_seconds"], "cpu_seconds"),
            processes=_optional_integer(data["processes"], "processes"),
            observed_at=_number(data["observed_at"], "observed_at"),
        ),
        "resource usage",
    )


def decode_environment(value: object) -> dict[str, str]:
    """Decode a checkpoint environment record; the manifest validates it again."""
    if not isinstance(value, dict):
        raise WireError("environment must be a JSON object")
    items = cast("Mapping[object, object]", value)
    if len(items) > MAX_ENVIRONMENT_ENTRIES:
        raise WireError("an environment record has too many entries")
    return {
        string(name, "environment key", 64): string(item, "environment value", 256)
        for name, item in items.items()
    }
