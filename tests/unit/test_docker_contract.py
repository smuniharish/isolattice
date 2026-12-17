"""Platform-independent contract tests for the Docker API adapter."""

import asyncio
import copy
import dataclasses
import json
from collections.abc import Callable
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from isolattice import (
    Capability,
    CapabilityState,
    DockerBackend,
    DockerBackendConfiguration,
    ExecutionRequest,
    ResourceBudget,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxExecutionError,
    SandboxPolicy,
    TerminationReport,
    TerminationVerificationError,
)
from isolattice.backend import (
    Boundary,
    BoundaryTerminationRequest,
    ExitCodeRequest,
    PreparationRequest,
    RecoverableReconciliationRequest,
    RecoveryBoundary,
    RecoveryResource,
    RecoveryState,
)
from isolattice.backends import _bootstrap, docker

IMAGE_ID = "a" * 64
SANDBOX = "b" * 32
EXECUTION = "c" * 32


def engine(*, podman: bool = True) -> docker._Engine:
    return docker._Engine(
        executable="docker",
        host="unix:///run/docker.sock",
        command_timeout=5,
        image_id=IMAGE_ID,
        image_environment=("PATH=/usr/bin:/bin",),
        rootless=False,
        cgroup_v2=True,
        server="Podman Engine 6.1.4" if podman else "Docker Engine 29.0.0",
    )


def test_unavailable_report_supports_nothing() -> None:
    report = docker._report(False, "unreachable")
    assert not report.available
    assert report.error == "unreachable"
    assert set(report.capabilities) == set(Capability)
    assert {evidence.state for evidence in report.capabilities.values()} == {
        CapabilityState.UNSUPPORTED
    }


def test_instance_cleanup_retries_after_a_transient_engine_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check() -> None:
        session = docker._DockerSession(
            engine(podman=False), docker._Limits(), scratch_bytes=None, sandbox_id=SANDBOX
        )
        session._volume = "owned-volume"
        attempts = 0

        async def remove_helpers() -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise SandboxBackendError("engine unavailable")

        async def remove_volume() -> None:
            return None

        monkeypatch.setattr(session, "_remove_helpers", remove_helpers)
        monkeypatch.setattr(session, "_remove_volume", remove_volume)
        with pytest.raises(SandboxBackendError, match="engine unavailable"):
            await session.close()
        await session.close()
        await session.close()
        assert attempts == 2

    asyncio.run(check())


