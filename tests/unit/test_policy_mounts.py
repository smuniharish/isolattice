from __future__ import annotations

import asyncio
import os
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from hypothesis import given
from hypothesis import strategies as st

from isolattice import (
    BindMount,
    Capability,
    CapabilityState,
    EgressRule,
    ExecutionRequest,
    NetworkAccess,
    PodmanBackend,
    PodmanBackendConfiguration,
    SandboxCapabilityError,
    SandboxPolicy,
)
from isolattice.backend import PreparationRequest
from isolattice.backends import (
    _mounts,
    docker,
    kubernetes,
    podman,
    windows,
    windows_appcontainer,
)
from isolattice.configuration import policy_from_mapping
from isolattice.models import MAX_BIND_MOUNTS, PROXY_ENVIRONMENT
from isolattice.remote import client as remote_client
from isolattice.runtime import _with_egress_proxy
from tests.unit.test_podman_contract import boundary, configuration, engine

if TYPE_CHECKING:
    from isolattice.backend import Boundary

SOURCE = "C:\\data" if os.name == "nt" else "/srv/data"


def test_bind_mount_defaults_are_read_only_and_non_executable() -> None:
    mount = BindMount(SOURCE, "/data")
    assert mount.read_only
    assert not mount.executable


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("relative", "/data"),
        ("\\\\server\\share", "/data"),
        (SOURCE, "data"),
        (SOURCE, "/"),
        (SOURCE, "/data/../etc"),
        (SOURCE, "/data/"),
        (SOURCE, "/proc"),
        (SOURCE, "/dev/shm"),
        (SOURCE, "/workspace/inner"),
        (SOURCE, "/tmp"),
        (SOURCE, "/da,ta"),
        (SOURCE + "\n", "/data"),
        ("", "/data"),
    ],
)
def test_bind_mount_rejects_unsafe_paths(source: str, target: str) -> None:
    with pytest.raises(ValueError, match="mount"):
        BindMount(source, target)


def test_bind_mount_requires_bool_flags() -> None:
    with pytest.raises(TypeError):
        BindMount(SOURCE, "/data", read_only=1)  # pyrefly: ignore[bad-argument-type]


@given(
    st.sampled_from(["/proc", "/sys", "/dev", "/tmp", "/run", "/workspace"]),
    st.lists(st.from_regex(r"[a-z0-9]{1,8}", fullmatch=True), max_size=3),
)
def test_reserved_targets_and_descendants_are_refused(root: str, parts: list[str]) -> None:
    with pytest.raises(ValueError, match="reserved"):
        BindMount(SOURCE, "/".join([root, *parts]))


def test_mounts_require_the_capability_automatically() -> None:
    policy = SandboxPolicy(mounts=(BindMount(SOURCE, "/data"),))
    assert Capability.BIND_MOUNTS in policy.required_capabilities
    assert isinstance(policy.mounts, tuple)


def test_bind_mount_capability_needs_mounts() -> None:
    with pytest.raises(ValueError, match="bind_mounts"):
        SandboxPolicy(required_capabilities=(Capability.BIND_MOUNTS,))


@pytest.mark.parametrize(
    "targets",
    [("/data", "/data"), ("/data", "/data/inner"), ("/a/b", "/a")],
)
def test_mount_targets_must_not_nest(targets: tuple[str, str]) -> None:
    with pytest.raises(ValueError, match="nest"):
        SandboxPolicy(mounts=tuple(BindMount(SOURCE, target) for target in targets))


def test_mount_count_is_bounded() -> None:
    mounts = tuple(BindMount(SOURCE, f"/m{index}") for index in range(MAX_BIND_MOUNTS + 1))
    with pytest.raises(ValueError, match="at most"):
        SandboxPolicy(mounts=mounts)


def test_mounts_must_be_bind_mount_values() -> None:
    with pytest.raises(TypeError):
        SandboxPolicy(mounts=("/data",))  # pyrefly: ignore[bad-argument-type]


def proxy_policy(proxy: str, rule: EgressRule) -> SandboxPolicy:
    return SandboxPolicy(
        network=NetworkAccess.ALLOWLIST, egress_allowlist=(rule,), egress_proxy=proxy
    )


