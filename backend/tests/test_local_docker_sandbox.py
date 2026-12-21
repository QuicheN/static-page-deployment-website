"""Local Docker sandbox tests. They need a running Docker daemon.

The sandbox image is built on first use."""

import time
from pathlib import Path

import docker
import pytest
from docker.errors import NotFound

from app.sandbox.base import NetworkPolicy, SandboxError, SandboxLimits
from app.sandbox.local_docker import LABEL, LocalDockerProvider, LocalDockerSandbox


@pytest.fixture(scope="session")
def docker_client():
    client = docker.from_env()
    yield client
    for c in client.containers.list(all=True, filters={"label": LABEL}):  # leftovers from failures
        c.remove(force=True)


@pytest.fixture(scope="session")
def provider(docker_client) -> LocalDockerProvider:
    p = LocalDockerProvider(client=docker_client)
    p._ensure_image()  # build once up front so individual tests are not charged for it
    return p


@pytest.fixture
async def sandbox(provider: LocalDockerProvider):
    sb = await provider.create(SandboxLimits(memory_mb=256, wall_clock_seconds=120))
    yield sb
    await sb.destroy()


# ---- running commands -------------------------------------------------------------------------


async def test_exec_captures_output_and_exit_code(sandbox: LocalDockerSandbox) -> None:
    ok = await sandbox.exec("echo hello; echo oops 1>&2")
    assert (ok.exit_code, ok.stdout.strip(), ok.stderr.strip(), ok.ok) == (0, "hello", "oops", True)
    bad = await sandbox.exec("exit 7")
    assert bad.exit_code == 7 and not bad.ok and not bad.timed_out  # a failing command is a result


async def test_env_and_cwd(sandbox: LocalDockerSandbox) -> None:
    r = await sandbox.exec("echo $GREETING; pwd", env={"GREETING": "hi"})
    assert r.stdout.split() == ["hi", "/workspace"]
    r2 = await sandbox.exec("pwd", cwd="/tmp")
    assert r2.stdout.strip() == "/tmp"


async def test_runs_unprivileged_with_no_capabilities(sandbox: LocalDockerSandbox) -> None:
    assert (await sandbox.exec("id -u")).stdout.strip() != "0"
    caps = await sandbox.exec("grep CapEff /proc/self/status")
    assert caps.stdout.split()[-1] == "0" * 16