@pytest.mark.parametrize(
    "problem",
    [
        "none",
        "gone",
        "replacement",
        "wrong-owner",
        "missing",
        "pending",
        "engine",
        "volume",
        "renamed-volume",
        "wrong-volume-type",
        "image-intent",
        "inspection-failure",
    ],
)
def test_durable_recovery_refuses_ambiguous_docker_resources(
    monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    target = DockerBackend(DockerBackendConfiguration(host="unix:///configured", image="image"))
    identifier = "d" * 64
    replacement = "e" * 64
    name = f"isolattice-{SANDBOX}-{EXECUTION}"
    volume = f"isolattice-{SANDBOX}-workspace"
    resources = [RecoveryResource("docker-engine", target._endpoint_fingerprint(), "engine-id")]
    if problem == "image-intent":
        resources.append(RecoveryResource("image-intent", "snapshot"))
    evidence: RecoveryState | None = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        True,
        tuple(resources),
        (
            RecoveryBoundary(EXECUTION)
            if problem == "pending"
            else RecoveryBoundary(EXECUTION, "container", name, identifier),
        ),
    )
    if problem == "missing":
        evidence = None
    terminated: list[str] = []

    async def probe(self: DockerBackend) -> docker._Engine:
        identity = "other-engine" if problem == "engine" else "engine-id"
        return dataclasses.replace(engine(podman=False), daemon_id=identity)

    async def invoke(
        _: docker._Engine, operation: str, *args: str, **kwargs: object
    ) -> tuple[bytes, int]:
        if operation == "owned volume listing":
            return (volume.encode() if problem in ("volume", "wrong-volume-type") else b""), 0
        if operation == "volume inspection":
            return json.dumps(
                {
                    "Name": volume,
                    "Driver": "different" if problem == "wrong-volume-type" else "local",
                    "Scope": "local",
                    "Labels": {docker._OWNER_LABEL: SANDBOX},
                }
            ).encode(), 0
        if operation == "owned volume recovery listing":
            return (b"renamed-volume" if problem == "renamed-volume" else b""), 0
        if operation == "owned image listing":
            return b"", 0
        if operation == "owned container recovery listing":
            if problem == "inspection-failure":
                raise SandboxBackendError("injected inspection failure")
            value = (
                b""
                if problem == "gone"
                else (replacement.encode() if problem == "replacement" else identifier.encode())
            )
            return value, 0
        assert operation == "container inspection"
        return json.dumps(
            {
                "Id": identifier,
                "Name": f"/{name}",
                "Config": {
                    "Labels": {
                        docker._OWNER_LABEL: "other" if problem == "wrong-owner" else SANDBOX,
                        docker._EXECUTION_LABEL: EXECUTION,
                    }
                },
            }
        ).encode(), 0

    async def terminate(self: object, request: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = request.boundary
        terminated.append(boundary.boundary_id)
        return TerminationReport(boundary.boundary_id, 1, 2, "terminated", True)

    monkeypatch.setattr(DockerBackend, "_probe", probe)
    monkeypatch.setattr(docker, "_invoke", invoke)
    monkeypatch.setattr(docker._DockerSession, "terminate", terminate)
    if problem in ("none", "gone"):
        reports = asyncio.run(
            target.reconcile_recoverable(
                RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, evidence)
            )
        )
        assert len(reports) == 1
        assert terminated == [identifier]
    else:
        with pytest.raises((SandboxBackendError, TerminationVerificationError)):
            asyncio.run(
                target.reconcile_recoverable(
                    RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, evidence)
                )
            )
        assert terminated == []


@pytest.mark.parametrize(
    "problem", ["no-allocation", "volume-released", "volume-present", "volume-intent", "boundary"]
)
def test_unprepared_docker_recovery_reconciles_only_confirmed_evidence(
    monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    target = DockerBackend(DockerBackendConfiguration(host="unix:///configured", image="image"))
    volume = f"isolattice-{SANDBOX}-workspace"
    resources = [RecoveryResource("docker-engine", target._endpoint_fingerprint(), "engine-id")]
    if problem != "no-allocation":
        resources.append(RecoveryResource("volume-intent", volume))
    if problem in ("volume-released", "volume-present"):
        resources.append(RecoveryResource("volume", volume))
    evidence = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        False,
        tuple(resources),
        (
            (
                RecoveryBoundary(
                    EXECUTION, "container", f"isolattice-{SANDBOX}-{EXECUTION}", "d" * 64
                ),
            )
            if problem == "boundary"
            else ()
        ),
    )
    operations: list[str] = []

    async def probe(self: DockerBackend) -> docker._Engine:
        operations.append("probe")
        return dataclasses.replace(engine(podman=False), daemon_id="engine-id")

    async def invoke(
        _: docker._Engine, operation: str, *args: str, **kwargs: object
    ) -> tuple[bytes, int]:
        operations.append(operation)
        if operation == "owned volume listing":
            return (volume.encode() if problem == "volume-present" else b""), 0
        if operation == "volume inspection":
            return json.dumps(
                {
                    "Name": volume,
                    "Driver": "local",
                    "Scope": "local",
                    "Labels": {docker._OWNER_LABEL: SANDBOX},
                }
            ).encode(), 0
        assert operation in (
            "owned volume recovery listing",
            "owned image listing",
            "owned container recovery listing",
        )
        return b"", 0

    monkeypatch.setattr(DockerBackend, "_probe", probe)
    monkeypatch.setattr(docker, "_invoke", invoke)
    reconcile = target.reconcile_recoverable(
        RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, evidence)
    )
    if problem in ("no-allocation", "volume-released"):
        assert asyncio.run(reconcile) == ()
        # Without an allocation intent nothing was requested, so the engine is not contacted.
        assert (operations == []) is (problem == "no-allocation")
    else:
        with pytest.raises(TerminationVerificationError):
            asyncio.run(reconcile)
    assert not any("removal" in operation for operation in operations)


