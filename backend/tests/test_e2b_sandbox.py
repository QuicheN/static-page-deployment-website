"""E2B driver tests against a fake SDK. They check OUR logic (result mapping, network policy,
transfers, limits). They cannot prove E2B's real behaviour: that needs a live E2B_API_KEY."""

import io
import tarfile
from pathlib import Path
from typing import Any

import pytest
from e2b import CommandExitException, SandboxException, TimeoutException

from app.core.config import Settings
from app.sandbox import e2b as e2b_module
from app.sandbox.base import ALLOWED_HOSTS, NetworkPolicy, SandboxError, SandboxLimits
from app.sandbox.e2b import E2BProvider, E2BSandbox, network_config
from app.sandbox.factory import get_sandbox_provider
from app.sandbox.local_docker import LocalDockerProvider


class FakeResult:
    def __init__(self, exit_code=0, stdout="", stderr="") -> None:
        self.exit_code, self.stdout, self.stderr = exit_code, stdout, stderr


class FakeCommands:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.handler = lambda cmd: FakeResult(stdout="ok")

    async def run(self, cmd: str, **kw: Any):
        self.calls.append({"cmd": cmd, **kw})
        return self.handler(cmd)


class FakeFiles:
    def __init__(self) -> None:
        self.written: dict[str, bytes] = {}
        self.to_read: dict[str, bytes] = {}

    async def write(self, path: str, data: bytes) -> None:
        self.written[path] = data

    async def read(self, path: str, format: str = "text") -> bytes:
        return self.to_read[path]


class FakeSdkSandbox:
    sandbox_id = "sbx-123"

    def __init__(self) -> None:
        self.commands, self.files = FakeCommands(), FakeFiles()
        self.network_updates: list[dict] = []
        self.killed = 0
        self.kill_error: Exception | None = None

    async def update_network(self, network: dict) -> None:
        self.network_updates.append(network)

    async def kill(self) -> bool:
        self.killed += 1
        if self.kill_error:
            raise self.kill_error
        return True


@pytest.fixture
def sdk() -> FakeSdkSandbox:
    return FakeSdkSandbox()


@pytest.fixture
def sandbox(sdk: FakeSdkSandbox) -> E2BSandbox:
    return E2BSandbox(sdk)  # type: ignore[arg-type]


# ---- exec -------------------------------------------------------------------------------------


async def test_exec_success_passes_env_cwd_and_timeout(sandbox: E2BSandbox, sdk) -> None:
    sdk.commands.handler = lambda cmd: FakeResult(0, "out", "err")
    r = await sandbox.exec("ls", timeout=33, env={"A": "1"}, cwd="/work")
    assert (r.exit_code, r.stdout, r.stderr, r.ok) == (0, "out", "err", True)
    call = sdk.commands.calls[0]
    assert call["envs"] == {"A": "1"} and call["cwd"] == "/work" and call["timeout"] == 33


async def test_nonzero_exit_is_a_result_not_an_exception(sandbox: E2BSandbox, sdk) -> None:
    def fail(_: str):
        raise CommandExitException(stderr="boom", stdout="partial", exit_code=3, error=None)

    sdk.commands.handler = fail
    r = await sandbox.exec("false")
    assert (r.exit_code, r.stdout, r.stderr, r.ok) == (3, "partial", "boom", False)


async def test_timeout_is_reported(sandbox: E2BSandbox, sdk) -> None:
    def slow(_: str):
        raise TimeoutException("too slow")

    sdk.commands.handler = slow
    r = await sandbox.exec("sleep 99", timeout=1)
    assert r.timed_out and not r.ok


async def test_sandbox_failure_becomes_sandbox_error(sandbox: E2BSandbox, sdk) -> None:
    def broken(_: str):
        raise SandboxException("sandbox not found")

    sdk.commands.handler = broken
    with pytest.raises(SandboxError):
        await sandbox.exec("echo hi")


# ---- network policy ---------------------------------------------------------------------------