async def test_host_environment_is_not_visible(
    sandbox: LocalDockerSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SECRET_ENCRYPTION_KEY", "host-only-secret-value")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "host-only-secret-value-2")
    out = (await sandbox.exec("env")).stdout
    assert "host-only-secret-value" not in out
    assert "SECRET_ENCRYPTION_KEY" not in out and "DATABASE_URL" not in out


async def test_timeout_kills_a_runaway_command(sandbox: LocalDockerSandbox) -> None:
    start = time.monotonic()
    r = await sandbox.exec("sleep 60", timeout=2)
    assert r.timed_out and not r.ok
    assert time.monotonic() - start < 15
    assert (await sandbox.exec("echo still alive")).ok  # the sandbox itself survives


async def test_memory_limit_is_enforced(sandbox: LocalDockerSandbox) -> None:
    # The sandbox fixture caps memory at 256 MB; allocating 1 GB must be killed, not succeed.
    r = await sandbox.exec(
        "node -e \"const b=Buffer.alloc(1024*1024*1024,1);console.log('allocated',b.length)\"",
        timeout=60,
    )
    assert r.exit_code == 137 and "allocated" not in r.stdout  # 137 = killed (out of memory)


# ---- network ----------------------------------------------------------------------------------


async def _has_network_interface(sb: LocalDockerSandbox) -> bool:
    return "eth0" in (await sb.exec("cat /proc/net/dev")).stdout


async def test_no_network_by_default(sandbox: LocalDockerSandbox) -> None:
    assert not await _has_network_interface(sandbox)
    connect = await sandbox.exec(
        "node -e \"require('net').connect({host:'1.1.1.1',port:443,timeout:3000})"
        ".on('connect',()=>process.exit(0))"
        ".on('error',(e)=>{console.log(e.code);process.exit(1)})"
        ".on('timeout',()=>process.exit(2))\"",
        timeout=15,
    )
    # node ran (not "command not found") and failed specifically because there is no route
    assert connect.exit_code == 1 and "ENETUNREACH" in connect.stdout


async def test_network_can_be_enabled_and_cut_again(sandbox: LocalDockerSandbox) -> None:
    await sandbox.set_network(NetworkPolicy.GIT_HOSTS)
    assert await _has_network_interface(sandbox)
    await sandbox.set_network(NetworkPolicy.GIT_HOSTS)  # repeating is harmless
    await sandbox.set_network(NetworkPolicy.NONE)
    assert not await _has_network_interface(sandbox)
    await sandbox.set_network(NetworkPolicy.NONE)


# ---- files ------------------------------------------------------------------------------------


async def test_upload_file_and_directory(sandbox: LocalDockerSandbox, tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("alpha")
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "b.txt").write_text("beta")

    await sandbox.upload(tmp_path / "a.txt", "/workspace/in/a.txt")
    await sandbox.upload(tree, "/workspace/in/tree")
    out = await sandbox.exec("cat in/a.txt in/tree/sub/b.txt")
    assert out.stdout == "alphabeta"


async def test_download_dir_round_trip(sandbox: LocalDockerSandbox, tmp_path: Path) -> None:
    await sandbox.exec("mkdir -p out/deep && echo one > out/index.html && echo two > out/deep/x.js")
    dest = tmp_path / "result"
    await sandbox.download_dir("/workspace/out", dest)
    assert (dest / "index.html").read_text() == "one\n"
    assert (dest / "deep" / "x.js").read_text() == "two\n"


async def test_download_refuses_links_that_escape(
    sandbox: LocalDockerSandbox, tmp_path: Path
) -> None:
    """A repo can plant a symlink to try to read files outside what we asked for."""
    await sandbox.exec("mkdir out && ln -s /etc/passwd out/evil && echo ok > out/fine.txt")
    dest = tmp_path / "result"
    with pytest.raises(SandboxError):
        await sandbox.download_dir("/workspace/out", dest)
    assert not (tmp_path / "passwd").exists()
    assert not (dest / "evil").exists()


async def test_download_of_missing_dir_is_a_sandbox_error(
    sandbox: LocalDockerSandbox, tmp_path: Path
) -> None:
    with pytest.raises(SandboxError):
        await sandbox.download_dir("/workspace/nope", tmp_path / "x")


# ---- lifecycle --------------------------------------------------------------------------------


async def test_destroy_removes_the_container_and_is_idempotent(
    provider: LocalDockerProvider, docker_client
) -> None:
    sb = await provider.create(SandboxLimits(wall_clock_seconds=60))
    docker_client.containers.get(sb.id)  # exists
    await sb.destroy()
    await sb.destroy()  # second call is a no-op
    with pytest.raises(NotFound):
        docker_client.containers.get(sb.id)


async def test_commands_after_destroy_fail_clearly(provider: LocalDockerProvider) -> None:
    sb = await provider.create(SandboxLimits(wall_clock_seconds=60))
    await sb.destroy()
    with pytest.raises(SandboxError):
        await sb.exec("echo hi")


async def test_each_sandbox_is_isolated(provider: LocalDockerProvider) -> None:
    a = await provider.create(SandboxLimits(wall_clock_seconds=60))
    b = await provider.create(SandboxLimits(wall_clock_seconds=60))
    try:
        await a.exec("echo secret > /workspace/only-in-a.txt")
        assert not (await b.exec("cat /workspace/only-in-a.txt")).ok
        assert a.id != b.id
    finally:
        await a.destroy()
        await b.destroy()
