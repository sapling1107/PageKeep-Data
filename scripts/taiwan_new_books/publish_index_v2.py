"""Publish reviewed index outputs to the v2 channel only. Not called by Actions."""
from __future__ import annotations

from dataclasses import dataclass
import gzip
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import zlib
from typing import Protocol

from build_index import OUTPUT_MANIFEST, BuildError, data_asset_name, digest_bytes, number, safe_version, sha256_file, validate_outputs
from diagnostics import SafeArgumentParser, diagnostic, exception_type, failure, report_failure, safe_asset, safe_hash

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
            raise PublicationError(diagnostic("publication", "Expected the existing published index release"))
        self.release_id = int(release["id"])

    @staticmethod
    def _gh(*args: str, stdout=subprocess.PIPE):
        try:
            return subprocess.run(["gh", *args], check=True, stdout=stdout, stderr=subprocess.PIPE,
                                  timeout=300).stdout
        except (OSError, subprocess.SubprocessError) as error:
            raise PublicationError(diagnostic("release.cli", "GitHub CLI operation failed", command=args[0],
                                              exception=exception_type(error), exit_code=getattr(error, "returncode", None))) from error

    def find(self, name: str) -> Asset | None:
        pages = json.loads(self._gh("api", "--paginate", "--slurp",
                                    f"repos/{REPO}/releases/{self.release_id}/assets?per_page=100"))
        matches = [Asset(int(asset["id"]), name) for page in pages for asset in page if asset["name"] == name]
        if len(matches) > 1:
            raise PublicationError(diagnostic("release.inventory", "Ambiguous release asset", asset=safe_asset(name)))
        return matches[0] if matches else None

    def download(self, asset: Asset, path: Path) -> None:
        with path.open("wb") as stream:
            self._gh("api", "-H", "Accept: application/octet-stream",
                     f"repos/{REPO}/releases/assets/{asset.id}", stdout=stream)

    def upload(self, path: Path) -> None:
        if path.name != V2_POINTER and not IMMUTABLE_NAME.fullmatch(path.name):
            raise PublicationError(diagnostic("asset.upload", "Asset is outside the v2 write scope", asset=safe_asset(path.name)))
        self._gh("release", "upload", TAG, str(path), "--repo", REPO)

    def remove_pointer(self, expected: Asset) -> None:
        if expected.name != V2_POINTER:
            raise PublicationError(diagnostic("pointer.precondition", "Only the observed v2 pointer may be removed",
                                              asset=safe_asset(expected.name)))
        observed = self.find(V2_POINTER)
        if observed != expected:
            raise PublicationError(diagnostic("pointer.precondition", "Only the observed v2 pointer may be removed",
                                              expected_asset_id=expected.id, actual_asset_id=observed.id if observed else None,
                                              pointer_state="unconfirmed"))
        self._gh("api", "--method", "DELETE", f"repos/{REPO}/releases/assets/{expected.id}")


def manifest_gzip(manifest: dict, *, allow_v1: bool) -> str:
    layout = manifest["raw_layout_version"]
    if type(layout) is not int or layout not in ((1, 2) if allow_v1 else (2,)):
        raise PublicationError(diagnostic("publication.manifest", "Unsupported raw layout for this operation",
                                          expected=[1, 2] if allow_v1 else [2], actual=safe_version(layout)))
    if (manifest["format_version"], manifest["sqlite_schema_version"], manifest["normalization_version"]) != (2, 3, 1):
        raise PublicationError(diagnostic("publication.manifest", "Unsupported manifest contract"))
    version, gz_hash = manifest["content_version"], manifest["gzip_sha256"]
    addressed = data_asset_name(version, gz_hash)
    sqlite_name = f"taiwan-new-books-{version}.sqlite"
    name = manifest["data_asset"]
    if (manifest["sqlite_asset"] != sqlite_name
            or name not in ({addressed, sqlite_name + ".gz"} if allow_v1 and layout == 1 else {addressed})
            or not HEX.fullmatch(manifest["sqlite_sha256"])):
        raise PublicationError(diagnostic("publication.manifest", "Manifest asset identity mismatch"))
    if not (0 < manifest["compressed_size"] <= 256 * 1024**2
            and 0 < manifest["uncompressed_size"] <= 1024**3):
        raise PublicationError(diagnostic("publication.manifest", "Manifest asset size outside supported limits"))
    return name