def test_none_policy_turns_internet_off() -> None:
    assert network_config(NetworkPolicy.NONE) == {"allow_internet_access": False}


@pytest.mark.parametrize("policy", [NetworkPolicy.GIT_HOSTS, NetworkPolicy.PACKAGE_REGISTRIES])
def test_other_policies_deny_everything_then_allow_named_hosts(policy: NetworkPolicy) -> None:
    cfg = network_config(policy)
    assert cfg["deny_out"] == ["0.0.0.0/0"]
    assert cfg["allow_out"] == list(ALLOWED_HOSTS[policy])
    assert "0.0.0.0/0" not in cfg["allow_out"] and "*" not in cfg["allow_out"]


def test_registry_policy_has_npm_but_git_policy_does_not() -> None:
    assert "registry.npmjs.org" in network_config(NetworkPolicy.PACKAGE_REGISTRIES)["allow_out"]
    assert "registry.npmjs.org" not in network_config(NetworkPolicy.GIT_HOSTS)["allow_out"]
    assert "github.com" in network_config(NetworkPolicy.GIT_HOSTS)["allow_out"]


async def test_set_network_sends_the_full_configuration(sandbox: E2BSandbox, sdk) -> None:
    await sandbox.set_network(NetworkPolicy.GIT_HOSTS)
    await sandbox.set_network(NetworkPolicy.NONE)
    assert sdk.network_updates == [
        network_config(NetworkPolicy.GIT_HOSTS),
        {"allow_internet_access": False},
    ]  # each call replaces the previous: the second does not inherit the first's allow-list


async def test_set_network_failure_is_a_sandbox_error(sandbox: E2BSandbox, sdk) -> None:
    async def boom(_: dict) -> None:
        raise SandboxException("nope")

    sdk.update_network = boom  # type: ignore[method-assign]
    with pytest.raises(SandboxError):
        await sandbox.set_network(NetworkPolicy.GIT_HOSTS)


# ---- files ------------------------------------------------------------------------------------


async def test_upload_file(sandbox: E2BSandbox, sdk, tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("alpha")
    await sandbox.upload(tmp_path / "a.txt", "/home/user/in/a.txt")
    assert sdk.files.written["/home/user/in/a.txt"] == b"alpha"
    assert any("mkdir -p /home/user/in" in c["cmd"] for c in sdk.commands.calls)


async def test_upload_directory_sends_a_tar_and_unpacks_it(
    sandbox: E2BSandbox, sdk, tmp_path: Path
) -> None:
    tree = tmp_path / "src"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "b.txt").write_text("beta")
    await sandbox.upload(tree, "/home/user/in/tree")
    ((archive_path, archive),) = sdk.files.written.items()
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        assert "tree/sub/b.txt" in tar.getnames()  # rooted at the remote name
    untar = [c["cmd"] for c in sdk.commands.calls if "tar xzf" in c["cmd"]]
    assert untar and archive_path in untar[0] and "-C /home/user/in" in untar[0]


