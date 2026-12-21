"""The sandbox interface. User repositories are untrusted, so all of their code runs in a
disposable sandbox with no secrets, capped resources, and network access limited by policy.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol


class SandboxError(Exception):
    """The sandbox itself failed (could not start, lost, transfer failed). Not a command failure:
    a command that exits non-zero is a normal `ExecResult`."""


class NetworkPolicy(StrEnum):
    NONE = "none"  # no network at all (the default)
    GIT_HOSTS = "git_hosts"  # only the hosts needed to clone public repositories
    PACKAGE_REGISTRIES = "package_registries"  # only package registries (installing dependencies)


# Used by drivers that can filter by hostname (E2B). Docker cannot, see local_docker.py.
ALLOWED_HOSTS: dict[NetworkPolicy, tuple[str, ...]] = {
    NetworkPolicy.NONE: (),
    NetworkPolicy.GIT_HOSTS: ("github.com", "codeload.github.com", "objects.githubusercontent.com"),
    NetworkPolicy.PACKAGE_REGISTRIES: (
        "registry.npmjs.org",
        "registry.yarnpkg.com",
        "repo.yarnpkg.com",
        "github.com",  # some packages fetch tarballs from GitHub
        "codeload.github.com",
    ),
}


@dataclass(frozen=True)
class SandboxLimits:
    cpu_count: int = 2
    memory_mb: int = 2048
    disk_mb: int = 4096
    wall_clock_seconds: int = 900  # the whole sandbox is destroyed after this, whatever it is doing


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


class Sandbox(Protocol):
    id: str

    async def exec(
        self,
        cmd: str,
        timeout: float = 60,  # noqa: ASYNC109  (enforced inside the sandbox, not by asyncio)
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
    ) -> ExecResult:
        """Run a shell command. Never raises for a non-zero exit; raises SandboxError if the
        sandbox itself is broken."""
        ...

    async def upload(self, local: Path, remote: str) -> None:
        """Copy a local file or directory to `remote` inside the sandbox."""
        ...

    async def download_dir(self, remote: str, local: Path) -> None:
        """Copy a directory out of the sandbox into `local`, refusing unsafe archive entries."""
        ...

    async def set_network(self, policy: NetworkPolicy) -> None: ...

    async def destroy(self) -> None:
        """Idempotent: safe to call more than once, and on a sandbox that is already gone."""
        ...


class SandboxProvider(Protocol):
    async def create(self, limits: SandboxLimits | None = None) -> Sandbox:
        """A new sandbox with NO network until `set_network` says otherwise."""
        ...