def test_egress_proxy_needs_an_allowlist_rule_for_the_proxy() -> None:
    policy = proxy_policy("http://10.0.0.5:3128", EgressRule("10.0.0.5/32", ports=(3128,)))
    assert policy.egress_proxy == "http://10.0.0.5:3128"
    proxy_policy("socks5://[2001:db8::1]:1080", EgressRule("2001:db8::/64"))
    with pytest.raises(ValueError, match="permit TCP"):
        proxy_policy("http://10.0.0.5:3128", EgressRule("10.0.0.5/32", ports=(80,)))
    with pytest.raises(ValueError, match="permit TCP"):
        proxy_policy("http://10.0.0.5:3128", EgressRule("10.0.1.0/24"))


@pytest.mark.parametrize(
    "proxy",
    ["proxy.example:3128", "https://10.0.0.5:3128", "http://10.0.0.5", "http://10.0.0.5:0"],
)
def test_egress_proxy_must_be_a_literal_ip_url(proxy: str) -> None:
    with pytest.raises(ValueError, match="egress_proxy"):
        proxy_policy(proxy, EgressRule("10.0.0.0/8"))


@pytest.mark.parametrize("network", [NetworkAccess.NONE, NetworkAccess.ENABLED])
def test_egress_proxy_requires_an_allowlist(network: NetworkAccess) -> None:
    with pytest.raises(ValueError, match="ALLOWLIST"):
        SandboxPolicy(network=network, egress_proxy="http://10.0.0.5:3128")


def test_egress_proxy_is_injected_into_requests() -> None:
    request = ExecutionRequest(argv=("/bin/true",), environment={"KEEP": "1"})
    assert _with_egress_proxy(request, None) is request
    injected = _with_egress_proxy(request, "http://10.0.0.5:3128")
    assert injected.environment["KEEP"] == "1"
    for name in PROXY_ENVIRONMENT:
        assert injected.environment[name] == "http://10.0.0.5:3128"
    same = ExecutionRequest(argv=("/bin/true",), environment={"HTTP_PROXY": "http://10.0.0.5:3128"})
    assert _with_egress_proxy(same, "http://10.0.0.5:3128").environment["https_proxy"]
    conflicting = ExecutionRequest(argv=("/bin/true",), environment={"https_proxy": "http://x"})
    with pytest.raises(ValueError, match="https_proxy"):
        _with_egress_proxy(conflicting, "http://10.0.0.5:3128")


def test_configuration_parses_mounts_and_proxy(tmp_path: Path) -> None:
    policy = policy_from_mapping(
        {
            "mounts": [
                {"source": str(tmp_path), "target": "/data"},
                {"source": str(tmp_path), "target": "/out", "read_only": False},
            ],
        }
    )
    assert policy.mounts[1] == BindMount(str(tmp_path), "/out", read_only=False)
    with pytest.raises(ValueError, match="unknown keys: x"):
        policy_from_mapping({"mounts": [{"source": str(tmp_path), "target": "/d", "x": 1}]})
    proxied = policy_from_mapping(
        {
            "network": "allowlist",
            "egress_allowlist": [{"cidr": "10.0.0.5/32", "ports": [3128]}],
            "egress_proxy": "http://10.0.0.5:3128",
        }
    )
    assert proxied.egress_proxy == "http://10.0.0.5:3128"


@pytest.mark.parametrize(
    "report",
    [
        docker._report(True),
        kubernetes._report(True),
        windows._report(True),
        windows_appcontainer._report(True, True),
    ],
)
def test_other_backends_do_not_claim_bind_mounts(report: object) -> None:
    assert report.capabilities[Capability.BIND_MOUNTS].state is CapabilityState.UNSUPPORTED  # pyrefly: ignore[missing-attribute]


def test_remote_sessions_refuse_mounts() -> None:
    with pytest.raises(SandboxCapabilityError, match="bind_mounts"):
        remote_client._reject_unproxied(SandboxPolicy(mounts=(BindMount(SOURCE, "/data"),)))


def test_machine_path_translation() -> None:
    assert _mounts.machine_path("C:\\Users\\me\\data") == "/mnt/c/Users/me/data"
    with pytest.raises(SandboxCapabilityError):
        _mounts.machine_path("\\\\server\\share\\data")


