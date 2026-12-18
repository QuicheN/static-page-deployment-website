"""Artifact store tests. These run against a real S3-compatible store (docker compose up -d)."""

import asyncio
import io
import os
import tarfile
import uuid
from pathlib import Path

import httpx
import pytest

from app.core.config import get_settings
from app.storage.artifacts import (
    ArtifactNotFoundError,
    ArtifactStore,
    ArtifactStoreError,
    artifact_key,
    make_s3_client,
)


@pytest.fixture
async def store():
    settings = get_settings()
    client = make_s3_client(settings)
    store = ArtifactStore(client, settings.s3_bucket)
    run_id = uuid.uuid4()
    store.run_id = run_id  # type: ignore[attr-defined]
    yield store
    # clean up everything this test wrote
    listing = client.list_objects_v2(Bucket=settings.s3_bucket, Prefix=f"runs/{run_id}/")
    for obj in listing.get("Contents", []):
        client.delete_object(Bucket=settings.s3_bucket, Key=obj["Key"])


def key_for(store: ArtifactStore, name: str, step: str = "build", attempt: int = 1) -> str:
    return artifact_key(store.run_id, step, attempt, name)  # type: ignore[attr-defined]


# ---- key scheme -------------------------------------------------------------------------------


def test_key_follows_the_documented_layout() -> None:
    rid = uuid.uuid4()
    assert artifact_key(rid, "build", 2, "logs.txt") == f"runs/{rid}/build/2/logs.txt"
    assert artifact_key(rid, "build", 1, "out/index.html").endswith("/build/1/out/index.html")


@pytest.mark.parametrize(
    ("step", "attempt", "name"),
    [
        ("build", 1, "../../other-run/secret"),
        ("build", 1, "/absolute"),
        ("build", 1, "a//b"),
        ("build", 1, ""),
        ("bu/ild", 1, "x"),
        ("..", 1, "x"),
        ("build", 0, "x"),
        ("build", 1, "back\\slash"),
    ],
)
def test_malformed_keys_are_rejected(step: str, attempt: int, name: str) -> None:
    with pytest.raises(ValueError):
        artifact_key(uuid.uuid4(), step, attempt, name)


async def test_store_rejects_raw_keys_that_escape(store: ArtifactStore) -> None:
    for bad in ["../x", "runs/../../x", "/abs", "", "runs//x"]:
        with pytest.raises(ValueError):
            await store.put_bytes(bad, b"x")
        with pytest.raises(ValueError):
            await store.get(bad)


# ---- bytes and files --------------------------------------------------------------------------


async def test_bytes_round_trip(store: ArtifactStore) -> None:
    key = key_for(store, "report.json")
    assert await store.put_bytes(key, b'{"ok": true}', "application/json") == key
    assert await store.get(key) == b'{"ok": true}'


async def test_empty_and_binary_payloads(store: ArtifactStore) -> None:
    empty, binary = key_for(store, "empty"), key_for(store, "bin")
    await store.put_bytes(empty, b"")
    await store.put_bytes(binary, bytes(range(256)) * 10)
    assert await store.get(empty) == b""
    assert await store.get(binary) == bytes(range(256)) * 10


async def test_overwrite_replaces_content(store: ArtifactStore) -> None:
    key = key_for(store, "x")
    await store.put_bytes(key, b"one")
    await store.put_bytes(key, b"two")
    assert await store.get(key) == b"two"


async def test_missing_key_raises_not_found(store: ArtifactStore) -> None:
    with pytest.raises(ArtifactNotFoundError):
        await store.get(key_for(store, "nope"))
    assert await store.exists(key_for(store, "nope")) is False


async def test_exists_after_put(store: ArtifactStore) -> None:
    key = key_for(store, "here")
    await store.put_bytes(key, b"1")
    assert await store.exists(key) is True


async def test_file_round_trip_including_large_multipart(
    store: ArtifactStore, tmp_path: Path
) -> None:
    big = tmp_path / "big.bin"
    payload = os.urandom(10 * 1024 * 1024)  # over boto3's 8 MB multipart threshold
    big.write_bytes(payload)
    key = key_for(store, "big.bin")
    await store.put_file(key, big)
    assert await store.get(key) == payload


async def test_unreachable_store_raises_clear_error() -> None:
    settings = get_settings().model_copy(update={"s3_endpoint": "http://127.0.0.1:1"})
    dead = ArtifactStore(make_s3_client(settings), settings.s3_bucket)
    with pytest.raises(ArtifactStoreError) as exc:
        await dead.put_bytes(artifact_key(uuid.uuid4(), "build", 1, "x"), b"x")
    assert settings.s3_secret_key not in str(exc.value)


# ---- tar of a directory -----------------------------------------------------------------------


def _make_tree(root: Path) -> None:
    (root / "src" / "nested").mkdir(parents=True)
    (root / "empty_dir").mkdir()
    (root / "index.html").write_text("<h1>hi</h1>")
    (root / "src" / "nested" / "app.js").write_text("console.log(1)")
    script = root / "run.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    (root / "link").symlink_to("index.html")


