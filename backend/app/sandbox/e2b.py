"""E2B sandbox driver: the one to use for any repository you do not own.

Written against the e2b Python SDK (AsyncSandbox). Network policies map to E2B's egress
controls: deny everything, then allow specific hostnames. NOTE: this driver has only been
tested against a fake SDK; it needs a run against the real service (an E2B_API_KEY) before
being trusted. Check E2B's network and template docs when doing so.
"""

import asyncio
import posixpath
import shlex
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from e2b import (
    AsyncSandbox,
    CommandExitException,
    SandboxException,
    SandboxNetworkUpdate,
    TimeoutException,
)

from app.sandbox.archive import extract_tar_bytes, tar_bytes
from app.sandbox.base import (
    ALLOWED_HOSTS,
    ExecResult,
    NetworkPolicy,
    SandboxError,
    SandboxLimits,
)

ALL_TRAFFIC = "0.0.0.0/0"
WORKDIR = "/home/user"
_TIMEOUT_EXIT_CODE = 124  # what `timeout` conventionally reports


def network_config(policy: NetworkPolicy) -> dict[str, Any]:
    """E2B egress configuration for a policy. `update_network` replaces the whole config, so
    every call states the full picture rather than a delta."""
    hosts = list(ALLOWED_HOSTS[policy])
    if policy == NetworkPolicy.NONE:
        return {"allow_internet_access": False}
    return {"deny_out": [ALL_TRAFFIC], "allow_out": hosts}


class E2BSandbox:
    def __init__(self, sandbox: AsyncSandbox) -> None:
        self._sbx = sandbox
        self.id = sandbox.sandbox_id
        self._destroyed = False

    async def exec(
        self,
        cmd: str,
        timeout: float = 60,  # noqa: ASYNC109  (enforced by the sandbox, not asyncio)
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
    ) -> ExecResult:
        try:
            result = await self._sbx.commands.run(
                cmd, envs=dict(env or {}), cwd=cwd or WORKDIR, timeout=timeout
            )
        except CommandExitException as exc:  # E2B raises on non-zero exit; we return it
            return ExecResult(exc.exit_code, exc.stdout or "", exc.stderr or "")
        except TimeoutException:
            return ExecResult(_TIMEOUT_EXIT_CODE, "", "", timed_out=True)
        except SandboxException as exc:
            raise SandboxError(f"sandbox command failed: {type(exc).__name__}") from exc
        return ExecResult(result.exit_code, result.stdout or "", result.stderr or "")

    async def upload(self, local: Path, remote: str) -> None:
        is_dir, payload = await asyncio.to_thread(
            _read_for_upload, local, posixpath.basename(remote)
        )
        try:
            parent = posixpath.dirname(remote) or "."
            await self._must(f"mkdir -p {shlex.quote(parent)}")
            if is_dir:
                archive = f"/tmp/upload-{uuid.uuid4().hex}.tar.gz"  # noqa: S108
                await self._sbx.files.write(archive, payload)
                await self._must(
                    f"tar xzf {shlex.quote(archive)} -C {shlex.quote(parent)}"
                    f" && rm -f {shlex.quote(archive)}"
                )
            else:
                await self._sbx.files.write(remote, payload)
        except SandboxException as exc:
            raise SandboxError(f"upload failed: {type(exc).__name__}") from exc

    async def download_dir(self, remote: str, local: Path) -> None:
        archive = f"/tmp/download-{uuid.uuid4().hex}.tar.gz"  # noqa: S108
        try:
            await self._must(f"tar czf {shlex.quote(archive)} -C {shlex.quote(remote)} .")
            data = await self._sbx.files.read(archive, format="bytes")
        except SandboxException as exc:
            raise SandboxError(f"download failed: {type(exc).__name__}") from exc
        try:
            await asyncio.to_thread(extract_tar_bytes, bytes(data), local)
        except Exception as exc:  # tarfile.TarError and friends: unsafe or corrupt archive
            raise SandboxError(f"unsafe or corrupt archive: {type(exc).__name__}") from exc

    async def set_network(self, policy: NetworkPolicy) -> None:
        try:
            await self._sbx.update_network(cast("SandboxNetworkUpdate", network_config(policy)))
        except SandboxException as exc:
            raise SandboxError(f"could not change network policy: {type(exc).__name__}") from exc

    async def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        try:
            await self._sbx.kill()
        except SandboxException:
            pass  # already gone (timed out or killed): nothing left to clean up

    async def _must(self, cmd: str) -> None:
        result = await self.exec(cmd, timeout=120)
        if not result.ok:
            raise SandboxError(
                f"sandbox command failed ({result.exit_code}): {result.stderr[:200]}"
            )


class E2BProvider:
    def __init__(self, api_key: str, template: str | None = None) -> None:
        if not api_key:
            raise SandboxError("E2B_API_KEY is not set")
        self._api_key = api_key
        self._template = template

    async def create(self, limits: SandboxLimits | None = None) -> E2BSandbox:
        limits = limits or SandboxLimits()
        try:
            sandbox = await AsyncSandbox.create(
                template=self._template,
                timeout=limits.wall_clock_seconds,  # E2B destroys the sandbox itself at this age
                allow_internet_access=False,  # no network until set_network says otherwise
                cpu_count=limits.cpu_count,
                memory_mb=limits.memory_mb,
                api_key=self._api_key,
            )
        except SandboxException as exc:
            raise SandboxError(f"could not start sandbox: {type(exc).__name__}") from exc
        return E2BSandbox(sandbox)


def _read_for_upload(local: Path, arcname: str) -> tuple[bool, bytes]:
    """(is_directory, bytes): a directory is sent as a tar, a file as itself."""
    if local.is_dir():
        return True, tar_bytes(local, arcname=arcname)
    return False, local.read_bytes()