@pytest.mark.parametrize("failure", ["error", "unknown", "wrong-identity", "unreleased"])
def test_reconcile_retains_instance_resources_until_container_release_is_verified(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    attempts = 0
    identifier = "a" * 64

    async def probe(self: DockerBackend) -> docker._Engine:
        return dataclasses.replace(engine(podman=False), daemon_id="engine-id")

    async def invoke(
        _: docker._Engine, operation: str, *args: str, **kwargs: object
    ) -> tuple[bytes, bytes]:
        if operation in (
            "owned volume listing",
            "owned volume recovery listing",
            "owned image listing",
        ):
            return b"", b""
        if operation == "owned container recovery listing":
            return identifier.encode(), b""
        assert operation == "container inspection"
        inspection = {
            "Id": identifier,
            "Name": f"/isolattice-{SANDBOX}-{EXECUTION}",
            "Config": {
                "Labels": {docker._OWNER_LABEL: SANDBOX, docker._EXECUTION_LABEL: EXECUTION}
            },
        }
        return json.dumps(inspection).encode(), b""

    async def terminate(self: object, request: BoundaryTerminationRequest, /) -> TerminationReport:
        boundary = request.boundary
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if failure == "unknown":
                return TerminationReport(boundary.boundary_id, 1, 1, "unknown", False)
            if failure == "wrong-identity":
                return TerminationReport("different-boundary", 1, 2, "terminated", True)
            if failure == "unreleased":
                return TerminationReport(boundary.boundary_id, 1, 2, "terminated", False)
            raise TerminationVerificationError("injected unknown container state")
        return TerminationReport(boundary.boundary_id, 1, 2, "terminated", True)

    monkeypatch.setattr(DockerBackend, "_probe", probe)
    monkeypatch.setattr(docker, "_invoke", invoke)
    monkeypatch.setattr(docker._DockerSession, "terminate", terminate)
    target = DockerBackend(DockerBackendConfiguration(host="h", image="i"))
    evidence = RecoveryState(
        f"{type(target).__module__}:{type(target).__qualname__}",
        "ab" * 32,
        True,
        (RecoveryResource("docker-engine", target._endpoint_fingerprint(), "engine-id"),),
        (
            RecoveryBoundary(
                EXECUTION, "container", f"isolattice-{SANDBOX}-{EXECUTION}", identifier
            ),
        ),
    )
    with pytest.raises(TerminationVerificationError):
        asyncio.run(
            target.reconcile_recoverable(
                RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, evidence)
            )
        )
    reports = asyncio.run(
        target.reconcile_recoverable(
            RecoverableReconciliationRequest(SANDBOX, SandboxPolicy().termination, evidence)
        )
    )
    assert len(reports) == 1
    assert reports[0].resources_released
    assert attempts == 2


def test_available_report_never_claims_isolation_or_unimplemented_features() -> None:
    report = docker._report(True, engine=engine())
    states = {name: evidence.state for name, evidence in report.capabilities.items()}
    for capability in (
        Capability.FILESYSTEM_ISOLATION,
        Capability.NETWORK_ISOLATION,
        Capability.PROCESS_ISOLATION,
        Capability.VERIFIED_TERMINATION,
        Capability.ENVIRONMENT_ISOLATION,
        Capability.DISK_LIMIT,
    ):
        assert states[capability] is CapabilityState.LIMITED
    for capability in (
        Capability.WORKSPACE,
        Capability.SNAPSHOTS,
        Capability.CHECKPOINTS,
        Capability.INSTANCE_LIMITS,
    ):
        assert states[capability] is CapabilityState.UNSUPPORTED
    assert report.limitations[0].startswith("Containers share the host kernel")
    assert "Docker API served by Podman Engine 6.1.4; rootful engine." in report.limitations