async def test_directory_round_trip(store: ArtifactStore, tmp_path: Path) -> None:
    src, dest = tmp_path / "src_tree", tmp_path / "restored"
    src.mkdir()
    _make_tree(src)
    key = key_for(store, "source.tar.gz")
    await store.put_dir_as_tar(key, src)
    await store.extract_tar_to(key, dest)

    assert (dest / "index.html").read_text() == "<h1>hi</h1>"
    assert (dest / "src" / "nested" / "app.js").read_text() == "console.log(1)"
    assert (dest / "empty_dir").is_dir()
    assert os.access(dest / "run.sh", os.X_OK)  # executable bit survives
    assert (dest / "link").is_symlink() and os.readlink(dest / "link") == "index.html"


async def test_symlinks_are_stored_not_followed(store: ArtifactStore, tmp_path: Path) -> None:
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP SECRET")
    src = tmp_path / "repo"
    src.mkdir()
    (src / "evil").symlink_to(outside)  # a repo trying to smuggle a host file into the archive
    key = key_for(store, "source.tar.gz")
    await store.put_dir_as_tar(key, src)
    archive = await store.get(key)
    assert b"TOP SECRET" not in _gunzip_all(archive)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        member = tar.getmember("./evil")
        assert member.issym() and member.linkname == str(outside)  # stored as a link only


def _gunzip_all(data: bytes) -> bytes:
    """Concatenate the contents of every regular file in the archive (links are not followed)."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        return b"".join(
            f.read() for m in tar.getmembers() if m.isfile() and (f := tar.extractfile(m))
        )


async def test_not_a_directory_is_an_error(store: ArtifactStore, tmp_path: Path) -> None:
    with pytest.raises(ArtifactStoreError):
        await store.put_dir_as_tar(key_for(store, "x.tar.gz"), tmp_path / "missing")


def _malicious_tar(member: tarfile.TarInfo, content: bytes = b"pwned") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.addfile(member, io.BytesIO(content) if member.isfile() else None)
    return buf.getvalue()


async def test_extraction_blocks_path_traversal(store: ArtifactStore, tmp_path: Path) -> None:
    info = tarfile.TarInfo("../escaped.txt")
    info.size = 5
    key = key_for(store, "evil.tar.gz")
    await store.put_bytes(key, _malicious_tar(info))
    dest = tmp_path / "dest"
    with pytest.raises(ArtifactStoreError):
        await store.extract_tar_to(key, dest)
    assert not (tmp_path / "escaped.txt").exists()


async def test_extraction_keeps_absolute_paths_inside_the_destination(
    store: ArtifactStore, tmp_path: Path
) -> None:
    target = tmp_path / "abs_target.txt"  # where a naive extractor would write
    member = tarfile.TarInfo(str(target))
    member.size = 5
    key = key_for(store, "abs.tar.gz")
    await store.put_bytes(key, _malicious_tar(member))
    dest = tmp_path / "dest_abs"
    await store.extract_tar_to(key, dest)  # tarfile's data filter strips the leading slash
    assert not target.exists()
    assert any(dest.rglob("abs_target.txt"))  # it landed inside dest instead


async def test_extraction_rejects_symlinks_pointing_outside(
    store: ArtifactStore, tmp_path: Path
) -> None:
    link = tarfile.TarInfo("sneaky")
    link.type = tarfile.SYMTYPE
    link.linkname = "../../../../etc/passwd"
    key = key_for(store, "link.tar.gz")
    await store.put_bytes(key, _malicious_tar(link))
    dest = tmp_path / "dest_link"
    with pytest.raises(ArtifactStoreError):
        await store.extract_tar_to(key, dest)
    assert not (dest / "sneaky").is_symlink()


# ---- presigned URLs ---------------------------------------------------------------------------


async def test_presigned_get_downloads_the_object(store: ArtifactStore) -> None:
    key = key_for(store, "shot.png")
    await store.put_bytes(key, b"PNGDATA")
    url = await store.presigned_get_url(key, expires_seconds=60)
    async with httpx.AsyncClient() as client:
        r = await client.get(url)
    assert r.status_code == 200 and r.content == b"PNGDATA"


async def test_presigned_put_uploads_the_object(store: ArtifactStore) -> None:
    key = key_for(store, "uploaded.txt")
    url = await store.presigned_put_url(key, expires_seconds=60)
    async with httpx.AsyncClient() as client:
        r = await client.put(url, content=b"from the sandbox")
    assert r.status_code == 200
    assert await store.get(key) == b"from the sandbox"


async def test_presigned_url_is_bound_to_its_key(store: ArtifactStore) -> None:
    key, other = key_for(store, "a.txt"), key_for(store, "b.txt")
    await store.put_bytes(key, b"A")
    await store.put_bytes(other, b"B")
    url = await store.presigned_get_url(key, expires_seconds=60)
    tampered = url.replace("a.txt", "b.txt")
    async with httpx.AsyncClient() as client:
        assert (await client.get(tampered)).status_code in {400, 403}


async def test_presigned_url_expires(store: ArtifactStore) -> None:
    key = key_for(store, "short.txt")
    await store.put_bytes(key, b"x")
    url = await store.presigned_get_url(key, expires_seconds=1)
    await asyncio.sleep(2.5)
    async with httpx.AsyncClient() as client:
        assert (await client.get(url)).status_code in {400, 403}


@pytest.mark.parametrize("seconds", [0, -5, 3601, 10**9])
async def test_presign_lifetime_is_bounded(store: ArtifactStore, seconds: int) -> None:
    with pytest.raises(ValueError):
        await store.presigned_get_url(key_for(store, "x"), expires_seconds=seconds)
    with pytest.raises(ValueError):
        await store.presigned_put_url(key_for(store, "x"), expires_seconds=seconds)