def archive_manifest(release: Release, work: Path, body: bytes) -> str:
    name = f"taiwan-new-books-manifest-{digest_bytes(body)}.json"
    path = work / name
    path.write_bytes(body)
    ensure_immutable(release, work, path, len(body), digest_bytes(body), stage="archive.verify")
    return name


def verify_remote(release: Release, work: Path, asset: Asset, size: int, digest: str, *,
                  stage: str = "asset.readback", existing_immutable: bool = False) -> Path:
    path = work / "read-back"
    location = {"asset": safe_asset(asset.name), "asset_id": asset.id}
    try:
        release.download(asset, path)
    except PublicationError as error:
        raise PublicationError(diagnostic(stage, "Remote asset download failed", **location,
                                          detail=failure(error, stage)[:800])) from error
    actual_size = path.stat().st_size
    conflict = "immutable_asset_conflict" if existing_immutable else None
    if actual_size != size:
        raise PublicationError(diagnostic(stage, "Remote asset verification failed", **location,
                                          check="size_mismatch", conflict=conflict,
                                          expected_size=number(size), actual_size=actual_size))
    actual_hash = sha256_file(path)
    if actual_hash != digest:
        raise PublicationError(diagnostic(stage, "Remote asset verification failed", **location,
                                          check="sha256_mismatch", conflict=conflict,
                                          expected_sha256=safe_hash(digest), actual_sha256=actual_hash))
    observed = release.find(asset.name)
    if observed != asset:
        raise PublicationError(diagnostic(stage, "Remote asset verification failed", **location,
                                          check="asset_id_mismatch", actual_asset_id=observed.id if observed else None,
                                          observed_state="present" if observed else "absent"))
    return path


def ensure_immutable(release: Release, work: Path, path: Path, size: int, digest: str, *,
                     stage: str = "asset.readback") -> None:
    actual_size = path.stat().st_size
    if actual_size != size:
        raise PublicationError(diagnostic(stage, "Local asset verification failed", asset=safe_asset(path.name),
                                          check="size_mismatch", expected_size=number(size), actual_size=actual_size))
    actual_hash = sha256_file(path)
    if actual_hash != digest:
        raise PublicationError(diagnostic(stage, "Local asset verification failed", asset=safe_asset(path.name),
                                          check="sha256_mismatch", expected_sha256=safe_hash(digest), actual_sha256=actual_hash))
    asset = release.find(path.name)
    existing = asset is not None
    if asset is None:
        try:
            release.upload(path)
        except PublicationError as error:
            raise PublicationError(diagnostic(stage, "Immutable asset upload failed", asset=safe_asset(path.name),
                                              detail=failure(error, stage)[:800])) from error
        asset = release.find(path.name)
        if asset is None:
            raise PublicationError(diagnostic(stage, "Uploaded asset is absent", asset=safe_asset(path.name)))
    verify_remote(release, work, asset, size, digest, stage=stage, existing_immutable=existing)


def pointer_bytes(release: Release, work: Path, asset: Asset) -> bytes:
    path = work / "previous-pointer"
    release.download(asset, path)
    size = path.stat().st_size
    if size > 1024**2:
        raise PublicationError(diagnostic("pointer.precondition", "V2 pointer exceeds the manifest size limit",
                                          asset_id=asset.id, maximum_size=1024**2, actual_size=size))
    observed = release.find(V2_POINTER)
    if observed != asset:
        raise PublicationError(diagnostic("pointer.precondition", "V2 pointer identity mismatch",
                                          expected_asset_id=asset.id, actual_asset_id=observed.id if observed else None,
                                          pointer_state="unconfirmed"))
    return path.read_bytes()


