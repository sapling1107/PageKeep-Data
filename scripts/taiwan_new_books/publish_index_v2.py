"""Publish reviewed index outputs to the v2 channel only."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import zlib
from urllib.error import HTTPError
from urllib.request import urlopen
from typing import Protocol

from build_index import (
    OUTPUT_MANIFEST, BuildError, data_asset_name, digest_bytes, discover_sources,
    number, safe_version, sha256_file, validate_official_url, validate_outputs,
)
from diagnostics import SafeArgumentParser, diagnostic, exception_type, failure, report_failure, safe_asset, safe_hash
from publication_candidate import (
    BINARY_IDENTITY, MAX_MANIFEST, artifact_context, materialize_database, seal_artifact,
    validate_artifact, validate_publication_database,
)

REPO = "sapling1107/PageKeep-Data"
TAG = "taiwan-new-books-index"
V2_POINTER = "taiwan-new-books-manifest-layout-v2.json"
CRON = "17 2 5,15 * *"
MAIN_REF = "refs/heads/main"
PUBLIC_POINTER_URL = f"https://github.com/{REPO}/releases/download/{TAG}/{V2_POINTER}"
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
                    previous: bytes | None, candidate: bytes) -> Asset:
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
        return uploaded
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


def review_required(reason, **fields):
    return PublicationError(diagnostic("publication.policy", reason, decision="manual_review", **fields))


def verify_current(release, work, expected, previous, candidate, *, automatic):
    try:
        prior = json.loads(previous)
        name = manifest_gzip(prior, allow_v1=True)
    except (ValueError, KeyError, TypeError, BuildError, PublicationError) as error:
        raise review_required("Current V2 manifest is invalid", pointer_state="unconfirmed",
                              exception=exception_type(error)) from error
    archive_name = f"taiwan-new-books-manifest-{digest_bytes(previous)}.json"
    archive = release.find(archive_name)
    if archive is None:
        raise review_required("Current V2 manifest archive is absent")
    verify_remote(release, work, archive, len(previous), digest_bytes(previous), stage="archive.verify")
    if prior["raw_layout_version"] == 1:
        verify_rollback_gzip(release, work, previous)
        if automatic:
            raise review_required("V2 pointer is on a layout v1 rollback")
        return prior
    if prior.get("unicode_version") != candidate["unicode_version"]:
        if automatic:
            raise review_required("Unicode version changed",
                                  previous_unicode=safe_version(prior.get("unicode_version")),
                                  candidate_unicode=safe_version(candidate["unicode_version"]))
        # A reviewed manual update may cross Unicode versions; use the rollback byte checks.
        verify_rollback_gzip(release, work, previous)
        return prior

    asset = release.find(name)
    if asset is None:
        raise review_required("Current V2 gzip is absent")
    path = verify_remote(release, work, asset, prior["compressed_size"], prior["gzip_sha256"])
    current = work / "current"
    current.mkdir()
    path.rename(current / name)
    (current / OUTPUT_MANIFEST).write_bytes(previous)
    materialize_database(current, prior, stage="pointer.precondition")
    validate_publication_database(current, prior)
    if release.find(V2_POINTER) != expected:
        raise review_required("V2 pointer changed during verification", pointer_state="unconfirmed")
    return prior


def monthly_counts(manifest):
    counts = Counter()
    for source in manifest["sources"]:
        counts[source["month"]] += source["record_count"]
    return counts


def check_automatic_policy(prior, candidate):
    old_counts, new_counts = monthly_counts(prior), monthly_counts(candidate)
    missing = old_counts.keys() - new_counts.keys()
    if missing:
        raise review_required("Coverage months are missing", months=sorted(missing)[:32])
    if candidate["record_count"] < prior["record_count"]:
        raise review_required("Total record count decreased", previous_count=prior["record_count"],
                              candidate_count=candidate["record_count"])
    decreased = [month for month in old_counts if new_counts[month] < old_counts[month]]
    if decreased:
        raise review_required("Existing month record count decreased", months=sorted(decreased)[:32])

    def sources_by_month(manifest):
        result = {}
        for source in manifest["sources"]:
            result.setdefault(source["month"], set()).add((source["identifier"], source["url"]))
        return result

    old_sources, candidate_sources = sources_by_month(prior), sources_by_month(candidate)
    replacements = [month for month, old in old_sources.items() if not old <= candidate_sources[month]]
    if not replacements:
        return
    listed = sources_by_month({"sources": discover_sources()})
    for month in sorted(replacements):
        old, new = old_sources[month], candidate_sources[month]
        # A dated official listing can confirm a one-for-one replacement, not an ambiguous removal.
        if (len(old - new) != 1 or len(new - old) != 1 or listed.get(month) != new
                or any(identifier != url for identifier, url in new)):
            raise review_required("Existing source is missing or replacement is unconfirmed", month=month)


def check_main_head(commit):
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise review_required("Invalid candidate commit")
    try:
        local = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True,
                               text=True, check=True, timeout=30).stdout.strip()
        remote = subprocess.run(["git", "ls-remote", "--exit-code", f"https://github.com/{REPO}.git", MAIN_REF],
                                capture_output=True, text=True, check=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise review_required("Cannot verify current main HEAD", exception=exception_type(error)) from error
    if local != commit or remote != f"{commit}\t{MAIN_REF}":
        raise review_required("Candidate or checkout is no longer current main HEAD")


def verify_public_pointer(release, expected, body):
    for attempt in range(3):
        try:
            with urlopen(f"{PUBLIC_POINTER_URL}?verify={time.time_ns()}", timeout=20) as response:
                if response.status == 200 and response.read(MAX_MANIFEST + 1) == body:
                    try:
                        observed = release.find(V2_POINTER)
                    except (PublicationError, OSError, ValueError, KeyError, TypeError) as error:
                        raise review_required("Cannot confirm current V2 asset ID", pointer_state="unconfirmed",
                                              exception=exception_type(error)) from error
                    if observed != expected:
                        raise review_required("V2 asset ID changed after publication", pointer_state="unconfirmed")
                    return
        except HTTPError as error:
            error.close()
        except OSError:
            pass
        if attempt < 2:
            time.sleep(2 ** attempt)
    raise PublicationError(diagnostic("pointer.public", "Public V2 bytes could not be confirmed",
                                      pointer_state="unconfirmed", expected_sha256=digest_bytes(body)))


def publish(output_dir: Path, release: Release, *, automatic_commit: str | None = None) -> bool:
    """Validate and publish V2. An Actions commit selects the automatic policy."""
    automatic = automatic_commit is not None
    manifest_path = output_dir / OUTPUT_MANIFEST
    if manifest_path.stat().st_size > MAX_MANIFEST:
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
        if previous is None and automatic:
            raise review_required("Current V2 pointer is absent")
        if automatic:
            for source in manifest["sources"]:
                validate_official_url(source["url"], month=source["month"])
        if previous is not None:
            prior = verify_current(release, work, expected, previous, manifest, automatic=automatic)
            if all(prior.get(key) == manifest[key] for key in BINARY_IDENTITY):
                if release.find(V2_POINTER) != expected:
                    raise review_required("V2 pointer changed during no-op verification", pointer_state="unconfirmed")
                if automatic:
                    check_main_head(automatic_commit)
                    verify_public_pointer(release, expected, previous)
                return False
            if automatic:
                if prior["content_version"] == manifest["content_version"]:
                    raise review_required("Same content version has different binary identity")
                check_automatic_policy(prior, manifest)

        # Check both candidate immutable names before either is uploaded.
        archive_name = f"taiwan-new-books-manifest-{digest_bytes(candidate)}.json"
        for asset_name, size, digest, stage in (
            (name, manifest["compressed_size"], manifest["gzip_sha256"], "asset.readback"),
            (archive_name, len(candidate), digest_bytes(candidate), "archive.verify"),
        ):
            asset = release.find(asset_name)
            if asset is not None:
                verify_remote(release, work, asset, size, digest, stage=stage, existing_immutable=True)
        asset = work / name
        shutil.copyfile(output_dir / name, asset)
        if release.find(V2_POINTER) != expected:
            raise review_required("V2 pointer changed before asset upload", pointer_state="unconfirmed")
        if automatic:
            check_main_head(automatic_commit)
        ensure_immutable(release, work, asset, manifest["compressed_size"], manifest["gzip_sha256"])
        archive_manifest(release, work, candidate)
        if automatic:
            check_main_head(automatic_commit)
        updated = replace_pointer(release, work, expected, previous, candidate)
        if automatic:
            verify_public_pointer(release, updated, candidate)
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


def actions_context():
    return artifact_context(*(os.environ.get(key, "") for key in
                              ("GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA")))


def check_actions_publication():
    event = os.environ.get("GITHUB_EVENT_NAME")
    allowed_event = ((event == "schedule" and os.environ.get("EXPECTED_CRON") == CRON)
                     or (event == "workflow_dispatch" and os.environ.get("MANUAL_PUBLISH_V2") == "true"))
    if (os.environ.get("GITHUB_REPOSITORY") != REPO or os.environ.get("GITHUB_REF") != MAIN_REF
            or os.environ.get("V2_PUBLICATION_ENABLED") != "1" or not allowed_event):
        raise review_required("Workflow context does not authorize V2 publication")


def main() -> int:
    parser = SafeArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    publish_parser = commands.add_parser("publish")
    publish_parser.add_argument("--output-dir", type=Path, required=True)
    rollback_parser = commands.add_parser("rollback")
    rollback_parser.add_argument("--expected-sha256", required=True)
    rollback_parser.add_argument("--archive-sha256", required=True)
    seal_parser = commands.add_parser("seal-artifact")
    seal_parser.add_argument("--output-dir", type=Path, required=True)
    for command in ("validate-artifact", "publish-automatic"):
        artifact_parser = commands.add_parser(command)
        artifact_parser.add_argument("--artifact-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "seal-artifact":
            digest, python = seal_artifact(args.output_dir, actions_context())
            if not re.fullmatch(r"3\.12\.[0-9]+", python):
                raise review_required("Build did not use Python 3.12")
            print(f"receipt_sha256={digest}")
            print(f"python_version={python}")
            print(f"exact_main={str(os.environ.get('GITHUB_REF') == MAIN_REF).lower()}")
        elif args.command in {"validate-artifact", "publish-automatic"}:
            if args.command == "publish-automatic":
                check_actions_publication()
            context = actions_context()
            with tempfile.TemporaryDirectory(prefix="taiwan-index-artifact-") as temp:
                validated = Path(temp)
                validate_artifact(args.artifact_dir, validated, context,
                                  os.environ.get("BUILD_ARTIFACT_ID", ""), os.environ.get("BUILD_RECEIPT_SHA256", ""))
                if args.command == "validate-artifact":
                    print("Candidate manifest, gzip and SQLite verified")
                else:
                    result = publish(validated, GitHubRelease(), automatic_commit=context["commit"])
                    print("Published v2 pointer" if result else "No-op: verified V2 data already current")
        elif args.command == "publish":
            print("Published v2 pointer" if publish(args.output_dir, GitHubRelease())
                  else "No-op: verified V2 data already current")
        else:
            rollback(GitHubRelease(), expected_sha256=args.expected_sha256, archive_sha256=args.archive_sha256)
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
