"""Artifact storage on any S3-compatible store (SeaweedFS locally, Cloudflare R2 in production).

Keys follow `runs/{run_id}/{step}/{attempt}/{name}`. boto3 is synchronous, so every call that
touches the network runs in a worker thread to keep the event loop free.
"""

import asyncio
import re
import tarfile
import tempfile
from pathlib import Path
from typing import Any
from uuid import UUID

import boto3
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import Settings

_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_MAX_PRESIGN_SECONDS = 3600


class ArtifactStoreError(Exception):
    """Any failure talking to the object store or handling an archive."""


class ArtifactNotFoundError(ArtifactStoreError):
    pass


class UnsafeArchiveError(ArtifactStoreError):
    """The archive is corrupt or tries something forbidden (links, traversal). Never transient."""


def artifact_key(run_id: UUID | str, step: str, attempt: int, name: str) -> str:
    """Build `runs/{run_id}/{step}/{attempt}/{name}`. `name` may contain `/` for sub-paths."""
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    for segment in (str(run_id), step, *name.split("/")):
        if not _SEGMENT.match(segment) or segment in {".", ".."} or ".." in segment:
            raise ValueError(f"invalid key segment: {segment!r}")
    return f"runs/{run_id}/{step}/{attempt}/{name}"


def _validate_key(key: str) -> None:
    segments = key.split("/")
    if not key or any(not _SEGMENT.match(s) or ".." in s for s in segments):
        raise ValueError(f"invalid artifact key: {key!r}")


def make_s3_client(settings: Settings) -> BaseClient:
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        region_name="us-east-1",
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=5,
            read_timeout=60,
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


class ArtifactStore:
    def __init__(self, client: BaseClient, bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    @classmethod
    def from_settings(cls, settings: Settings) -> "ArtifactStore":
        return cls(make_s3_client(settings), settings.s3_bucket)

    # ---- writes ---------------------------------------------------------------------------

    async def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> str:
        _validate_key(key)
        extra: dict[str, Any] = {"ContentType": content_type} if content_type else {}
        await self._call(self._client.put_object, Bucket=self._bucket, Key=key, Body=data, **extra)
        return key

    async def put_file(self, key: str, path: Path) -> str:
        _validate_key(key)
        await self._call(self._client.upload_file, str(path), self._bucket, key)
        return key

    async def put_dir_as_tar(self, key: str, directory: Path) -> str:
        """Upload `directory` as a gzipped tar. Symlinks are stored as links, never followed."""
        _validate_key(key)

        def build_and_upload() -> None:
            if not directory.is_dir():
                raise ArtifactStoreError(f"not a directory: {directory}")
            with tempfile.TemporaryFile() as tmp:
                with tarfile.open(fileobj=tmp, mode="w:gz") as tar:
                    tar.add(directory, arcname=".")
                tmp.seek(0)
                self._client.upload_fileobj(tmp, self._bucket, key)

        await self._call(build_and_upload)
        return key

    # ---- reads ----------------------------------------------------------------------------

    async def get(self, key: str) -> bytes:
        _validate_key(key)

        def fetch() -> bytes:
            return self._client.get_object(Bucket=self._bucket, Key=key)["Body"].read()

        return await self._call(fetch)

    async def exists(self, key: str) -> bool:
        _validate_key(key)
        try:
            await self._call(self._client.head_object, Bucket=self._bucket, Key=key)
        except ArtifactNotFoundError:
            return False
        return True

    async def extract_tar_to(self, key: str, destination: Path) -> None:
        """Download a tar made by `put_dir_as_tar` and unpack it safely into `destination`.

        Uses tarfile's "data" filter, which refuses absolute paths, `..` escapes, device files
        and links pointing outside the destination: archives come from untrusted repos.
        """
        _validate_key(key)

        def download_and_extract() -> None:
            destination.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile() as tmp:
                self._client.download_fileobj(self._bucket, key, tmp)
                tmp.seek(0)
                with tarfile.open(fileobj=tmp, mode="r:gz") as tar:
                    tar.extractall(destination, filter="data")

        try:
            await self._call(download_and_extract)
        except tarfile.TarError as exc:
            raise UnsafeArchiveError(f"unsafe or corrupt archive: {exc}") from exc

    # ---- presigned URLs -------------------------------------------------------------------

    async def presigned_get_url(self, key: str, expires_seconds: int = 900) -> str:
        return await self._presign("get_object", key, expires_seconds)

    async def presigned_put_url(self, key: str, expires_seconds: int = 900) -> str:
        return await self._presign("put_object", key, expires_seconds)

    async def _presign(self, operation: str, key: str, expires_seconds: int) -> str:
        _validate_key(key)
        if not 1 <= expires_seconds <= _MAX_PRESIGN_SECONDS:
            raise ValueError(f"expires_seconds must be between 1 and {_MAX_PRESIGN_SECONDS}")
        return await self._call(
            self._client.generate_presigned_url,
            operation,
            Params={"Bucket": self._bucket, "Key": key},
            ExpiresIn=expires_seconds,
        )

    # ---- plumbing -------------------------------------------------------------------------

    @staticmethod
    async def _call(fn: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in {"NoSuchKey", "404", "NotFound"}:
                raise ArtifactNotFoundError("artifact not found") from exc
            raise ArtifactStoreError(f"object store error: {code or 'unknown'}") from exc
        except BotoCoreError as exc:
            raise ArtifactStoreError(f"object store unreachable: {type(exc).__name__}") from exc