def test_limits_need_cgroup_v2() -> None:
    unverified = docker._report(
        True, engine=docker._Engine("d", "h", 1, IMAGE_ID, (), True, False, "x")
    )
    for capability in (Capability.MEMORY_LIMIT, Capability.CPU_LIMIT, Capability.PROCESS_LIMIT):
        assert unverified.capabilities[capability].state is CapabilityState.UNSUPPORTED


@given(st.integers(min_value=1000, max_value=10**12))
def test_exact_cpu_quotas_round_trip(quota: int) -> None:
    cores = float(Decimal(quota) / 100000)
    if Decimal(str(cores)) * 100000 == quota:
        assert docker._cpu_quota(cores) == quota


@given(st.floats(min_value=1e-9, max_value=0.0099, allow_nan=False))
def test_tiny_cpu_budgets_are_rejected(cores: float) -> None:
    with pytest.raises(SandboxCapabilityError):
        docker._cpu_quota(cores)


@given(
    st.sampled_from(["host", "image"]),
    st.one_of(st.just(""), st.text(min_size=1).map(lambda text: "-" + text)),
)
def test_constructor_requires_explicit_values(field: str, value: str) -> None:
    arguments = {"host": "unix:///run/docker.sock", "image": "alpine:3.22", field: value}
    with pytest.raises(ValueError, match=f"{field} must be a nonempty explicit value"):
        DockerBackend(DockerBackendConfiguration(host=arguments["host"], image=arguments["image"]))


def test_allow_rootful_must_be_a_bool() -> None:
    with pytest.raises(TypeError):
        DockerBackend(DockerBackendConfiguration(host="h", image="i", allow_rootful=1))  # pyrefly: ignore[bad-argument-type]