def replace_pointer(release: Release, work: Path, expected: Asset | None,
                    previous: bytes | None, candidate: bytes) -> None:
    stage = "pointer.replace"
    observed = release.find(V2_POINTER)
    if observed != expected:
        raise PublicationError(diagnostic("pointer.precondition", "V2 pointer changed; no replacement attempted",
                                          expected_asset_id=expected.id if expected else None,
                                          actual_asset_id=observed.id if observed else None, pointer_state="unconfirmed"))
    path = work / V2_POINTER
    path.write_bytes(candidate)
    if expected is not None:
        try:
            release.remove_pointer(expected)
        except PublicationError as error:
            raise PublicationError(diagnostic(stage, "V2 pointer removal failed", pointer_state="unconfirmed",
                                              asset_id=expected.id, detail=failure(error, stage)[:800])) from error
    try:
        try:
            release.upload(path)
        except PublicationError as error:
            raise PublicationError(diagnostic(stage, "V2 pointer upload failed",
                                              pointer_state="unconfirmed", detail=failure(error, stage)[:800])) from error
        uploaded = release.find(V2_POINTER)
        if uploaded is None:
            raise PublicationError(diagnostic(stage, "V2 pointer absent after upload"))
        verify_remote(release, work, uploaded, len(candidate), digest_bytes(candidate), stage=stage)
    except PublicationError as error:
        # Same recovery precondition and short-circuit: never delete an unfamiliar pointer.
        try:
            recovery_allowed = previous is not None and release.find(V2_POINTER) is None
        except (PublicationError, OSError, ValueError, KeyError, TypeError) as lookup_error:
            raise PublicationError(diagnostic(stage, "V2 pointer state check failed", pointer_state="unconfirmed",
                                              detail=failure(lookup_error, stage)[:800])) from lookup_error
        if not recovery_allowed:
            raise PublicationError(diagnostic(stage, "V2 update failed", pointer_state="unconfirmed",
                                              detail=failure(error, stage)[:800])) from error
        try:
            path.write_bytes(previous)
            release.upload(path)
            restored = release.find(V2_POINTER)
            if restored is None:
                raise PublicationError(diagnostic("pointer.recovery", "V2 pointer recovery upload is absent"))
            verify_remote(release, work, restored, len(previous), digest_bytes(previous), stage="pointer.recovery")
        except (PublicationError, OSError, ValueError, KeyError, TypeError) as recovery_error:
            raise PublicationError(diagnostic("pointer.recovery", "V2 pointer recovery failed", pointer_state="unconfirmed",
                                              detail=failure(recovery_error, "pointer.recovery")[:800])) from recovery_error
        raise PublicationError(diagnostic("pointer.recovery", "V2 update failed; previous v2 pointer restored and verified",
                                          pointer_state="restored", asset_id=restored.id,
                                          sha256=digest_bytes(previous))) from error
    except (OSError, ValueError, KeyError, TypeError) as error:
        # These failures did not trigger recovery before; keep the same behaviour.
        raise PublicationError(diagnostic(stage, "V2 pointer verification failed", pointer_state="unconfirmed",
                                          exception=exception_type(error))) from error


def verify_rollback_gzip(release: Release, work: Path, body: bytes) -> None:
    manifest = json.loads(body)
    name = manifest_gzip(manifest, allow_v1=True)
    asset = release.find(name)
    if asset is None:
        raise PublicationError(diagnostic("rollback.verify", "Rollback data asset absent", asset=safe_asset(name)))
    path = verify_remote(release, work, asset, manifest["compressed_size"], manifest["gzip_sha256"],
                         stage="rollback.verify")
    digest = hashlib.sha256()
    size = 0
    with gzip.open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            size += len(chunk)
            if size > manifest["uncompressed_size"]:
                raise PublicationError(diagnostic("rollback.verify", "Rollback SQLite size exceeds manifest",
                                                  expected_size=number(manifest["uncompressed_size"]), bytes_read=size))
            digest.update(chunk)
    if size != manifest["uncompressed_size"] or digest.hexdigest() != manifest["sqlite_sha256"]:
        raise PublicationError(diagnostic("rollback.verify", "Rollback SQLite hash or size mismatch",
                                          expected_size=number(manifest["uncompressed_size"]), actual_size=size,
                                          expected_sha256=safe_hash(manifest["sqlite_sha256"]),
                                          actual_sha256=digest.hexdigest()))


