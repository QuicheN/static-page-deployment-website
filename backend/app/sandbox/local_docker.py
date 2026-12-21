"""Local Docker sandbox driver: DEVELOPMENT ONLY, for your own test repositories.

Plain Docker is not a safe boundary for strangers' code (a container escape or kernel bug
reaches your machine). Anything other than your own repos must use the E2B driver.
Docker also cannot filter egress by hostname, so any network policy other than NONE gives the
container full internet access.
"""

import asyncio
import io
import tarfile
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import docker
import structlog
from docker.errors import APIError, DockerException, ImageNotFound, NotFound
from docker.models.containers import Container

from app.sandbox.archive import extract_tar_bytes
from app.sandbox.base import ExecResult, NetworkPolicy, SandboxError, SandboxLimits

log = structlog.get_logger()

DEFAULT_IMAGE = "deploy-assistant-sandbox:1"
DOCKERFILE_DIR = Path(__file__).resolve().parents[3] / "docker" / "sandbox"
WORKDIR = "/workspace"
LABEL = "deploy-assistant.sandbox"
_KILLED_BY_TIMEOUT = 137  # 128 + SIGKILL, what `timeout -s KILL` reports


SANDBOX_UID = 1000  # the "node" user in the sandbox image


def _owned_by_sandbox_user(info: tarfile.TarInfo) -> tarfile.TarInfo:
    """Uploaded files must belong to the user commands run as, not to the host's uid."""
    info.uid = info.gid = SANDBOX_UID
    info.uname = info.gname = "node"
    return info


class LocalDockerSandbox:
    def __init__(self, client: docker.DockerClient, container: Container) -> None:
        self._client = client
        self._container = container
        self.id = container.id or ""
        self._destroyed = False

    async def exec(
        self,
        cmd: str,
        timeout: float = 60,  # noqa: ASYNC109  (enforced inside the container by `timeout`)
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
    ) -> ExecResult:
        # `timeout -s KILL` inside the container is what actually stops a runaway command;
        # the outer wait_for is only a backstop in case Docker itself hangs.
        wrapped = ["timeout", "-s", "KILL", str(int(max(1, timeout))), "sh", "-c", cmd]

        def run() -> ExecResult:
            result = self._container.exec_run(
                wrapped, environment=dict(env or {}), workdir=cwd or WORKDIR, demux=True
            )
            out, err = cast("tuple[bytes | None, bytes | None]", result.output or (None, None))
            code = result.exit_code if result.exit_code is not None else -1
            return ExecResult(
                exit_code=code,
                stdout=(out or b"").decode(errors="replace"),
                stderr=(err or b"").decode(errors="replace"),
                timed_out=code == _KILLED_BY_TIMEOUT,
            )

        return await self._call(run, backstop=timeout + 30)

    async def upload(self, local: Path, remote: str) -> None:
        def run() -> None:
            buf = io.BytesIO()
            remote_path = Path(remote)
            with tarfile.open(fileobj=buf, mode="w") as tar:
                tar.add(local, arcname=remote_path.name, filter=_owned_by_sandbox_user)
            buf.seek(0)
            self._mkdir(str(remote_path.parent))
            self._container.put_archive(str(remote_path.parent), buf.getvalue())

        await self._call(run)

    async def download_dir(self, remote: str, local: Path) -> None:
        def run() -> None:
            stream, _ = self._container.get_archive(remote)
            data = b"".join(stream)
            # Docker wraps the directory in a folder named after it; unpack then lift it out.
            staging = local.with_name(local.name + ".staging")
            extract_tar_bytes(data, staging)
            inner = staging / Path(remote.rstrip("/")).name
            local.parent.mkdir(parents=True, exist_ok=True)
            inner.rename(local)
            staging.rmdir()

        await self._call(run)

    async def set_network(self, policy: NetworkPolicy) -> None:
        def run() -> None:
            bridge = self._client.networks.get("bridge")
            self._container.reload()  # refresh which networks it is attached to
            attached = "bridge" in self._networks()
            if policy == NetworkPolicy.NONE:
                if attached:
                    bridge.disconnect(self._container)
                return
            log.warning(
                "local_docker_network_unrestricted",
                policy=policy.value,
                note="Docker cannot filter by hostname; the container has full internet.",
            )
            if not attached:
                bridge.connect(self._container)

        await self._call(run)

    async def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True

        def run() -> None:
            try:
                self._container.remove(force=True)
            except NotFound:
                pass  # already gone

        await self._call(run)

    # ---- helpers --------------------------------------------------------------------------

    def _networks(self) -> dict[str, Any]:
        return self._container.attrs.get("NetworkSettings", {}).get("Networks", {})

    def _mkdir(self, path: str) -> None:
        code, _ = self._container.exec_run(["mkdir", "-p", path])
        if code != 0:
            raise SandboxError(f"could not create {path} in the sandbox")

    @staticmethod
    async def _call(fn: Any, backstop: float | None = None) -> Any:
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn), timeout=backstop)
        except TimeoutError as exc:
            raise SandboxError("sandbox operation timed out") from exc
        except (DockerException, APIError, tarfile.TarError, OSError) as exc:
            raise SandboxError(f"sandbox operation failed: {type(exc).__name__}") from exc


class LocalDockerProvider:
    def __init__(self, image: str = DEFAULT_IMAGE, client: docker.DockerClient | None = None):
        self._image = image
        self._client = client or docker.from_env()
        self._warned = False

    async def create(self, limits: SandboxLimits | None = None) -> LocalDockerSandbox:
        limits = limits or SandboxLimits()
        if not self._warned:
            log.warning(
                "local_docker_sandbox_is_not_safe_for_untrusted_repos",
                note="Development only. Use E2B for anything but your own test repositories.",
            )
            self._warned = True
        try:
            container = await asyncio.to_thread(self._start, limits)
        except (DockerException, APIError) as exc:
            raise SandboxError(f"could not start sandbox: {type(exc).__name__}") from exc
        return LocalDockerSandbox(self._client, container)

    def _start(self, limits: SandboxLimits) -> Container:
        self._ensure_image()
        container = self._client.containers.run(
            self._image,
            command=["sleep", str(limits.wall_clock_seconds)],  # dies by itself at the limit
            name=f"sandbox-{uuid.uuid4().hex[:12]}",
            detach=True,
            labels={LABEL: "1"},
            user="node",
            working_dir=WORKDIR,
            network_mode="bridge",  # started attached so it CAN be detached: none-mode can't change
            mem_limit=f"{limits.memory_mb}m",
            memswap_limit=f"{limits.memory_mb}m",  # no swap: the memory cap is a hard cap
            nano_cpus=int(limits.cpu_count * 1_000_000_000),
            pids_limit=512,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
            auto_remove=False,  # destroy() removes it; keeps logs inspectable if start-up fails
        )
        try:
            self._client.networks.get("bridge").disconnect(container)  # no network by default
        except Exception:
            container.remove(force=True)
            raise
        return container

    def _ensure_image(self) -> None:
        try:
            self._client.images.get(self._image)
        except ImageNotFound:
            if not DOCKERFILE_DIR.is_dir():
                raise
            log.info("building_sandbox_image", image=self._image)
            self._client.images.build(path=str(DOCKERFILE_DIR), tag=self._image, rm=True)
