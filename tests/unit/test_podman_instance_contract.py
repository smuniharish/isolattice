"""Contract tests for Podman instance features that need no engine."""

import asyncio
import io
import json
import tarfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from isolattice import (
    Capability,
    CapabilityState,
    PodmanBackend,
    PodmanBackendConfiguration,
    ResourceBudget,
    SandboxArtifactError,
    SandboxCapabilityError,
    SandboxPolicy,
)
from isolattice.backend import PreparationRequest, RecoveryContext, RecoveryResource
from isolattice.backends import _podman_log_filter as log_filter
from isolattice.backends import podman


def _spec(**changes: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "process": {
            "user": {"uid": 65534, "gid": 65534, "additionalGids": [65534]},
            "noNewPrivileges": True,
            "capabilities": {},
        },
        "root": {"path": "/var/lib/containers/storage/overlay/x/merged", "readonly": True},
        "linux": {
            "namespaces": [{"type": kind} for kind in sorted(podman._REQUIRED_NAMESPACES)],
            "seccomp": {"defaultAction": "SCMP_ACT_ERRNO"},
            "maskedPaths": ["/proc/kcore"],
        },
        "mounts": [
            {"destination": "/proc", "type": "proc", "source": "proc", "options": []},
            {
                "destination": "/dev/shm",
                "type": "bind",
                "source": "/var/lib/containers/storage/overlay-containers/x/userdata/shm",
                "options": ["bind", "ro"],
            },
        ],
    }
    for path, value in changes.items():
        target = spec
        *parents, leaf = path.split("__")
        for parent in parents:
            target = target[parent]
        target[leaf] = value
    return spec