def test_resolve_mounts_accepts_directories_and_files(tmp_path: Path) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    document = tmp_path / "document.txt"
    document.write_text("hello")
    resolved = asyncio.run(
        _mounts.resolve_mounts(
            (BindMount(str(folder), "/folder"), BindMount(str(document), "/document"))
        )
    )
    assert [item.host_path for item in resolved] == [
        str(folder.resolve()),
        str(document.resolve()),
    ]
    if os.name == "nt":
        assert resolved[0].engine_path.startswith("/mnt/")
    else:
        assert resolved[0].engine_path == resolved[0].host_path
    assert resolved[0].options() == ("ro", "nosuid", "nodev", "noexec")
    writable = BindMount(str(folder), "/w", read_only=False, executable=True)
    assert asyncio.run(_mounts.resolve_mounts((writable,)))[0].options() == (
        "rw",
        "nosuid",
        "nodev",
    )


def test_resolve_mounts_refuses_missing_and_root_sources(tmp_path: Path) -> None:
    with pytest.raises(SandboxCapabilityError, match="does not exist"):
        asyncio.run(_mounts.resolve_mounts((BindMount(str(tmp_path / "missing"), "/d"),)))
    root = Path(tmp_path.anchor)
    with pytest.raises(SandboxCapabilityError, match="root"):
        asyncio.run(_mounts.resolve_mounts((BindMount(str(root), "/d"),)))


@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX device node")
def test_resolve_mounts_refuses_devices() -> None:
    with pytest.raises(SandboxCapabilityError, match="regular file"):
        asyncio.run(_mounts.resolve_mounts((BindMount("/dev/null", "/d"),)))


def resolved_mount(read_only: bool = True, executable: bool = False) -> _mounts.ResolvedMount:
    return _mounts.ResolvedMount(
        BindMount(SOURCE, "/data", read_only=read_only, executable=executable),
        SOURCE,
        "/srv/engine/data",
    )


def mounted_configuration(read_only: bool = True, executable: bool = False) -> dict[str, object]:
    data = configuration()
    options = ["nosuid", "nodev", "rbind"]
    if not executable:
        options.insert(2, "noexec")
    flags = ",".join((["ro"] if read_only else ["rw"]) + options)
    host = data["HostConfig"]
    assert isinstance(host, dict)
    host["Binds"] = [f"/srv/engine/data:/data:{flags},rprivate"]
    data["Mounts"] = [
        {
            "Type": "bind",
            "Source": "/srv/engine/data",
            "Destination": "/data",
            "Options": options,
            "RW": not read_only,
        }
    ]
    return data