def _tar_of(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


async def test_download_dir_extracts_the_archive(sandbox: E2BSandbox, sdk, tmp_path: Path) -> None:
    sdk.files.to_read = {}

    def make_archive(cmd: str):
        if "tar czf" in cmd:
            archive_path = cmd.split("tar czf ")[1].split()[0]
            sdk.files.to_read[archive_path] = _tar_of({"./index.html": b"<h1>", "./a/b.js": b"1"})
        return FakeResult()

    sdk.commands.handler = make_archive
    await sandbox.download_dir("/home/user/dist", tmp_path / "out")
    assert (tmp_path / "out" / "index.html").read_bytes() == b"<h1>"
    assert (tmp_path / "out" / "a" / "b.js").read_bytes() == b"1"


async def test_download_dir_rejects_a_path_traversal_archive(
    sandbox: E2BSandbox, sdk, tmp_path: Path
) -> None:
    def make_archive(cmd: str):
        if "tar czf" in cmd:
            archive_path = cmd.split("tar czf ")[1].split()[0]
            sdk.files.to_read[archive_path] = _tar_of({"../escaped.txt": b"x"})
        return FakeResult()

    sdk.commands.handler = make_archive
    with pytest.raises(SandboxError):
        await sandbox.download_dir("/home/user/dist", tmp_path / "out")
    assert not (tmp_path / "escaped.txt").exists()


async def test_download_dir_when_tar_fails(sandbox: E2BSandbox, sdk, tmp_path: Path) -> None:
    sdk.commands.handler = lambda cmd: FakeResult(2, "", "No such directory")
    with pytest.raises(SandboxError):
        await sandbox.download_dir("/nope", tmp_path / "out")


async def test_paths_with_spaces_and_shell_characters_are_quoted(
    sandbox: E2BSandbox, sdk, tmp_path: Path
) -> None:
    def make_archive(cmd: str):
        if "tar czf" in cmd:
            archive_path = cmd.split("tar czf ")[1].split()[0]
            sdk.files.to_read[archive_path] = _tar_of({"./x": b"1"})
        return FakeResult()

    sdk.commands.handler = make_archive
    await sandbox.download_dir("/tmp/my dir; rm -rf /", tmp_path / "out")
    tar_cmd = next(c["cmd"] for c in sdk.commands.calls if "tar czf" in c["cmd"])
    assert "'/tmp/my dir; rm -rf /'" in tar_cmd  # one quoted argument, not a second command


# ---- lifecycle --------------------------------------------------------------------------------


async def test_destroy_is_idempotent(sandbox: E2BSandbox, sdk) -> None:
    await sandbox.destroy()
    await sandbox.destroy()
    assert sdk.killed == 1


async def test_destroy_tolerates_an_already_dead_sandbox(sandbox: E2BSandbox, sdk) -> None:
    sdk.kill_error = SandboxException("not found")
    await sandbox.destroy()  # must not raise: cleanup runs in `finally` blocks


# ---- provider ---------------------------------------------------------------------------------


async def test_provider_creates_with_no_internet_and_the_requested_limits(
    monkeypatch: pytest.MonkeyPatch, sdk
) -> None:
    seen: dict[str, Any] = {}

    async def fake_create(**kwargs: Any) -> FakeSdkSandbox:
        seen.update(kwargs)
        return sdk

    monkeypatch.setattr(e2b_module.AsyncSandbox, "create", fake_create)
    sb = await E2BProvider("key-abc", template="tmpl").create(
        SandboxLimits(cpu_count=4, memory_mb=1024, wall_clock_seconds=300)
    )
    assert sb.id == "sbx-123"
    assert seen["allow_internet_access"] is False  # the default is NO network
    assert (seen["cpu_count"], seen["memory_mb"], seen["timeout"]) == (4, 1024, 300)
    assert seen["template"] == "tmpl" and seen["api_key"] == "key-abc"


async def test_provider_wraps_start_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(**_: Any):
        raise SandboxException("no capacity")

    monkeypatch.setattr(e2b_module.AsyncSandbox, "create", fail)
    with pytest.raises(SandboxError):
        await E2BProvider("key").create()


def test_provider_requires_an_api_key() -> None:
    with pytest.raises(SandboxError):
        E2BProvider("")


# ---- factory ----------------------------------------------------------------------------------


def test_factory_picks_the_configured_provider() -> None:
    assert isinstance(
        get_sandbox_provider(
            Settings.model_validate({"sandbox_provider": "e2b", "e2b_api_key": "k"})
        ),
        E2BProvider,
    )
    assert isinstance(
        get_sandbox_provider(Settings.model_validate({"sandbox_provider": "local_docker"})),
        LocalDockerProvider,
    )
    with pytest.raises(SandboxError):
        get_sandbox_provider(Settings.model_validate({"sandbox_provider": "carrier-pigeon"}))
    with pytest.raises(SandboxError):  # e2b selected but no key configured
        get_sandbox_provider(Settings.model_validate({"sandbox_provider": "e2b"}))
