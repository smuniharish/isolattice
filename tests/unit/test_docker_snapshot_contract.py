"""Contract tests for Docker workspaces, workspace transfers and root snapshots."""

import asyncio
import io
import json
import sys
import tarfile
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from isolattice import (
    Capability,
    CapabilityState,
    DockerBackend,
    DockerBackendConfiguration,
    RootImportRequest,
    SandboxArtifactError,
    SandboxBackendError,
    SandboxCapabilityError,
    SandboxExecutionError,
    SandboxPolicy,
    TerminationVerificationError,
    WorkspaceExportRequest,
    WorkspaceImportRequest,
)
from isolattice.backend import (
    Boundary,
    BoundarySnapshotRequest,
    PreparationRequest,
    ReconciliationRequest,
    RecoveryContext,
    RecoveryResource,
)
from isolattice.backends import _cli, docker
from isolattice.commands import SubprocessRunner

_SANDBOX = "b" * 32
_EXECUTION = "c" * 32
_CONTAINER = "e" * 64
_HELPER = "d" * 64
_IMPORTED = "f" * 64
_VOLUME = f"isolattice-{_SANDBOX}-workspace"
_OWNER = docker._OWNER_LABEL
_EXEC = docker._EXECUTION_LABEL


def _engine(*, podman: bool = False, rootless: bool = False, cgroup_v2: bool = True):
    return docker._Engine(
        "docker",
        "unix:///test",
        5.0,
        "a" * 64,
        ("PATH=/bin",),
        rootless,
        cgroup_v2,
        "Podman Engine 5.0" if podman else "Docker Engine 29.1.3",
    )