def validate(
    session: podman._PodmanSession, data: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def inspect(_: Boundary) -> dict[str, object]:
        return data

    monkeypatch.setattr(session, "_inspect", inspect)
    asyncio.run(session._validate(boundary(), ExecutionRequest(argv=("/bin/echo", "hello"))))


@pytest.mark.parametrize(("read_only", "executable"), [(True, False), (False, True)])
def test_podman_accepts_exactly_the_requested_bind(
    read_only: bool, executable: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount = resolved_mount(read_only, executable)
    session = podman._PodmanSession(engine(), mounts=(mount,))
    arguments = session._instance_arguments()
    expected = (
        f"type=bind,src={SOURCE},dst=/data,ro={'true' if read_only else 'false'},"
        "nosuid=true,nodev=true" + ("" if executable else ",noexec=true")
    )
    assert ("--mount", expected) == arguments[arguments.index("--mount") :][:2]
    validate(session, mounted_configuration(read_only, executable), monkeypatch)


def corrupt_writable(data: dict[str, object]) -> None:
    mounts = data["Mounts"]
    assert isinstance(mounts, list)
    mounts[0]["RW"] = True


def corrupt_source(data: dict[str, object]) -> None:
    mounts = data["Mounts"]
    assert isinstance(mounts, list)
    mounts[0]["Source"] = "/etc"


def corrupt_exec(data: dict[str, object]) -> None:
    mounts = data["Mounts"]
    assert isinstance(mounts, list)
    mounts[0]["Options"] = ["nosuid", "nodev", "rbind"]


def corrupt_suid(data: dict[str, object]) -> None:
    host = data["HostConfig"]
    assert isinstance(host, dict)
    host["Binds"] = ["/srv/engine/data:/data:ro,nodev,noexec,rprivate"]


def add_extra(data: dict[str, object]) -> None:
    host = data["HostConfig"]
    mounts = data["Mounts"]
    assert isinstance(host, dict)
    assert isinstance(mounts, list)
    host["Binds"].append("/:/host:rw")
    mounts.append({"Type": "bind", "Source": "/", "Destination": "/host", "RW": True})


def remove_bind(data: dict[str, object]) -> None:
    host = data["HostConfig"]
    assert isinstance(host, dict)
    host["Binds"] = []
    data["Mounts"] = []


def publish_port(data: dict[str, object]) -> None:
    host = data["HostConfig"]
    assert isinstance(host, dict)
    host["PortBindings"] = {"80/tcp": [{"HostPort": "8080"}]}


def publish_all(data: dict[str, object]) -> None:
    host = data["HostConfig"]
    assert isinstance(host, dict)
    host["PublishAllPorts"] = True


@pytest.mark.parametrize(
    "corrupt",
    [
        corrupt_writable,
        corrupt_source,
        corrupt_exec,
        corrupt_suid,
        add_extra,
        remove_bind,
        publish_port,
        publish_all,
    ],
)
def test_podman_refuses_mismatched_binds_and_ports(
    corrupt: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = podman._PodmanSession(engine(), mounts=(resolved_mount(),))
    data = deepcopy(mounted_configuration())
    corrupt(data)  # pyrefly: ignore[not-callable]
    with pytest.raises(SandboxCapabilityError):
        validate(session, data, monkeypatch)


def test_podman_verifies_the_enabled_network_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    session = podman._PodmanSession(engine(), network="pasta")
    data = configuration()
    host = data["HostConfig"]
    assert isinstance(host, dict)
    with pytest.raises(SandboxCapabilityError):
        validate(session, deepcopy(data), monkeypatch)
    host["NetworkMode"] = "pasta"
    validate(session, data, monkeypatch)


@pytest.mark.parametrize(
    ("rootless", "command", "expected"),
    [
        (True, "pasta", "pasta"),
        (True, "slirp4netns", "slirp4netns"),
        (False, "", "bridge"),
        (True, "", None),
    ],
)
def test_podman_selects_an_explicit_enabled_network(
    rootless: bool, command: str, expected: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        backend = PodmanBackend(
            PodmanBackendConfiguration(connection="explicit", image="local", allow_rootful=True)
        )

        async def probe() -> podman._Engine:
            return replace(engine(), rootless=rootless, rootless_network=command)

        async def allocate(*args: object, **kwargs: object) -> None:
            return None

        monkeypatch.setattr(backend, "_probe", probe)
        monkeypatch.setattr(podman._PodmanSession, "_allocate_instance", allocate)
        policy = SandboxPolicy(network=NetworkAccess.ENABLED)
        if expected is None:
            with pytest.raises(SandboxCapabilityError, match="user-mode network"):
                await backend.prepare(PreparationRequest(policy, "sandbox"))
            return
        session = await backend.prepare(PreparationRequest(policy, "sandbox"))
        assert isinstance(session, podman._PodmanSession)
        assert session._network == expected

    asyncio.run(check())


def test_podman_refuses_allowlists_and_checkpointed_mounts(tmp_path: Path) -> None:
    async def check() -> None:
        backend = PodmanBackend(
            PodmanBackendConfiguration(connection="not-contacted", image="not-contacted")
        )
        with pytest.raises(SandboxCapabilityError, match="allowlist"):
            await backend.prepare(
                PreparationRequest(
                    SandboxPolicy(
                        network=NetworkAccess.ALLOWLIST,
                        egress_allowlist=(EgressRule("192.0.2.0/24"),),
                    ),
                    "sandbox",
                )
            )
        with pytest.raises(SandboxCapabilityError, match="bind mounts"):
            await backend.prepare(
                PreparationRequest(
                    SandboxPolicy(
                        mounts=(BindMount(str(tmp_path), "/data"),),
                        required_capabilities=(Capability.CHECKPOINTS,),
                    ),
                    "sandbox",
                )
            )

    asyncio.run(check())