@pytest.mark.parametrize(
    "policy",
    [
        SandboxPolicy(instance_budget=ResourceBudget(memory_bytes=2**26)),
        SandboxPolicy(required_capabilities=(Capability.MEMORY_LIMIT,)),
        SandboxPolicy(memory_bytes=1024),
        SandboxPolicy(workspace=True, workspace_bytes=1 << 20),
    ],
)
def test_unsupported_policies_are_rejected_before_contacting_the_engine(
    policy: SandboxPolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def forbidden(self: DockerBackend) -> docker._Engine:
        raise AssertionError("the engine must not be contacted")

    monkeypatch.setattr(DockerBackend, "_probe", forbidden)
    backend = DockerBackend(
        DockerBackendConfiguration(host="unix:///run/docker.sock", image="alpine:3.22")
    )
    with pytest.raises(SandboxCapabilityError):
        asyncio.run(backend.prepare(PreparationRequest(policy, SANDBOX)))


@pytest.mark.parametrize(
    "capability",
    [Capability.FILESYSTEM_ISOLATION, Capability.WORKSPACE, Capability.SNAPSHOTS],
)
def test_required_limited_capabilities_fail_closed(
    capability: Capability, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def probe(self: DockerBackend) -> docker._Engine:
        return engine()

    monkeypatch.setattr(DockerBackend, "_probe", probe)
    workspace = capability in (Capability.WORKSPACE, Capability.SNAPSHOTS)
    policy = SandboxPolicy(
        workspace=workspace,
        required_capabilities=(capability,),
    )
    with pytest.raises(SandboxCapabilityError):
        asyncio.run(
            DockerBackend(DockerBackendConfiguration(host="h", image="i")).prepare(
                PreparationRequest(policy, SANDBOX)
            )
        )


@pytest.mark.parametrize("podman", [True, False])
def test_inode_caps_are_rejected_on_podmans_docker_api(
    podman: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def probe(self: DockerBackend) -> docker._Engine:
        return engine(podman=podman)

    monkeypatch.setattr(DockerBackend, "_probe", probe)
    policy = SandboxPolicy(scratch_bytes=1024 * 1024, scratch_inodes=16)
    prepare = DockerBackend(DockerBackendConfiguration(host="h", image="i")).prepare(
        PreparationRequest(policy, SANDBOX)
    )
    if podman:
        with pytest.raises(SandboxCapabilityError, match="inode count"):
            asyncio.run(prepare)
    else:
        session = asyncio.run(prepare)
        assert isinstance(session, docker._DockerSession)
        assert session._scratch_inodes == 16


def test_kernel_prelude_checks_every_isolation_signal() -> None:
    script = _bootstrap.KernelChecks(
        uid=65534, gid=65534, memory_bytes=2**26, cpu_quota=25000, process_limit=8
    ).script()
    for fragment in (
        "CapInh|CapPrm|CapEff|CapBnd|CapAmb",
        'NoNewPrivs) [ "$value" = 1 ]',
        'Seccomp) [ "$value" = 2 ]',
        "65534[[:space:]]65534[[:space:]]65534[[:space:]]65534",
        '[ "$seen" = 9 ]',
        f"-le {2**26}",
        "memory.swap.max",
        '"25000 100000"',
        '[ "$value" = "8" ]',
    ):
        assert fragment in script
    assert script.rstrip().endswith('exec "$@"')


@given(st.lists(st.text(alphabet=st.characters(blacklist_characters="\0"), min_size=1), min_size=1))
def test_prelude_passes_argv_verbatim_after_the_marker(argv: list[str]) -> None:
    wrapped = _bootstrap.command(_bootstrap.KernelChecks(uid=1, gid=1), argv, EXECUTION)
    assert wrapped[0] == "/bin/sh"
    assert wrapped[1] == "-c"
    assert wrapped[4] == f"{_bootstrap.READY_PREFIX}{EXECUTION}"
    assert list(wrapped[5:]) == argv


def valid_inspection(
    session: docker._DockerSession, request: ExecutionRequest
) -> dict[str, object]:
    command = _bootstrap.command(session._limits.checks(), request.argv, EXECUTION)
    environment = ["PATH=/usr/bin:/bin", "container=podman"]
    environment.extend(f"{key}={value}" for key, value in request.environment.items())
    return {
        "Id": "d" * 64,
        "Name": f"/isolattice-{SANDBOX}-{EXECUTION}",
        "Image": f"sha256:{IMAGE_ID}",
        "Mounts": [],
        "Config": {
            "Labels": {docker._OWNER_LABEL: SANDBOX, docker._EXECUTION_LABEL: EXECUTION},
            "User": "65534:65534",
            "WorkingDir": request.cwd,
            "Entrypoint": [command[0]],
            "Cmd": list(command[1:]),
            "Tty": False,
            "OpenStdin": False,
            "Healthcheck": {"Test": ["NONE"]},
            "Env": environment,
            "Volumes": None,
        },
        "HostConfig": {
            "NetworkMode": "none",
            "ReadonlyRootfs": True,
            "Privileged": False,
            "PidMode": "private",
            "UTSMode": "private",
            "IpcMode": "private",
            "CgroupnsMode": "private",
            "UsernsMode": "",
            "AutoRemove": False,
            "CapAdd": [],
            "SecurityOpt": ["no-new-privileges"],
            "Binds": [],
            "Devices": [],
            "Tmpfs": {"/tmp": "rw,size=1048576,mode=1777,nosuid,nodev"},
            "LogConfig": {"Type": "none"},
            "RestartPolicy": {"Name": "no"},
            "Memory": 2**26,
            "MemorySwap": 2**26,
            "OomKillDisable": False,
        },
    }


def _set(path: tuple[str, ...], value: object) -> Callable[[dict[str, object]], None]:
    def mutate(data: dict[str, object]) -> None:
        target = data
        for key in path[:-1]:
            nested = target[key]
            assert isinstance(nested, dict)
            target = nested
        target[path[-1]] = value

    return mutate


TAMPERING = {
    "network": _set(("HostConfig", "NetworkMode"), "bridge"),
    "writable root": _set(("HostConfig", "ReadonlyRootfs"), False),
    "privileged": _set(("HostConfig", "Privileged"), True),
    "host pid": _set(("HostConfig", "PidMode"), "host"),
    "host ipc": _set(("HostConfig", "IpcMode"), "host"),
    "host cgroupns": _set(("HostConfig", "CgroupnsMode"), "host"),
    "userns": _set(("HostConfig", "UsernsMode"), "host"),
    "added capability": _set(("HostConfig", "CapAdd"), ["SYS_ADMIN"]),
    "seccomp disabled": _set(
        ("HostConfig", "SecurityOpt"), ["no-new-privileges", "seccomp=unconfined"]
    ),
    "no nnp": _set(("HostConfig", "SecurityOpt"), []),
    "bind": _set(("HostConfig", "Binds"), ["/:/host"]),
    "device": _set(("HostConfig", "Devices"), [{"PathOnHost": "/dev/kmsg"}]),
    "mount": _set(("Mounts",), [{"Type": "volume"}]),
    "unsized tmpfs": _set(("HostConfig", "Tmpfs"), {"/tmp": "rw,nosuid,nodev"}),
    "extra tmpfs": _set(
        ("HostConfig", "Tmpfs"),
        {"/tmp": "rw,size=1048576,nosuid,nodev", "/var/tmp": "rw"},
    ),
    "logging": _set(("HostConfig", "LogConfig"), {"Type": "json-file"}),
    "restart": _set(("HostConfig", "RestartPolicy"), {"Name": "always"}),
    "memory": _set(("HostConfig", "Memory"), 2**27),
    "swap": _set(("HostConfig", "MemorySwap"), -1),
    "oom disabled": _set(("HostConfig", "OomKillDisable"), True),
    "user": _set(("Config", "User"), "0:0"),
    "image": _set(("Image",), f"sha256:{'e' * 64}"),
    "cwd": _set(("Config", "WorkingDir"), "/"),
    "entrypoint": _set(("Config", "Entrypoint"), ["/bin/bash"]),
    "command": _set(("Config", "Cmd"), ["-c", "true"]),
    "tty": _set(("Config", "Tty"), True),
    "stdin": _set(("Config", "OpenStdin"), True),
    "healthcheck": _set(("Config", "Healthcheck"), {"Test": ["CMD", "true"]}),
    "proxy injected": _set(
        ("Config", "Env"),
        ["PATH=/usr/bin:/bin", "container=podman", "GREETING=hi", "HTTP_PROXY=http://proxy"],
    ),
    "value changed": _set(
        ("Config", "Env"), ["PATH=/usr/bin:/bin", "container=podman", "GREETING=bye"]
    ),
    "name": _set(("Name",), "/other"),
}


@pytest.mark.parametrize("tamper", TAMPERING.values(), ids=TAMPERING.keys())
def test_inspection_rejects_any_weakened_container(
    tamper: Callable[[dict[str, object]], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    session = docker._DockerSession(
        engine(), docker._Limits(memory_bytes=2**26), scratch_bytes=1024 * 1024
    )
    request = ExecutionRequest(argv=("/bin/echo", "hi"), environment={"GREETING": "hi"}, cwd="/w")
    good = valid_inspection(session, request)
    boundary = Boundary("d" * 64, f"isolattice-{SANDBOX}-{EXECUTION}", SANDBOX, EXECUTION)
    current: dict[str, object] = good

    async def inspect(self: docker._DockerSession, target: Boundary) -> dict[str, object]:
        return current

    monkeypatch.setattr(docker._DockerSession, "_inspect", inspect)
    asyncio.run(session._validate(boundary, request))
    current = copy.deepcopy(good)
    tamper(current)
    with pytest.raises(SandboxCapabilityError):
        asyncio.run(session._validate(boundary, request))


@pytest.mark.parametrize(
    ("options", "accepted"),
    [
        ("rw,size=1048576,nr_inodes=64,mode=1777,nosuid,nodev", True),
        ("rw,size=1048576,mode=1777,nosuid,nodev", False),
        ("rw,size=1048576,nr_inodes=65,mode=1777,nosuid,nodev", False),
    ],
)
def test_scratch_inode_cap_is_requested_and_inspected(
    options: str, accepted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = docker._DockerSession(
        engine(podman=False), docker._Limits(memory_bytes=2**26), 1024 * 1024, scratch_inodes=64
    )
    request = ExecutionRequest(argv=("/bin/echo", "hi"), environment={"GREETING": "hi"}, cwd="/w")
    data = valid_inspection(session, request)
    config = data["Config"]
    assert isinstance(config, dict)
    config["Env"] = ["PATH=/usr/bin:/bin", "GREETING=hi"]
    host = data["HostConfig"]
    assert isinstance(host, dict)
    host["Tmpfs"] = {"/tmp": options}
    boundary = Boundary("d" * 64, f"isolattice-{SANDBOX}-{EXECUTION}", SANDBOX, EXECUTION)

    async def inspect(self: docker._DockerSession, target: Boundary) -> dict[str, object]:
        return data

    monkeypatch.setattr(docker._DockerSession, "_inspect", inspect)
    if accepted:
        asyncio.run(session._validate(boundary, request))
    else:
        with pytest.raises(SandboxCapabilityError, match="scratch tmpfs"):
            asyncio.run(session._validate(boundary, request))


def test_docker_engine_does_not_get_the_podman_environment_allowance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = docker._DockerSession(engine(podman=False), docker._Limits(), scratch_bytes=None)
    request = ExecutionRequest(argv=("/bin/true",))
    data = valid_inspection(session, request)
    host = data["HostConfig"]
    assert isinstance(host, dict)
    host.update(Tmpfs=None, Memory=0, MemorySwap=0)
    boundary = Boundary("d" * 64, f"isolattice-{SANDBOX}-{EXECUTION}", SANDBOX, EXECUTION)

    async def inspect(self: docker._DockerSession, target: Boundary) -> dict[str, object]:
        return data

    monkeypatch.setattr(docker._DockerSession, "_inspect", inspect)
    with pytest.raises(SandboxCapabilityError, match="environment"):
        asyncio.run(session._validate(boundary, request))


@pytest.mark.parametrize("settles", [True, False])
def test_exit_code_waits_a_bounded_time_for_the_recorded_exit(
    settles: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = {"Status": "running", "Running": True, "Pid": 42}
    exited = {"Status": "exited", "Running": False, "Pid": 0, "ExitCode": 3}
    observed = [running, {"Status": "exited", "Running": False, "Pid": 42}, exited]

    async def check() -> None:
        session = docker._DockerSession(engine(), docker._Limits(), scratch_bytes=None)
        boundary = Boundary("d" * 64, "owned", SANDBOX, EXECUTION)
        states = list(observed) if settles else []

        async def exists(_: object) -> bool:
            return True

        async def inspect(_: Boundary) -> dict[str, object]:
            return {"State": states.pop(0) if states else running}

        monkeypatch.setattr(docker._DockerDriver, "exists", exists)
        monkeypatch.setattr(session, "_inspect", inspect)
        monkeypatch.setattr(docker, "_EXIT_SETTLE_SECONDS", 0.2)
        monkeypatch.setattr(docker, "_EXIT_SETTLE_INTERVAL", 0.01)
        if settles:
            assert await session.exit_code(ExitCodeRequest(boundary, 3)) == 3
        else:
            with pytest.raises(SandboxExecutionError, match="observed running"):
                await session.exit_code(ExitCodeRequest(boundary, 3))

    asyncio.run(check())
