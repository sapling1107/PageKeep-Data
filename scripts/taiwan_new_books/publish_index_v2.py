"""Publish reviewed index outputs to the v2 channel only. Not called by Actions."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import gzip
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Protocol

from build_index import OUTPUT_MANIFEST, BuildError, data_asset_name, digest_bytes, sha256_file, validate_outputs

REPO = "sapling1107/PageKeep-Data"
TAG = "taiwan-new-books-index"
V2_POINTER = "taiwan-new-books-manifest-layout-v2.json"
HEX = re.compile(r"[0-9a-f]{64}")
IMMUTABLE_NAME = re.compile(
    r"taiwan-new-books-(?:[0-9a-f]{64}-[0-9a-f]{64}\.sqlite\.gz|manifest-[0-9a-f]{64}\.json)"
)


class PublicationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Asset:
    id: int
    name: str


class Release(Protocol):
    def find(self, name: str) -> Asset | None: ...
    def download(self, asset: Asset, path: Path) -> None: ...
    def upload(self, path: Path) -> None: ...
    def remove_pointer(self, expected: Asset) -> None: ...


class GitHubRelease:
    """Fixed repo/tag backend. Uploads never clobber, and deletion is by v2 asset ID."""

    def __init__(self):
        release = json.loads(self._gh("api", f"repos/{REPO}/releases/tags/{TAG}"))
        if release["tag_name"] != TAG or release["draft"]:
            raise PublicationError("Expected the existing published index release")
        self.release_id = int(release["id"])

    @staticmethod
    def _gh(*args: str, stdout=subprocess.PIPE):
        try:
            return subprocess.run(["gh", *args], check=True, stdout=stdout, timeout=300).stdout
        except (OSError, subprocess.SubprocessError) as error:
            raise PublicationError(f"GitHub CLI operation failed: {args[0]}") from error

    def find(self, name: str) -> Asset | None:
        pages = json.loads(self._gh("api", "--paginate", "--slurp",
                                    f"repos/{REPO}/releases/{self.release_id}/assets?per_page=100"))
        matches = [Asset(int(asset["id"]), name) for page in pages for asset in page if asset["name"] == name]
        if len(matches) > 1:
            raise PublicationError(f"Ambiguous release asset: {name}")
        return matches[0] if matches else None

    def download(self, asset: Asset, path: Path) -> None:
        with path.open("wb") as stream:
            self._gh("api", "-H", "Accept: application/octet-stream",
                     f"repos/{REPO}/releases/assets/{asset.id}", stdout=stream)

    def upload(self, path: Path) -> None:
        if path.name != V2_POINTER and not IMMUTABLE_NAME.fullmatch(path.name):
            raise PublicationError(f"Asset is outside the v2 write scope: {path.name}")
        self._gh("release", "upload", TAG, str(path), "--repo", REPO)

    def remove_pointer(self, expected: Asset) -> None:
        if expected.name != V2_POINTER or self.find(V2_POINTER) != expected:
            raise PublicationError("Only the observed v2 pointer may be removed")
        self._gh("api", "--method", "DELETE", f"repos/{REPO}/releases/assets/{expected.id}")


def manifest_gzip(manifest: dict, *, allow_v1: bool) -> str:
    layout = manifest["raw_layout_version"]
    if type(layout) is not int or layout not in ((1, 2) if allow_v1 else (2,)):
        raise PublicationError("Unsupported raw layout for this operation")
    if (manifest["format_version"], manifest["sqlite_schema_version"], manifest["normalization_version"]) != (2, 3, 1):
        raise PublicationError("Unsupported manifest contract")
    version, gz_hash = manifest["content_version"], manifest["gzip_sha256"]
    addressed = data_asset_name(version, gz_hash)
    sqlite_name = f"taiwan-new-books-{version}.sqlite"
    name = manifest["data_asset"]
    if (manifest["sqlite_asset"] != sqlite_name
            or name not in ({addressed, sqlite_name + ".gz"} if allow_v1 and layout == 1 else {addressed})
            or not HEX.fullmatch(manifest["sqlite_sha256"])):
        raise PublicationError("Manifest asset identity mismatch")
    if not (0 < manifest["compressed_size"] <= 256 * 1024**2
            and 0 < manifest["uncompressed_size"] <= 1024**3):
        raise PublicationError("Manifest asset size outside supported limits")
    return name


def archive_manifest(release: Release, work: Path, body: bytes) -> str:
    name = f"taiwan-new-books-manifest-{digest_bytes(body)}.json"
    path = work / name
    path.write_bytes(body)
    ensure_immutable(release, work, path, len(body), digest_bytes(body))
    return name


def verify_remote(release: Release, work: Path, asset: Asset, size: int, digest: str) -> Path:
    path = work / "read-back"
    release.download(asset, path)
    if path.stat().st_size != size or sha256_file(path) != digest or release.find(asset.name) != asset:
        raise PublicationError(f"Remote asset verification failed: {asset.name}")
    return path


def ensure_immutable(release: Release, work: Path, path: Path, size: int, digest: str) -> None:
    if path.stat().st_size != size or sha256_file(path) != digest:
        raise PublicationError(f"Local asset verification failed: {path.name}")
    asset = release.find(path.name)
    if asset is None:
        release.upload(path)
        asset = release.find(path.name)
        if asset is None:
            raise PublicationError(f"Uploaded asset is absent: {path.name}")
    verify_remote(release, work, asset, size, digest)


def pointer_bytes(release: Release, work: Path, asset: Asset) -> bytes:
    path = work / "previous-pointer"
    release.download(asset, path)
    if path.stat().st_size > 1024**2 or release.find(V2_POINTER) != asset:
        raise PublicationError("Observed v2 pointer changed or exceeds the manifest size limit")
    return path.read_bytes()


def replace_pointer(release: Release, work: Path, expected: Asset | None,
                    previous: bytes | None, candidate: bytes) -> None:
    if release.find(V2_POINTER) != expected:
        raise PublicationError("V2 pointer changed; no replacement attempted")
    path = work / V2_POINTER
    path.write_bytes(candidate)
    if expected is not None:
        release.remove_pointer(expected)
    try:
        release.upload(path)
        uploaded = release.find(V2_POINTER)
        if uploaded is None:
            raise PublicationError("V2 pointer absent after upload")
        verify_remote(release, work, uploaded, len(candidate), digest_bytes(candidate))
    except PublicationError as error:
        # Never delete an unfamiliar pointer. Restore only an empty slot with a non-clobbering upload.
        if previous is None or release.find(V2_POINTER) is not None:
            raise
        path.write_bytes(previous)
        release.upload(path)
        restored = release.find(V2_POINTER)
        if restored is None:
            raise PublicationError("V2 pointer recovery upload is absent") from error
        verify_remote(release, work, restored, len(previous), digest_bytes(previous))
        raise PublicationError("V2 update failed; previous v2 pointer restored and verified") from error


def verify_rollback_gzip(release: Release, work: Path, body: bytes) -> None:
    manifest = json.loads(body)
    name = manifest_gzip(manifest, allow_v1=True)
    asset = release.find(name)
    if asset is None:
        raise PublicationError(f"Rollback data asset absent: {name}")
    path = verify_remote(release, work, asset, manifest["compressed_size"], manifest["gzip_sha256"])
    digest = hashlib.sha256()
    size = 0
    with gzip.open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            size += len(chunk)
            if size > manifest["uncompressed_size"]:
                raise PublicationError("Rollback SQLite size exceeds manifest")
            digest.update(chunk)
    if size != manifest["uncompressed_size"] or digest.hexdigest() != manifest["sqlite_sha256"]:
        raise PublicationError("Rollback SQLite hash or size mismatch")


def publish(output_dir: Path, release: Release) -> bool:
    """Validate a reviewed build and publish it. Returns False for identical data already pointed to."""
    manifest_path = output_dir / OUTPUT_MANIFEST
    if manifest_path.stat().st_size > 1024**2:
        raise PublicationError("Manifest exceeds the supported size limit")
    candidate = manifest_path.read_bytes()
    manifest = json.loads(candidate)
    name = manifest_gzip(manifest, allow_v1=False)
    validate_outputs(output_dir)
    if manifest_path.read_bytes() != candidate:
        raise PublicationError("Builder manifest changed during validation")
    with tempfile.TemporaryDirectory(prefix="taiwan-index-v2-") as temp:
        work = Path(temp)
        expected = release.find(V2_POINTER)
        previous = pointer_bytes(release, work, expected) if expected else None
        asset = work / name
        shutil.copyfile(output_dir / name, asset)
        ensure_immutable(release, work, asset, manifest["compressed_size"], manifest["gzip_sha256"])
        if previous is not None:
            prior_manifest = json.loads(previous)
            if all(prior_manifest.get(key) == manifest[key] for key in (
                    "raw_layout_version", "content_version", "data_asset", "gzip_sha256", "sqlite_sha256",
                    "compressed_size", "uncompressed_size")):
                if release.find(V2_POINTER) != expected:
                    raise PublicationError("V2 pointer changed during data verification")
                return False
            verify_rollback_gzip(release, work, previous)
            archive_manifest(release, work, previous)
        archive_manifest(release, work, candidate)
        replace_pointer(release, work, expected, previous, candidate)
        return True


def rollback(release: Release, *, expected_sha256: str, archive_sha256: str) -> None:
    if not HEX.fullmatch(expected_sha256) or not HEX.fullmatch(archive_sha256):
        raise PublicationError("Rollback requires exact expected and archive SHA-256 values")
    with tempfile.TemporaryDirectory(prefix="taiwan-index-v2-rollback-") as temp:
        work = Path(temp)
        expected = release.find(V2_POINTER)
        if expected is None:
            raise PublicationError("No observed v2 pointer to roll back")
        previous = pointer_bytes(release, work, expected)
        if digest_bytes(previous) != expected_sha256:
            raise PublicationError("V2 pointer differs from the expected rollback precondition")
        archive = release.find(f"taiwan-new-books-manifest-{archive_sha256}.json")
        if archive is None:
            raise PublicationError("Rollback archive is absent")
        path = work / "candidate-archive"
        release.download(archive, path)
        if (path.stat().st_size > 1024**2 or sha256_file(path) != archive_sha256
                or release.find(archive.name) != archive):
            raise PublicationError("Rollback archive verification failed")
        candidate = path.read_bytes()
        verify_rollback_gzip(release, work, candidate)
        archive_manifest(release, work, previous)
        replace_pointer(release, work, expected, previous, candidate)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    publish_parser = commands.add_parser("publish")
    publish_parser.add_argument("--output-dir", type=Path, required=True)
    rollback_parser = commands.add_parser("rollback")
    rollback_parser.add_argument("--expected-sha256", required=True)
    rollback_parser.add_argument("--archive-sha256", required=True)
    args = parser.parse_args()
    try:
        release = GitHubRelease()
        if args.command == "publish":
            print("Published v2 pointer" if publish(args.output_dir, release) else "V2 data already current")
        else:
            rollback(release, expected_sha256=args.expected_sha256, archive_sha256=args.archive_sha256)
            print("Rolled back v2 pointer")
    except (PublicationError, BuildError, OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"error: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