def _archive(path: Path, members: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as bundle:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    return path


_NAME = f"isolattice-{'a' * 32}-{'b' * 32}"
_VOLUME = f"isolattice-{'a' * 32}-workspace"


def _config(name: object = _NAME, volumes: object = None) -> bytes:
    return json.dumps({"name": name, "id": "c" * 64, "namedVolumes": volumes}).encode()


def _workspace_spec(volume: str = _VOLUME, **mount: Any) -> dict[str, Any]:
    spec = _spec()
    spec["mounts"].append(
        {
            "destination": "/workspace",
            "type": "bind",
            "source": f"/var/lib/containers/storage/volumes/{volume}/_data",
            "options": ["rprivate", "nosuid", "nodev", "rbind"],
            **mount,
        }
    )
    return spec


def test_valid_spec_is_accepted() -> None:
    podman._validate_spec(json.dumps(_spec()).encode())


def test_workspace_spec_must_bind_exactly_this_instance_volume() -> None:
    podman._validate_spec(json.dumps(_workspace_spec()).encode(), _VOLUME)
    with pytest.raises(SandboxArtifactError, match="mount destination"):
        podman._validate_spec(json.dumps(_workspace_spec()).encode())
    with pytest.raises(SandboxArtifactError, match="does not mount this instance"):
        podman._validate_spec(json.dumps(_spec()).encode(), _VOLUME)
    for spec in (
        _workspace_spec(f"isolattice-{'f' * 32}-workspace"),
        _workspace_spec(source="/home"),
        _workspace_spec(type="tmpfs"),
        _workspace_spec(options=["rbind"]),
    ):
        with pytest.raises(SandboxArtifactError, match="exactly this instance"):
            podman._validate_spec(json.dumps(spec).encode(), _VOLUME)
    doubled = _workspace_spec()
    doubled["mounts"].append(doubled["mounts"][-1])
    with pytest.raises(SandboxArtifactError, match="exactly this instance"):
        podman._validate_spec(json.dumps(doubled).encode(), _VOLUME)


def test_checkpoint_configuration_binds_workspace_to_this_instance(tmp_path: Path) -> None:
    volumes = [{"volumeName": _VOLUME, "dest": "/workspace", "options": ["rbind"]}]
    members = {
        "spec.dump": json.dumps(_workspace_spec()).encode(),
        "config.dump": _config(volumes=volumes),
        "ctr.log": b"",
    }
    found = podman._inspect_checkpoint(_archive(tmp_path / "w.tar.gz", members), _VOLUME)
    assert found == podman._Checkpoint(None, _NAME)
    other = [{"volumeName": f"isolattice-{'f' * 32}-workspace", "dest": "/workspace"}]
    for config in (_config(volumes=None), _config(volumes=other), _config(volumes=volumes * 2)):
        with pytest.raises(SandboxArtifactError, match="do not match this instance"):
            podman._checkpoint_config(config, _VOLUME)
    with pytest.raises(SandboxArtifactError, match="do not match this instance"):
        podman._checkpoint_config(_config(volumes=volumes), None)
    with pytest.raises(SandboxArtifactError, match="volumes are invalid"):
        podman._checkpoint_config(_config(volumes={}), None)
    with pytest.raises(SandboxArtifactError, match="configuration is not valid JSON"):
        podman._checkpoint_config(b"\xff", None)
    assert podman._checkpoint_config(_config(name=7), None) is None


def test_capped_workspace_volume_options_must_match_exactly() -> None:
    expected = {"type": "tmpfs", "device": "tmpfs", "o": "size=4096,nodev,nosuid"}
    assert podman._volume_options_match(expected, 4096)
    assert podman._volume_options_match({**expected, "SIZE": "4096"}, 4096)
    assert podman._volume_options_match({}, None)
    assert podman._volume_options_match(None, None)
    assert not podman._volume_options_match(expected, None)
    assert not podman._volume_options_match({}, 4096)
    assert not podman._volume_options_match({**expected, "o": "size=8192,nodev,nosuid"}, 4096)
    assert not podman._volume_options_match({**expected, "o": "size=4096"}, 4096)
    assert not podman._volume_options_match({**expected, "uid": "0"}, 4096)
    assert not podman._volume_options_match({**expected, "type": "bind"}, 4096)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"process__user": {"uid": 0, "gid": 0}}, "unprivileged user"),
        ({"process__user": {"uid": 65534, "gid": 65534, "additionalGids": [0]}}, "unprivileged"),
        ({"process__noNewPrivileges": False}, "no-new-privileges"),
        ({"process__capabilities": {"bounding": ["CAP_SYS_ADMIN"]}}, "capabilities"),
        ({"root__readonly": False}, "read-only root"),
        ({"linux__namespaces": [{"type": "pid"}]}, "private namespaces"),
        (
            {
                "linux__namespaces": [
                    {"type": kind, "path": "/proc/1/ns/net" if kind == "network" else ""}
                    for kind in sorted(podman._REQUIRED_NAMESPACES)
                ]
            },
            "existing namespace",
        ),
        ({"linux__devices": [{"path": "/dev/sda"}]}, "devices"),
        ({"linux__seccomp": None}, "seccomp"),
        ({"linux__maskedPaths": []}, "masked paths"),
        (
            {"mounts": [{"destination": "/workspace", "type": "bind", "source": "/home"}]},
            "mount destination",
        ),
        (
            {"mounts": [{"destination": "/dev/shm", "type": "bind", "source": "/etc"}]},
            "outside engine storage",
        ),
        (
            {
                "mounts": [
                    {
                        "destination": "/dev/shm",
                        "options": ["rbind"],
                        "source": "/var/lib/containers/storage/../../../etc",
                    }
                ]
            },
            "outside engine storage",
        ),
    ],
)
def test_unsafe_specs_are_rejected(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(SandboxArtifactError, match=message):
        podman._validate_spec(json.dumps(_spec(**changes)).encode())


def test_spec_must_be_json() -> None:
    with pytest.raises(SandboxArtifactError, match="JSON"):
        podman._validate_spec(b"\xff")


def test_checkpoint_archive_returns_last_log_timestamp(tmp_path: Path) -> None:
    log = (
        b"2026-01-01T00:00:00.5+00:00 stdout F first\n"
        b"2026-01-01T05:30:01.000000001+05:30 stderr F last\n"
    )
    archive = _archive(
        tmp_path / "c.tar.gz",
        {"./spec.dump": json.dumps(_spec()).encode(), "config.dump": _config(), "ctr.log": log},
    )
    assert podman._inspect_checkpoint(archive) == podman._Checkpoint(1767225601000000001, _NAME)


def test_checkpoint_archive_with_empty_log_keeps_all_output(tmp_path: Path) -> None:
    archive = _archive(
        tmp_path / "c.tar.gz",
        {"spec.dump": json.dumps(_spec()).encode(), "config.dump": _config(), "ctr.log": b""},
    )
    assert podman._inspect_checkpoint(archive).mark is None


@pytest.mark.parametrize(
    ("members", "message"),
    [
        ({"spec.dump": b"{}", "config.dump": b"{}"}, "lacks its spec, configuration"),
        ({"ctr.log": b"", "config.dump": b"{}"}, "lacks its spec, configuration"),
        ({"spec.dump": b"{}", "ctr.log": b""}, "lacks its spec, configuration"),
        ({"spec.dump": b"{}", "./spec.dump": b"{}", "ctr.log": b""}, "repeats"),
        (
            {
                "spec.dump": json.dumps(_spec()).encode(),
                "config.dump": _config(),
                "ctr.log": b"bogus F x\n",
            },
            "timestamp",
        ),
    ],
)
def test_invalid_checkpoint_archives_are_rejected(
    tmp_path: Path, members: dict[str, bytes], message: str
) -> None:
    with pytest.raises(SandboxArtifactError, match=message):
        podman._inspect_checkpoint(_archive(tmp_path / "c.tar.gz", members))


def test_non_archive_checkpoint_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "c.tar.gz"
    path.write_bytes(b"not a tar")
    with pytest.raises(SandboxArtifactError, match="readable Podman export"):
        podman._inspect_checkpoint(path)


def test_oversized_spec_member_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(podman, "_MAX_SPEC_BYTES", 4)
    archive = _archive(tmp_path / "c.tar.gz", {"spec.dump": b"12345", "ctr.log": b""})
    with pytest.raises(SandboxArtifactError, match="too large"):
        podman._inspect_checkpoint(archive)


def test_budget_rejects_aggregate_process_limit() -> None:
    with pytest.raises(SandboxCapabilityError, match="aggregate process"):
        podman._Budget.from_budget(ResourceBudget(process_limit=4))


@pytest.mark.parametrize(
    ("policy", "message"),
    [
        (
            SandboxPolicy(
                workspace=True,
                scratch_bytes=1024,
                required_capabilities=(Capability.DISK_LIMIT,),
            ),
            "uncapped workspace",
        ),
        (
            SandboxPolicy(
                read_only_root=False,
                required_capabilities=(Capability.CHECKPOINTS,),
            ),
            "cannot be combined",
        ),
        (
            SandboxPolicy(
                instance_budget=ResourceBudget(memory_bytes=67108864),
                required_capabilities=(Capability.CHECKPOINTS,),
            ),
            "cannot be combined",
        ),
        (
            SandboxPolicy(
                instance_budget=ResourceBudget(process_limit=4),
            ),
            "aggregate process",
        ),
        (
            SandboxPolicy(
                instance_budget=ResourceBudget(memory_bytes=1024),
            ),
            "6 MiB",
        ),
        (
            SandboxPolicy(scratch_bytes=1048576, scratch_inodes=16),
            "inode count",
        ),
    ],
)
def test_unsupported_instance_policies_fail_before_engine_access(
    policy: SandboxPolicy, message: str
) -> None:
    backend = PodmanBackend(
        PodmanBackendConfiguration(connection="not-contacted", image="not-contacted")
    )

    async def check() -> None:
        with pytest.raises(SandboxCapabilityError, match=message):
            await backend.prepare(PreparationRequest(policy, "0" * 32))

    asyncio.run(check())


_SANDBOX = "a" * 32
_HOLDER = f"isolattice-{_SANDBOX}-workspace"


class _FakeEngine:
    """Tracks pods and volumes so allocation and cleanup see consistent state."""

    def __init__(self, *, options: dict[str, str] | None = None, held: bool = True) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.objects: dict[tuple[str, str], dict[str, object]] = {}
        self.options = options
        self.held = held

    async def invoke(self, _: object, operation: str, *args: object, **__: object) -> object:
        result = podman.CommandResult
        self.calls.append(args)
        kind, verb, *rest = (str(item) for item in args)
        name = rest[0] if verb == "inspect" else rest[-1]
        if kind == "pod" and verb in {"start", "stop", "rm", "exists", "inspect"}:
            name = next(
                (
                    object_name
                    for (object_kind, object_name), data in self.objects.items()
                    if object_kind == kind and data.get("Id") == name
                ),
                name,
            )
        owner = {podman._OWNER_LABEL: _SANDBOX}
        if verb == "create" and kind == "volume":
            options = dict(item.split("=", 1) for item in rest[3:-1:2])
            options = self.options if self.options is not None else options
            self.objects[kind, name] = {
                "Name": name,
                "Labels": owner,
                "Driver": "local",
                "Options": options,
                "MountCount": 0,
            }
        elif verb == "create" and kind == "pod":
            name = rest[rest.index("--name") + 1]
            self.objects[kind, name] = {
                "Name": name,
                "Id": "c" * 64,
                "Labels": owner,
                "CreateInfra": True,
                "State": "Created",
            }
            return result(b"c" * 64, b"", 0)
        elif verb == "start":
            self.objects[kind, name]["State"] = "Running"
            if self.held:
                self.objects["volume", _HOLDER]["MountCount"] = 1
        elif verb == "stop":
            self.objects[kind, name]["State"] = "Exited"
        elif verb == "rm":
            del self.objects[kind, name]
        elif verb == "exists":
            return result(b"", b"", 0 if (kind, name) in self.objects else 1)
        elif verb == "inspect":
            return result(json.dumps(self.objects[kind, name]).encode(), b"", 0)
        return result(b"", b"", 0)


def _engine() -> podman._Engine:
    return podman._Engine("podman", "c", 1.0, "a" * 64, frozenset())


def test_capped_workspace_is_a_tmpfs_volume_held_by_an_infra_pod(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeEngine()
    monkeypatch.setattr(podman, "_invoke", fake.invoke)

    async def check() -> None:
        session = podman._PodmanSession(_engine(), sandbox_id=_SANDBOX)
        await session._allocate_instance(None, workspace=True, workspace_bytes=4096)
        assert session.workspace_path == "/workspace"
        create = next(call for call in fake.calls if call[:2] == ("volume", "create"))
        assert create[-7:] == (
            "--opt",
            "type=tmpfs",
            "--opt",
            "device=tmpfs",
            "--opt",
            "o=size=4096,nodev,nosuid",
            _HOLDER,
        )
        holder = next(call for call in fake.calls if call[:2] == ("pod", "create"))
        assert "--infra=false" not in holder
        assert "--share=" not in holder
        assert holder[holder.index("--network") + 1] == "none"
        assert holder[holder.index("--volume") + 1] == f"{_HOLDER}:/workspace"
        # Executions mount the volume directly and never join the holder pod.
        arguments = session._instance_arguments()
        assert "--pod" not in arguments
        assert f"type=volume,source={_HOLDER},destination=/workspace,U=true" in arguments
        fake.calls.clear()
        await session.close()
        removal = [call[:2] for call in fake.calls if call[1] in ("stop", "rm")]
        assert removal == [("pod", "stop"), ("pod", "rm"), ("volume", "rm")]
        assert fake.objects == {}

    asyncio.run(check())


@pytest.mark.parametrize("held", [True, False])
def test_workspace_allocation_journals_each_intent_before_and_identity_after_creation(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    fake = _FakeEngine(held=held)
    events: list[tuple[str, int]] = []

    async def record(resource: RecoveryResource) -> None:
        events.append((resource.kind, len(fake.calls)))

    context = RecoveryContext("ab" * 32, record)
    token = (
        f"{podman._ALLOCATION_LABEL}={context.resource_token(RecoveryResource('volume', _HOLDER))}"
    )

    async def invoke(engine: object, operation: str, *args: object, **kwargs: object) -> object:
        if args[:2] != ("volume", "create"):
            return await fake.invoke(engine, operation, *args, **kwargs)
        index = args.index(token)
        result = await fake.invoke(engine, operation, *args[: index - 1], *args[index + 1 :])
        labels = fake.objects["volume", _HOLDER]["Labels"]
        assert isinstance(labels, dict)
        fake.objects["volume", _HOLDER]["Labels"] = {
            **labels,
            podman._ALLOCATION_LABEL: token.split("=", 1)[1],
        }
        return result

    monkeypatch.setattr(podman, "_invoke", invoke)

    async def check() -> None:
        session = podman._PodmanSession(_engine(), sandbox_id=_SANDBOX, recovery=context)
        if held:
            await session._allocate_instance(None, workspace=True, workspace_bytes=4096)
        else:
            with pytest.raises(podman.SandboxBackendError, match="does not hold the volume"):
                await session._allocate_instance(None, workspace=True, workspace_bytes=4096)

    asyncio.run(check())
    calls = [call[:2] for call in fake.calls]
    volume = calls.index(("volume", "create"))
    holder = calls.index(("pod", "create"))
    start = calls.index(("pod", "start"))
    assert [kind for kind, _ in events] == [
        "volume-intent",
        "volume",
        "holder-pod-intent",
        "holder-pod",
    ]
    assert events[0][1] <= volume < events[1][1] <= holder
    assert events[2][1] <= holder < events[3][1] <= start


@pytest.mark.parametrize(
    ("fake", "error", "message"),
    [
        (
            _FakeEngine(options={"type": "tmpfs", "device": "tmpfs", "o": "size=8192"}),
            SandboxCapabilityError,
            "unexpected driver options",
        ),
        (_FakeEngine(options={}), SandboxCapabilityError, "unexpected driver options"),
        (_FakeEngine(held=False), podman.SandboxBackendError, "does not hold the volume"),
    ],
)
def test_capped_workspace_fails_closed_and_cleans_up(
    fake: _FakeEngine, error: type[Exception], message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(podman, "_invoke", fake.invoke)

    async def check() -> None:
        session = podman._PodmanSession(_engine(), sandbox_id=_SANDBOX)
        with pytest.raises(error, match=message):
            await session._allocate_instance(None, workspace=True, workspace_bytes=4096)
        assert session.workspace_path is None
        await session.close()
        assert fake.objects == {}

    asyncio.run(check())


def test_uncapped_workspace_needs_plain_volume_options(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeEngine(options={"type": "tmpfs", "device": "tmpfs", "o": "size=1"})
    monkeypatch.setattr(podman, "_invoke", fake.invoke)

    async def check() -> None:
        session = podman._PodmanSession(_engine(), sandbox_id=_SANDBOX)
        with pytest.raises(SandboxCapabilityError, match="unexpected driver options"):
            await session._allocate_instance(None, workspace=True)
        assert not any(call[:2] == ("pod", "create") for call in fake.calls)
        await session.close()

    asyncio.run(check())


def test_rootful_report_gates_instance_limits_and_checkpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(podman, "_client_refuses_checkpoints", lambda: False)
    rootful = podman._Engine(
        "podman",
        "c",
        1.0,
        "a" * 64,
        frozenset(),
        rootless=False,
        cgroup_version="v2",
        controllers=frozenset({"memory", "cpu"}),
    )
    report = podman._report(True, engine=rootful)
    assert report.capabilities[Capability.INSTANCE_LIMITS].state is CapabilityState.SUPPORTED
    assert report.capabilities[Capability.CHECKPOINTS].state is CapabilityState.LIMITED
    rootless = podman._report(True, engine=replace(rootful, rootless=True))
    for capability in (Capability.INSTANCE_LIMITS, Capability.CHECKPOINTS):
        assert rootless.capabilities[capability].state is CapabilityState.UNSUPPORTED
    no_controllers = podman._report(True, engine=replace(rootful, controllers=frozenset()))
    assert (
        no_controllers.capabilities[Capability.INSTANCE_LIMITS].state is CapabilityState.UNSUPPORTED
    )
    unavailable = podman._report(False, error="down")
    for capability in (Capability.WORKSPACE, Capability.SNAPSHOTS, Capability.DISK_LIMIT):
        assert unavailable.capabilities[capability].state is CapabilityState.UNSUPPORTED
    monkeypatch.setattr(podman, "_client_refuses_checkpoints", lambda: True)
    non_root = podman._report(True, engine=rootful).capabilities[Capability.CHECKPOINTS]
    assert non_root.state is CapabilityState.UNSUPPORTED
    assert "runs as root" in non_root.detail


def test_client_checkpoint_rule_applies_only_to_non_root_linux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(podman.sys, "platform", "win32")
    assert not podman._client_refuses_checkpoints()
    monkeypatch.setattr(podman.sys, "platform", "linux")
    for euid, refused in ((0, False), (1000, True)):
        monkeypatch.setattr(podman.os, "geteuid", lambda euid=euid: euid, raising=False)
        assert podman._client_refuses_checkpoints() is refused


def test_non_root_linux_client_rejects_checkpoint_policies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(podman, "_client_refuses_checkpoints", lambda: True)
    backend = PodmanBackend(
        PodmanBackendConfiguration(
            connection="not-contacted", image="not-contacted", allow_rootful=True
        )
    )

    async def check() -> None:
        with pytest.raises(SandboxCapabilityError, match="runs as root"):
            await backend.prepare(
                PreparationRequest(
                    SandboxPolicy(required_capabilities=(Capability.CHECKPOINTS,)), "0" * 32
                )
            )

    asyncio.run(check())


def test_budget_arguments_and_inspection_match() -> None:
    budget = podman._Budget.from_budget(ResourceBudget(memory_bytes=67108864, cpu_cores=0.5))
    assert budget.controllers == {"memory", "cpu"}
    assert budget.arguments() == (
        "--memory",
        "67108864",
        "--memory-swap",
        "67108864",
        "--cpus",
        "0.5",
    )
    inspected = {
        "memory_limit": 67108864,
        "memory_swap": 67108864,
        "cpu_quota": 50000,
        "cpu_period": 100000,
    }
    assert budget.matches(inspected)
    assert not budget.matches({**inspected, "memory_swap": 0})
    assert not budget.matches({**inspected, "cpu_quota": True})


@given(st.integers(min_value=1000, max_value=10**8))
def test_budget_cpu_round_trips_exact_quota(quota: int) -> None:
    budget = podman._Budget(cpu_quota=quota)
    cpus = budget.arguments()[1]
    assert podman._cpu_quota(float(cpus), "instance") == quota


_ZONES = st.integers(min_value=-14 * 60, max_value=14 * 60).map(lambda m: timedelta(minutes=m))


@given(
    st.datetimes(
        # Hypothesis requires naive bounds for naive datetimes.
        min_value=datetime(1971, 1, 1),  # noqa: DTZ001
        max_value=datetime(2200, 1, 1),  # noqa: DTZ001
        timezones=st.none(),
    ),
    st.integers(min_value=0, max_value=999_999_999),
    _ZONES,
)
def test_timestamps_parse_to_absolute_nanoseconds(
    moment: datetime, nanos: int, offset: timedelta
) -> None:
    local = moment.replace(microsecond=0, tzinfo=timezone(offset))
    text = local.strftime("%Y-%m-%dT%H:%M:%S")
    sign = "+" if offset >= timedelta(0) else "-"
    minutes = abs(int(offset.total_seconds())) // 60
    stamp = f"{text}.{nanos:09d}{sign}{minutes // 60:02d}:{minutes % 60:02d}".encode()
    expected = int(local.astimezone(UTC).timestamp()) * 1_000_000_000 + nanos
    assert log_filter.parse_timestamp(stamp) == expected
    assert log_filter.parse_timestamp(stamp.replace(b"+00:00", b"Z")) == expected


@given(
    st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=10**6),
            st.binary(max_size=20).filter(lambda data: b"\n" not in data),
        ),
        max_size=20,
    ),
    st.one_of(st.none(), st.integers(min_value=0, max_value=10**6)),
)
def test_filter_forwards_exactly_entries_after_mark(
    entries: list[tuple[int, bytes]], after: int | None
) -> None:
    base = 1_700_000_000 * 1_000_000_000
    source = io.BytesIO(
        b"".join(
            datetime.fromtimestamp((base + offset) // 10**9, UTC)
            .strftime("%Y-%m-%dT%H:%M:%S")
            .encode()
            + f".{(base + offset) % 10**9:09d}Z ".encode()
            + content
            + b"\n"
            for offset, content in entries
        )
    )
    sink = io.BytesIO()
    mark = None if after is None else base + after
    log_filter.forward(source, sink, mark)
    assert sink.getvalue() == b"".join(
        content + b"\n" for offset, content in entries if mark is None or base + offset > mark
    )


def test_filter_untimestamped_lines_follow_previous_decision() -> None:
    source = io.BytesIO(
        b"2026-01-01T00:00:00Z old\ncontinued old\n2026-01-01T00:00:02Z new\ncontinued new\n"
    )
    sink = io.BytesIO()
    log_filter.forward(source, sink, log_filter.parse_timestamp(b"2026-01-01T00:00:01Z"))
    assert sink.getvalue() == b"new\ncontinued new\n"


def test_filter_script_reports_usage_and_child_status(capsys: pytest.CaptureFixture[str]) -> None:
    import sys

    assert log_filter.main(["filter"]) == 2
    assert "usage" in capsys.readouterr().err
    assert log_filter.main(["filter", "", sys.executable, "-c", "raise SystemExit(5)"]) == 5