def _tar(*members: tuple[tarfile.TarInfo, bytes | None]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:", format=tarfile.PAX_FORMAT) as bundle:
        for info, data in members:
            bundle.addfile(info, io.BytesIO(data) if data is not None else None)
    return buffer.getvalue()


def _dir(name: str, *, uid: int = 0, mode: int = 0o755) -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    info.uid = info.gid = uid
    info.mode = mode
    return info, None


def _file(name: str, data: bytes, *, uid: int = 0, mode: int = 0o644):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.uid = info.gid = uid
    info.mode = mode
    return info, data


def _link(name: str, target: str, kind: bytes = tarfile.LNKTYPE):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = target
    return info, None


def _requested_mount(**changes: object) -> dict[str, object]:
    mount: dict[str, object] = {
        "Type": "volume",
        "Source": _VOLUME,
        "Target": "/workspace",
        "VolumeOptions": {"NoCopy": True, "DriverConfig": {}},
    }
    mount.update(changes)
    return mount


def _applied_mount(**changes: object) -> dict[str, object]:
    mount: dict[str, object] = {
        "Type": "volume",
        "Name": _VOLUME,
        "Source": f"/var/lib/docker/volumes/{_VOLUME}/_data",
        "Destination": "/workspace",
        "Driver": "local",
        "Mode": "z",
        "RW": True,
    }
    mount.update(changes)
    return mount


class FakeDocker:
    """A stateful scripted Docker engine for one sandbox."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.stdin: list[bytes] = []
        self.volumes: dict[str, dict[str, object]] = {}
        self.helpers: set[str] = set()
        self.images: dict[str, dict[str, str]] = {}
        self.statuses = ["running"]
        self.owner = (65534, 65534)
        self.volume_labels: dict[str, str] | None = None
        self.volume_options: object = None
        self.image_labels: dict[str, str] | None = None
        self.failing: set[str] = set()
        self.keep: set[str] = set()

    def _container(self, identifier: str) -> dict[str, object]:
        if identifier == _HELPER:
            return {
                "Id": _HELPER,
                "Name": f"/isolattice-{_SANDBOX}-workspace",
                "Config": {"Labels": {_OWNER: _SANDBOX, _EXEC: "workspace"}},
                "State": {"Status": "created"},
                "HostConfig": {"Mounts": [_requested_mount()]},
                "Mounts": [_applied_mount()],
            }
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {
            "Id": _CONTAINER,
            "Config": {"Labels": {_OWNER: _SANDBOX, _EXEC: _EXECUTION}},
            "State": {"Status": status},
        }

    def _verb(self, args: tuple[str, ...]) -> str:
        return " ".join(args[:2]) if args[0] in ("container", "volume", "image") else args[0]

    async def invoke(
        self,
        engine: object,
        operation: str,
        *args: str,
        accepted: tuple[int, ...] = (0,),
        stdin: bytes | None = None,
        timeout: float | None = None,  # noqa: ASYNC109 - mirrors docker._invoke
    ) -> tuple[bytes, int]:
        self.calls.append(args)
        verb = self._verb(args)
        if verb in self.failing:
            raise _cli.CommandError(f"engine {verb} failed", possibly_accepted=True)
        if stdin is not None:
            self.stdin.append(stdin)
        if verb == "volume create":
            labels = self.volume_labels if self.volume_labels is not None else {_OWNER: _SANDBOX}
            self.volumes[args[-1]] = {
                "Name": args[-1],
                "Driver": "local",
                "Scope": "local",
                "Labels": labels,
                "Options": self.volume_options,
            }
            return b"", 0
        if verb == "volume ls":
            selector = args[args.index("--filter") + 1].removeprefix("name=")
            names = [name for name in self.volumes if selector in name]
            return "\n".join(names).encode(), 0
        if verb == "volume inspect":
            return json.dumps(self.volumes[args[-1]]).encode(), 0
        if verb == "volume rm":
            if "volume" not in self.keep:
                self.volumes.pop(args[-1])
            return b"", 0
        if verb == "create":
            self.helpers.add(_HELPER)
            return f"{_HELPER}\n".encode(), 0
        if verb == "container inspect":
            return json.dumps(self._container(args[-1])).encode(), 0
        if verb == "ps":
            return "\n".join(sorted(self.helpers)).encode(), 0
        if verb == "rm":
            if "helper" not in self.keep:
                self.helpers.discard(args[-1])
            return b"", 0
        if verb == "cp":
            if args[-1] == "-":
                return _tar(_dir("workspace", uid=self.owner[0])), 0
            return b"", 0
        if verb in ("pause", "unpause"):
            return b"", 0
        if verb == "export":
            # A tiny write standing in for the engine's export.
            Path(args[2]).write_bytes(_tar(_file("etc/hostname", b"x\n")))  # noqa: ASYNC240
            return b"", 0
        if verb == "import":
            self.images[_IMPORTED] = self.image_labels or {_OWNER: _SANDBOX}
            return f"sha256:{_IMPORTED}\n".encode(), 0
        if verb == "image inspect":
            identifier = args[-1].removeprefix("sha256:")
            data = {
                "Id": f"sha256:{identifier}",
                "Config": {"Labels": self.images[identifier]},
            }
            return json.dumps(data).encode(), 0
        if verb == "image ls":
            owned = [
                f"sha256:{identifier}"
                for identifier, labels in self.images.items()
                if "--filter" not in args or labels.get(_OWNER) == _SANDBOX
            ]
            return "\n".join(owned).encode(), 0
        if verb == "image rm":
            if "image" not in self.keep:
                self.images.pop(args[-1].removeprefix("sha256:"))
            return b"", 0
        raise AssertionError(f"unexpected engine call {args!r}")


def _session(
    monkeypatch: pytest.MonkeyPatch, fake: FakeDocker, **engine: bool
) -> docker._DockerSession:
    monkeypatch.setattr(docker, "_invoke", fake.invoke)
    return docker._DockerSession(_engine(**engine), docker._Limits(), None, sandbox_id=_SANDBOX)


def _boundary() -> Boundary:
    return Boundary(_CONTAINER, "name", _SANDBOX, _EXECUTION, start_requested=True)


def _verbs(fake: FakeDocker) -> list[str]:
    return [fake._verb(call) for call in fake.calls]


@pytest.mark.parametrize("uncertain", [False, True])
def test_workspace_allocation_journals_intent_before_and_identity_after_creation(
    monkeypatch: pytest.MonkeyPatch, uncertain: bool
) -> None:
    fake = FakeDocker()
    if uncertain:
        fake.failing.add("volume create")
    monkeypatch.setattr(docker, "_invoke", fake.invoke)
    events: list[tuple[str, int]] = []

    async def record(resource: RecoveryResource) -> None:
        events.append((resource.kind, len(fake.calls)))

    context = RecoveryContext("ab" * 32, record)
    fake.volume_labels = {
        _OWNER: _SANDBOX,
        docker._ALLOCATION_LABEL: context.resource_token(RecoveryResource("volume", _VOLUME)),
    }
    session = docker._DockerSession(
        _engine(),
        docker._Limits(),
        None,
        sandbox_id=_SANDBOX,
        recovery=context,
    )
    if uncertain:
        with pytest.raises(TerminationVerificationError, match="without its original identity"):
            asyncio.run(session._allocate_workspace())
        assert events == [("volume-intent", 0)]
        return
    asyncio.run(session._allocate_workspace())
    create = next(
        index for index, call in enumerate(fake.calls) if call[:2] == ("volume", "create")
    )
    helper = next(index for index, call in enumerate(fake.calls) if call[0] == "create")
    assert events[0] == ("volume-intent", 0)
    assert events[1][0] == "volume"
    assert create < events[1][1] <= helper


def test_workspace_allocation_seeds_ownership_through_a_hardened_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeDocker()
    session = _session(monkeypatch, fake)
    asyncio.run(session._allocate_workspace())
    assert session.workspace_path == "/workspace"
    create = next(call for call in fake.calls if call[0] == "volume" and call[1] == "create")
    assert create[-3:] == ("--label", f"{_OWNER}={_SANDBOX}", _VOLUME)
    helper = next(call for call in fake.calls if call[0] == "create")
    for flags in (
        ("--network", "none"),
        ("--cap-drop", "ALL"),
        ("--user", "65534:65534"),
        ("--label", f"{_EXEC}=workspace"),
        ("--mount", f"type=volume,source={_VOLUME},destination=/workspace,volume-nocopy"),
    ):
        index = helper.index(flags[0], helper.index(flags[0]))
        assert flags[1] in helper[index:], flags
    assert "start" not in _verbs(fake)
    assert ("cp", "--archive", "-", f"{_HELPER}:/") in fake.calls
    with tarfile.open(fileobj=io.BytesIO(fake.stdin[0])) as seeded:
        (root,) = seeded.getmembers()
    assert (root.name, root.isdir(), root.uid, root.gid) == ("workspace", True, 65534, 65534)
    assert ("rm", _HELPER) in fake.calls
    assert not fake.helpers


def test_unverified_workspace_ownership_fails_closed_and_removes_the_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeDocker()
    fake.owner = (0, 0)
    session = _session(monkeypatch, fake)
    with pytest.raises(SandboxCapabilityError, match="ownership of the workspace"):
        asyncio.run(session._allocate_workspace())
    assert session.workspace_path is None
    assert not fake.helpers
    asyncio.run(session.close())
    assert not fake.volumes


def test_unrecorded_helper_preserves_the_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDocker()
    session = _session(monkeypatch, fake)
    asyncio.run(session._allocate_workspace())
    fake.helpers.add(_HELPER)
    with pytest.raises(TerminationVerificationError, match="unrecorded workspace helper"):
        asyncio.run(session.close())
    assert _HELPER in fake.helpers
    assert _VOLUME in fake.volumes
    assert ("volume", "rm", _VOLUME) not in fake.calls


def test_uncertain_helper_creation_retains_the_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDocker()
    fake.failing.add("create")
    session = _session(monkeypatch, fake)
    with pytest.raises(BaseExceptionGroup) as raised:
        asyncio.run(session._allocate_workspace())
    assert raised.group_contains(TerminationVerificationError)
    with pytest.raises(TerminationVerificationError, match="remains uncertain"):
        asyncio.run(session.close())
    assert _VOLUME in fake.volumes
    assert ("volume", "rm", _VOLUME) not in fake.calls


@pytest.mark.parametrize("labels", [{}, {_OWNER: "0" * 32}])
def test_a_volume_without_the_owner_label_is_refused_and_never_removed(
    monkeypatch: pytest.MonkeyPatch, labels: dict[str, str]
) -> None:
    fake = FakeDocker()
    fake.volume_labels = labels
    session = _session(monkeypatch, fake)
    with pytest.raises(SandboxBackendError, match="without ownership labels"):
        asyncio.run(session._allocate_workspace())
    with pytest.raises(SandboxBackendError, match="without ownership labels"):
        asyncio.run(session.close())
    assert _VOLUME in fake.volumes
    assert ("volume", "rm", _VOLUME) not in fake.calls


def test_unexpected_volume_driver_options_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDocker()
    fake.volume_options = {"type": "nfs"}
    session = _session(monkeypatch, fake)
    with pytest.raises(SandboxCapabilityError, match="driver options"):
        asyncio.run(session._allocate_workspace())
    asyncio.run(session.close())
    assert not fake.volumes


def test_unverified_volume_removal_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDocker()
    session = _session(monkeypatch, fake)
    asyncio.run(session._allocate_workspace())
    fake.keep.add("volume")
    with pytest.raises(TerminationVerificationError, match="still exists"):
        asyncio.run(session.close())


@pytest.mark.parametrize(
    ("requested", "applied"),
    [
        ([_requested_mount(VolumeOptions={"NoCopy": False})], [_applied_mount()]),
        ([_requested_mount(Source="other")], [_applied_mount()]),
        ([_requested_mount(ReadOnly=True)], [_applied_mount(RW=False)]),
        ([_requested_mount(Type="bind")], [_applied_mount(Type="bind")]),
        ([_requested_mount(BindOptions={})], [_applied_mount()]),
        (
            [_requested_mount(VolumeOptions={"NoCopy": True, "DriverConfig": {"Name": "nfs"}})],
            [_applied_mount()],
        ),
        ([_requested_mount(VolumeOptions={"NoCopy": True, "Subpath": "x"})], [_applied_mount()]),
        ([_requested_mount()], [_applied_mount(Driver="nfs")]),
        ([_requested_mount()], [_applied_mount(Destination="/home")]),
        ([_requested_mount(), _requested_mount()], [_applied_mount()]),
        ([_requested_mount()], []),
        (None, None),
    ],
)
def test_workspace_mount_validation_rejects_any_deviation(
    requested: object, applied: object
) -> None:
    session = docker._DockerSession(_engine(), docker._Limits(), None, sandbox_id=_SANDBOX)
    session._volume = _VOLUME
    session._validate_workspace_mounts([_requested_mount()], [_applied_mount()])
    with pytest.raises(SandboxCapabilityError, match="exactly the owned workspace"):
        session._validate_workspace_mounts(requested, applied)


def test_without_a_workspace_any_mount_is_rejected() -> None:
    session = docker._DockerSession(_engine(), docker._Limits(), None, sandbox_id=_SANDBOX)
    host: dict[str, object] = {"Binds": None, "Mounts": [_requested_mount()]}
    with pytest.raises(SandboxCapabilityError, match="unexpected mount"):
        session._validate_mounts({"Mounts": [_applied_mount()]}, host, {})


def test_import_staging_prefixes_and_normalizes_every_member(tmp_path: Path) -> None:
    stale = tarfile.TarInfo("ignored")
    stale.pax_headers = {"uname": "root", "uid": "0"}
    stale.size = 2
    source = tmp_path / "source.tar"
    source.write_bytes(
        _tar(
            _dir("."),
            _dir("./data", mode=0o2775),
            _file("data/tool", b"#!\n", mode=0o4755),
            _link("data/hard", "data/tool"),
            _link("data/soft", "tool", tarfile.SYMTYPE),
            (stale, b"ok"),
        )
    )
    staged = tmp_path / "staged.tar"
    docker._prefix_workspace(source, staged)
    with tarfile.open(staged) as bundle:
        members = bundle.getmembers()
        assert bundle.extractfile("workspace/ignored").read() == b"ok"  # type: ignore[union-attr]
    names = [member.name for member in members]
    assert names == [
        "workspace",
        "workspace/data",
        "workspace/data/tool",
        "workspace/data/hard",
        "workspace/data/soft",
        "workspace/ignored",
    ]
    for member in members:
        assert (member.uid, member.gid, member.uname, member.gname) == (65534, 65534, "", "")
        assert member.mode & 0o7000 == 0
    by_name = {member.name: member for member in members}
    assert by_name["workspace/data/hard"].linkname == "workspace/data/tool"
    assert by_name["workspace/data/soft"].linkname == "tool"
    assert by_name["workspace/data/tool"].mode == 0o755


@pytest.mark.parametrize(
    "member",
    [
        _file("../escape", b"x"),
        _file("/etc/passwd", b"x"),
        _file("a\\b", b"x"),
        _link("data/hard", "../../etc/passwd"),
    ],
)
def test_import_staging_rejects_traversal_even_after_runtime_validation(
    tmp_path: Path, member: tuple[tarfile.TarInfo, bytes | None]
) -> None:
    source = tmp_path / "source.tar"
    source.write_bytes(_tar(member))
    with pytest.raises(SandboxArtifactError, match="absolute or traversing"):
        docker._prefix_workspace(source, tmp_path / "staged.tar")


def test_import_staging_rejects_special_files(tmp_path: Path) -> None:
    fifo = tarfile.TarInfo("pipe")
    fifo.type = tarfile.FIFOTYPE
    source = tmp_path / "source.tar"
    source.write_bytes(_tar((fifo, None)))
    with pytest.raises(SandboxArtifactError, match="special file"):
        docker._prefix_workspace(source, tmp_path / "staged.tar")


def test_export_rewrite_strips_the_workspace_prefix(tmp_path: Path) -> None:
    exported = tmp_path / "exported.tar"
    exported.write_bytes(
        _tar(
            _dir("workspace", uid=65534),
            _file("workspace/notes.txt", b"state\n", uid=65534),
            _link("workspace/again", "workspace/notes.txt"),
        )
    )
    archive = tmp_path / "archive.tar"
    docker._strip_workspace(exported, archive)
    with tarfile.open(archive) as bundle:
        members = {member.name: member for member in bundle.getmembers()}
        assert bundle.extractfile("notes.txt").read() == b"state\n"  # type: ignore[union-attr]
    assert set(members) == {"notes.txt", "again"}
    assert members["again"].linkname == "notes.txt"


@pytest.mark.parametrize(
    "member",
    [
        _file("etc/passwd", b"x"),
        _link("workspace/escape", "etc/passwd"),
        _link("workspace/root", "workspace"),
        _file("workspace/../escape", b"x"),
        _link("workspace/up", "workspace/../etc/passwd"),
    ],
)
def test_export_rewrite_rejects_members_outside_the_workspace(
    tmp_path: Path, member: tuple[tarfile.TarInfo, bytes | None]
) -> None:
    exported = tmp_path / "exported.tar"
    exported.write_bytes(_tar(_dir("workspace"), member))
    with pytest.raises(SandboxBackendError, match="outside the workspace"):
        docker._strip_workspace(exported, tmp_path / "archive.tar")


_SEGMENT = st.text(alphabet="abcdefgh0123456789_-", min_size=1, max_size=8)


@settings(max_examples=40, deadline=None)
@given(
    st.dictionaries(
        st.lists(_SEGMENT, min_size=1, max_size=3).map("/".join),
        st.binary(max_size=64),
        min_size=1,
        max_size=8,
    )
)
def test_import_then_export_rewrites_round_trip(files: dict[str, bytes]) -> None:
    names = sorted(files)
    # A path that is also a prefix directory of another would need a directory entry.
    if any(other.startswith(f"{name}/") for name in names for other in names):
        return
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        source = root / "source.tar"
        source.write_bytes(_tar(*(_file(name, files[name]) for name in names)))
        docker._prefix_workspace(source, root / "staged.tar")
        docker._strip_workspace(root / "staged.tar", root / "archive.tar")
        with tarfile.open(root / "archive.tar") as bundle:
            restored = {
                member.name: bundle.extractfile(member).read()  # type: ignore[union-attr]
                for member in bundle.getmembers()
            }
    assert restored == files


def test_workspace_export_and_import_stream_through_a_helper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeDocker()
    session = _session(monkeypatch, fake)
    asyncio.run(session._allocate_workspace())
    transfers: list[tuple[tuple[str, ...], bytes | None]] = []

    async def transfer(runner: object, argv: tuple[str, ...], **options: object) -> None:
        source = options.get("source")
        destination = options.get("destination")
        assert options["max_bytes"] == docker._MAX_TRANSFER_BYTES
        if isinstance(destination, Path):
            destination.write_bytes(
                _tar(_dir("workspace", uid=65534), _file("workspace/a.txt", b"A"))
            )
        transfers.append((argv, source.read_bytes() if isinstance(source, Path) else None))

    monkeypatch.setattr(docker, "transfer_command", transfer)
    archive = tmp_path / "archive"
    asyncio.run(session.export_workspace(WorkspaceExportRequest(archive)))
    with tarfile.open(archive) as bundle:
        assert bundle.getnames() == ["a.txt"]
    assert transfers[0][0][-2:] == (f"{_HELPER}:/workspace", "-")
    assert not (tmp_path / "archive.docker").exists()
    restore = tmp_path / "restore"
    restore.write_bytes(_tar(_file("b.txt", b"B")))
    asyncio.run(session.import_workspace(WorkspaceImportRequest(restore)))
    argv, payload = transfers[1]
    assert argv[-4:] == ("cp", "--archive", "-", f"{_HELPER}:/")
    assert payload is not None
    with tarfile.open(fileobj=io.BytesIO(payload)) as bundle:
        assert bundle.getnames() == ["workspace", "workspace/b.txt"]
    assert not (tmp_path / "restore.docker").exists()
    assert not fake.helpers


def test_a_failed_transfer_still_removes_the_helper_and_staging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeDocker()
    session = _session(monkeypatch, fake)
    asyncio.run(session._allocate_workspace())

    async def transfer(runner: object, argv: tuple[str, ...], **options: object) -> None:
        destination = options["destination"]
        assert isinstance(destination, Path)
        destination.write_bytes(b"partial")
        raise _cli.CommandError("engine cp failed", possibly_accepted=True)

    monkeypatch.setattr(docker, "transfer_command", transfer)
    with pytest.raises(SandboxBackendError, match="engine cp failed"):
        asyncio.run(session.export_workspace(WorkspaceExportRequest(tmp_path / "archive")))
    assert not fake.helpers
    assert not (tmp_path / "archive.docker").exists()


def test_workspace_transfers_need_the_owned_volume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeDocker()
    session = _session(monkeypatch, fake)
    with pytest.raises(SandboxCapabilityError, match="no workspace volume"):
        asyncio.run(session.export_workspace(WorkspaceExportRequest(tmp_path / "archive")))
    asyncio.run(session._allocate_workspace())
    fake.volumes.clear()
    with pytest.raises(SandboxBackendError, match="no longer exists"):
        asyncio.run(session.import_workspace(WorkspaceImportRequest(tmp_path / "archive")))


def test_root_snapshot_pauses_exports_and_resumes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeDocker()
    fake.statuses = ["running", "paused", "running"]
    session = _session(monkeypatch, fake)
    destination = tmp_path / "root"
    asyncio.run(session.snapshot_boundary(BoundarySnapshotRequest(_boundary(), destination)))
    assert _verbs(fake) == ["container inspect", "pause", "container inspect", "export", "unpause"]
    assert ("export", "--output", str(destination), _CONTAINER) in fake.calls
    assert destination.is_file()
    assert not session._paused


def test_a_failed_root_export_still_resumes_the_workload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeDocker()
    fake.statuses = ["running", "paused", "running"]
    fake.failing.add("export")
    session = _session(monkeypatch, fake)
    with pytest.raises(SandboxBackendError, match="export failed"):
        asyncio.run(
            session.snapshot_boundary(BoundarySnapshotRequest(_boundary(), tmp_path / "root"))
        )
    assert _verbs(fake)[-1] == "unpause"
    assert not session._paused


def test_root_snapshot_refuses_a_container_that_is_not_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeDocker()
    fake.statuses = ["exited"]
    with pytest.raises(SandboxExecutionError, match="only a running"):
        asyncio.run(
            _session(monkeypatch, fake).snapshot_boundary(
                BoundarySnapshotRequest(_boundary(), tmp_path / "r")
            )
        )
    assert "pause" not in _verbs(fake)


@pytest.mark.parametrize(
    "engine", [{"podman": True}, {"rootless": True, "cgroup_v2": False}], ids=["podman", "v1"]
)
def test_root_snapshots_fail_closed_without_a_qualified_freezer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, engine: dict[str, bool]
) -> None:
    fake = FakeDocker()
    session = _session(monkeypatch, fake, **engine)
    with pytest.raises(SandboxCapabilityError):
        asyncio.run(
            session.snapshot_boundary(BoundarySnapshotRequest(_boundary(), tmp_path / "root"))
        )
    assert not fake.calls


def test_root_import_runs_executions_from_an_owned_image_and_close_removes_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeDocker()
    session = _session(monkeypatch, fake)
    asyncio.run(session.import_root(RootImportRequest(tmp_path / "root")))
    imported = next(call for call in fake.calls if call[0] == "import")
    assert imported[1:3] == ("--change", f"LABEL {_OWNER}={_SANDBOX}")
    assert session._image_id == _IMPORTED
    assert session._image_environment == ()
    with pytest.raises(SandboxBackendError, match="cannot import another"):
        asyncio.run(session.import_root(RootImportRequest(tmp_path / "root")))
    asyncio.run(session.close())
    assert ("image", "rm", f"sha256:{_IMPORTED}") in fake.calls
    assert not fake.images
    calls = len(fake.calls)
    asyncio.run(session.close())
    assert len(fake.calls) == calls


def test_an_unowned_imported_image_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeDocker()
    fake.image_labels = {_OWNER: "0" * 32}
    session = _session(monkeypatch, fake)
    with pytest.raises(SandboxBackendError, match="owned image"):
        asyncio.run(session.import_root(RootImportRequest(tmp_path / "root")))
    assert session._image_id == "a" * 64
    with pytest.raises(TerminationVerificationError, match="identity is ambiguous"):
        asyncio.run(session.close())
    assert _IMPORTED in fake.images
    assert not any(call[:2] == ("image", "rm") for call in fake.calls)


def test_unverified_image_removal_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeDocker()
    session = _session(monkeypatch, fake)
    asyncio.run(session.import_root(RootImportRequest(tmp_path / "root")))
    fake.keep.add("image")
    with pytest.raises(TerminationVerificationError, match="snapshot image still exists"):
        asyncio.run(session.close())


def test_same_label_replacement_image_is_not_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeDocker()
    session = _session(monkeypatch, fake)
    asyncio.run(session.import_root(RootImportRequest(tmp_path / "root")))
    fake.images.pop(_IMPORTED)
    replacement = "1" * 64
    fake.images[replacement] = {_OWNER: _SANDBOX}
    with pytest.raises(TerminationVerificationError, match="unrecorded"):
        asyncio.run(session.close())
    assert replacement in fake.images
    assert not any(call[:2] == ("image", "rm") for call in fake.calls)


def test_sessions_without_instance_resources_close_without_engine_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeDocker()
    asyncio.run(_session(monkeypatch, fake).close())
    assert not fake.calls


def test_available_docker_reports_workspace_and_snapshots() -> None:
    report = docker._report(True, engine=_engine())
    assert report.capabilities[Capability.WORKSPACE].state is CapabilityState.SUPPORTED
    assert report.capabilities[Capability.SNAPSHOTS].state is CapabilityState.SUPPORTED
    v1 = docker._report(True, engine=_engine(rootless=True, cgroup_v2=False))
    assert v1.capabilities[Capability.WORKSPACE].state is CapabilityState.SUPPORTED
    assert v1.capabilities[Capability.SNAPSHOTS].state is CapabilityState.LIMITED
    compatible = docker._report(True, engine=_engine(podman=True))
    for capability in (Capability.WORKSPACE, Capability.SNAPSHOTS):
        assert compatible.capabilities[capability].state is CapabilityState.UNSUPPORTED


@pytest.mark.parametrize(
    "policy",
    [
        SandboxPolicy(workspace=True),
        SandboxPolicy(read_only_root=False),
    ],
)
def test_podmans_docker_api_refuses_workspaces_and_writable_roots(
    monkeypatch: pytest.MonkeyPatch, policy: SandboxPolicy
) -> None:
    fake = FakeDocker()
    monkeypatch.setattr(docker, "_invoke", fake.invoke)

    async def probe(self: DockerBackend) -> docker._Engine:
        return _engine(podman=True)

    monkeypatch.setattr(DockerBackend, "_probe", probe)
    with pytest.raises(SandboxCapabilityError, match="native Podman backend"):
        asyncio.run(
            DockerBackend(DockerBackendConfiguration(host="h", image="i")).prepare(
                PreparationRequest(policy, _SANDBOX)
            )
        )
    assert not fake.calls


def test_prepare_allocates_the_workspace_and_cleans_up_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeDocker()
    monkeypatch.setattr(docker, "_invoke", fake.invoke)

    async def probe(self: DockerBackend) -> docker._Engine:
        return _engine()

    monkeypatch.setattr(DockerBackend, "_probe", probe)
    backend = DockerBackend(DockerBackendConfiguration(host="h", image="i"))
    session = asyncio.run(
        backend.prepare(PreparationRequest(SandboxPolicy(workspace=True), _SANDBOX))
    )
    assert session.workspace_path == "/workspace"
    asyncio.run(session.close())
    assert not fake.volumes
    fake.owner = (0, 0)
    with pytest.raises(SandboxCapabilityError, match="ownership"):
        asyncio.run(backend.prepare(PreparationRequest(SandboxPolicy(workspace=True), _SANDBOX)))
    assert not fake.volumes
    assert not fake.helpers


@pytest.mark.parametrize(
    "policy",
    [
        SandboxPolicy(
            workspace=True, scratch_bytes=2**20, required_capabilities=(Capability.DISK_LIMIT,)
        ),
        SandboxPolicy(
            read_only_root=False,
            scratch_bytes=2**20,
            required_capabilities=(Capability.DISK_LIMIT,),
        ),
    ],
)
def test_disk_limit_cannot_be_required_with_unquoted_storage(
    monkeypatch: pytest.MonkeyPatch, policy: SandboxPolicy
) -> None:
    async def forbidden(self: DockerBackend) -> docker._Engine:
        raise AssertionError("the engine must not be contacted")

    monkeypatch.setattr(DockerBackend, "_probe", forbidden)
    with pytest.raises(SandboxCapabilityError, match="no quota"):
        asyncio.run(
            DockerBackend(DockerBackendConfiguration(host="h", image="i")).prepare(
                PreparationRequest(policy, _SANDBOX)
            )
        )


def test_reconcile_without_original_evidence_does_not_remove_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeDocker()
    fake.volumes[_VOLUME] = {"Name": _VOLUME, "Labels": {_OWNER: _SANDBOX}}
    fake.images[_IMPORTED] = {_OWNER: _SANDBOX}
    monkeypatch.setattr(docker, "_invoke", fake.invoke)

    async def probe(self: DockerBackend) -> docker._Engine:
        return _engine()

    monkeypatch.setattr(DockerBackend, "_probe", probe)
    with pytest.raises(SandboxCapabilityError, match="cannot reconcile"):
        asyncio.run(
            DockerBackend(DockerBackendConfiguration(host="h", image="i")).reconcile(
                ReconciliationRequest(_SANDBOX, _policy())
            )
        )
    assert _VOLUME in fake.volumes
    assert _IMPORTED in fake.images
    assert not fake.calls


def _policy():
    from isolattice import TerminationPolicy

    return TerminationPolicy(graceful_timeout=0.1, force_timeout=0.1, total_timeout=1)


_COPY = "import shutil, sys; shutil.copyfileobj(sys.stdin.buffer, sys.stdout.buffer)"


def test_transfer_command_streams_files_through_a_real_client(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_bytes(bytes(range(256)) * 9000)
    destination = tmp_path / "destination"
    asyncio.run(
        _cli.transfer_command(
            SubprocessRunner(),
            (sys.executable, "-c", _COPY),
            product="Test",
            operation="copy",
            timeout=60,
            max_bytes=10**7,
            source=source,
            destination=destination,
        )
    )
    assert destination.read_bytes() == source.read_bytes()


def test_transfer_command_caps_the_destination_and_reaps_the_client(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"x" * 4 * 1024 * 1024)
    with pytest.raises(SandboxBackendError, match="size limit"):
        asyncio.run(
            _cli.transfer_command(
                SubprocessRunner(),
                (sys.executable, "-c", _COPY),
                product="Test",
                operation="copy",
                timeout=60,
                max_bytes=1024,
                source=source,
                destination=tmp_path / "destination",
            )
        )


def test_transfer_command_never_overwrites_and_reports_failures(tmp_path: Path) -> None:
    existing = tmp_path / "existing"
    existing.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        asyncio.run(
            _cli.transfer_command(
                SubprocessRunner(),
                (sys.executable, "-c", "print('data')"),
                product="Test",
                operation="copy",
                timeout=60,
                max_bytes=1024,
                destination=existing,
            )
        )
    assert existing.read_bytes() == b"keep"
    with pytest.raises(_cli.CommandError, match="exit code 3"):
        asyncio.run(
            _cli.transfer_command(
                SubprocessRunner(),
                (sys.executable, "-c", "raise SystemExit(3)"),
                product="Test",
                operation="copy",
                timeout=60,
                max_bytes=1024,
            )
        )