def publish(output_dir: Path, release: Release) -> bool:
    """Validate a reviewed build and publish it. Returns False for identical data already pointed to."""
    manifest_path = output_dir / OUTPUT_MANIFEST
    if manifest_path.stat().st_size > 1024**2:
        raise PublicationError(diagnostic("publication.preflight", "Manifest exceeds the supported size limit"))
    candidate = manifest_path.read_bytes()
    manifest = json.loads(candidate)
    name = manifest_gzip(manifest, allow_v1=False)
    validate_outputs(output_dir)
    if manifest_path.read_bytes() != candidate:
        raise PublicationError(diagnostic("publication.preflight", "Builder manifest changed during validation"))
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
                    raise PublicationError(diagnostic("publication.preflight", "V2 pointer changed during data verification"))
                return False
            verify_rollback_gzip(release, work, previous)
            archive_manifest(release, work, previous)
        archive_manifest(release, work, candidate)
        replace_pointer(release, work, expected, previous, candidate)
        return True


def rollback(release: Release, *, expected_sha256: str, archive_sha256: str) -> None:
    if not HEX.fullmatch(expected_sha256) or not HEX.fullmatch(archive_sha256):
        raise PublicationError(diagnostic("rollback.verify", "Rollback requires exact expected and archive SHA-256 values"))
    with tempfile.TemporaryDirectory(prefix="taiwan-index-v2-rollback-") as temp:
        work = Path(temp)
        expected = release.find(V2_POINTER)
        if expected is None:
            raise PublicationError(diagnostic("rollback.verify", "No observed v2 pointer to roll back"))
        previous = pointer_bytes(release, work, expected)
        actual_sha256 = digest_bytes(previous)
        if actual_sha256 != expected_sha256:
            raise PublicationError(diagnostic("pointer.precondition", "V2 pointer differs from the expected rollback precondition",
                                              expected_sha256=expected_sha256, actual_sha256=actual_sha256,
                                              asset_id=expected.id))
        archive = release.find(f"taiwan-new-books-manifest-{archive_sha256}.json")
        if archive is None:
            raise PublicationError(diagnostic("rollback.verify", "Rollback archive is absent"))
        path = work / "candidate-archive"
        release.download(archive, path)
        size = path.stat().st_size
        if size > 1024**2:
            raise PublicationError(diagnostic("archive.verify", "Rollback archive verification failed",
                                              check="size_limit", actual_size=size, maximum_size=1024**2))
        actual_sha256 = sha256_file(path)
        if actual_sha256 != archive_sha256:
            raise PublicationError(diagnostic("archive.verify", "Rollback archive verification failed",
                                              check="sha256_mismatch", expected_sha256=archive_sha256,
                                              actual_sha256=actual_sha256))
        observed_archive = release.find(archive.name)
        if observed_archive != archive:
            raise PublicationError(diagnostic("archive.verify", "Rollback archive verification failed",
                                              check="asset_id_mismatch", expected_asset_id=archive.id,
                                              actual_asset_id=observed_archive.id if observed_archive else None))
        candidate = path.read_bytes()
        verify_rollback_gzip(release, work, candidate)
        archive_manifest(release, work, previous)
        replace_pointer(release, work, expected, previous, candidate)


def main() -> int:
    parser = SafeArgumentParser(description=__doc__)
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
    except (PublicationError, BuildError, OSError, ValueError, KeyError, TypeError, sqlite3.Error,
            zlib.error, EOFError) as error:
        report_failure(failure(error, f"publication.{args.command}"))
        return 1
    except Exception as error:
        report_failure(failure(error, f"publication.{args.command}", internal=True))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
