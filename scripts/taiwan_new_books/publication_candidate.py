"""Bind a build artifact to its Actions attempt and validate its payload."""
import gzip
import hashlib
import json
from contextlib import closing
import platform
import re
import sqlite3
import unicodedata

from build_index import (
    BuildError, OUTPUT_MANIFEST, canonical, data_asset_name, sha256_file, validate_outputs,
)
from diagnostics import diagnostic, safe_asset, safe_hash

ARTIFACT_IDENTITY = "artifact-identity.json"
RUNNER_REPORT = "runner-validation.json"
MAX_MANIFEST = 1024**2
MAX_GZIP = 256 * 1024**2
MAX_SQLITE = 1024**3
BINARY_IDENTITY = ("raw_layout_version", "content_version", "data_asset", "sqlite_asset",
                   "gzip_sha256", "sqlite_sha256", "compressed_size", "uncompressed_size")


def artifact_error(reason):
    return BuildError(diagnostic("artifact.validate", reason))


def artifact_context(repository, run_id, attempt, commit):
    if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            or not re.fullmatch(r"[1-9][0-9]*", run_id)
            or not re.fullmatch(r"[1-9][0-9]*", attempt)
            or not re.fullmatch(r"[0-9a-f]{40}", commit)):
        raise artifact_error("Invalid workflow identity")
    return {"repository": repository, "run_id": run_id, "attempt": attempt, "commit": commit}


def read_json(path):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_MANIFEST:
        raise artifact_error("Missing, invalid or oversized JSON file")
    body = path.read_bytes()
    document = json.loads(body)
    if not isinstance(document, dict):
        raise artifact_error("JSON must be an object")
    return body, document


def verify_file(path, size, digest, *, limit, stage):
    if type(size) is not int or not 0 < size <= limit:
        raise BuildError(diagnostic(stage, "Asset size outside contract", asset=safe_asset(path.name)))
    if not path.is_file() or path.is_symlink():
        raise BuildError(diagnostic(stage, "Asset absent or invalid", asset=safe_asset(path.name)))
    actual_size = path.stat().st_size
    if actual_size != size:
        raise BuildError(diagnostic(stage, "Hash/size mismatch", asset=safe_asset(path.name),
                                    expected_size=size, actual_size=actual_size))
    actual_hash = sha256_file(path)
    if digest != actual_hash:
        raise BuildError(diagnostic(stage, "Hash/size mismatch", asset=safe_asset(path.name),
                                    expected_sha256=safe_hash(digest), actual_sha256=actual_hash))


def materialize_database(directory, manifest, *, stage):
    gzip_path = directory / manifest["data_asset"]
    sqlite_path = directory / manifest["sqlite_asset"]
    if gzip_path.parent != directory or sqlite_path.parent != directory:
        raise BuildError(diagnostic(stage, "Invalid asset path"))
    verify_file(gzip_path, manifest["compressed_size"], manifest["gzip_sha256"], limit=MAX_GZIP, stage=stage)
    size_limit = manifest["uncompressed_size"]
    if type(size_limit) is not int or not 0 < size_limit <= MAX_SQLITE:
        raise BuildError(diagnostic(stage, "SQLite size outside contract"))
    size = 0
    digest = hashlib.sha256()
    with gzip.open(gzip_path, "rb") as packed, sqlite_path.open("xb") as unpacked:
        for chunk in iter(lambda: packed.read(1024**2), b""):
            size += len(chunk)
            if size > size_limit:
                raise BuildError(diagnostic(stage, "SQLite decompression exceeds declared size",
                                            expected_size=size_limit, bytes_read=size))
            digest.update(chunk)
            unpacked.write(chunk)
    if size != size_limit or digest.hexdigest() != manifest["sqlite_sha256"]:
        raise BuildError(diagnostic(stage, "SQLite hash/size mismatch",
                                    expected_size=size_limit, actual_size=size,
                                    expected_sha256=safe_hash(manifest["sqlite_sha256"]),
                                    actual_sha256=digest.hexdigest()))


def report_matches(report, manifest):
    if (report.get("same_snapshot_rebuild") != "identical"
            or report.get("source_round_trip") != manifest.get("source_round_trip")
            or any(report.get(key) != manifest.get(key) for key in (*BINARY_IDENTITY, "record_count",
                                                                    "coverage_months"))
            or report.get("source_count") != len(manifest["sources"])
            or type(report.get("raw_layout_count")) is not int or report["raw_layout_count"] <= 0
            or report.get("runtime", {}).get("unicode") != manifest.get("unicode_version")):
        raise artifact_error("Runner report does not match manifest and successful repeat")


def seal_artifact(directory, context):
    body, manifest = read_json(directory / OUTPUT_MANIFEST)
    report_body, report = read_json(directory / RUNNER_REPORT)
    report_matches(report, manifest)
    python = platform.python_version()
    if report["runtime"]["python"] != python:
        raise artifact_error("Build runtime does not match runner report")
    identity = {**context, "manifest_sha256": hashlib.sha256(body).hexdigest(),
                "report_sha256": hashlib.sha256(report_body).hexdigest()}
    (directory / ARTIFACT_IDENTITY).write_text(json.dumps(identity, sort_keys=True) + "\n", encoding="utf-8")
    return sha256_file(directory / ARTIFACT_IDENTITY), python


def validate_artifact(directory, validated, context, artifact_id, identity_hash):
    # The workflow passes this single ID to download-artifact in current-run mode.
    if not re.fullmatch(r"[1-9][0-9]*", artifact_id):
        raise artifact_error("Missing or invalid artifact ID")
    receipt_bytes, receipt = read_json(directory / ARTIFACT_IDENTITY)
    if (hashlib.sha256(receipt_bytes).hexdigest() != identity_hash
            or any(receipt.get(key) != value for key, value in context.items())):
        raise artifact_error("Artifact receipt or workflow identity mismatch")
    body, manifest = read_json(directory / OUTPUT_MANIFEST)
    report_bytes, report = read_json(directory / RUNNER_REPORT)
    if (hashlib.sha256(body).hexdigest() != receipt.get("manifest_sha256")
            or hashlib.sha256(report_bytes).hexdigest() != receipt.get("report_sha256")):
        raise artifact_error("Artifact manifest or runner report differs from build receipt")
    report_matches(report, manifest)
    if (report["runtime"]["python"] != platform.python_version()
            or manifest["unicode_version"] != unicodedata.unidata_version):
        raise artifact_error("Validation runtime differs from build Python or Unicode")
    name = data_asset_name(manifest["content_version"], manifest["gzip_sha256"])
    if (type(manifest["raw_layout_version"]) is not int or manifest["raw_layout_version"] != 2
            or manifest["data_asset"] != name
            or manifest["sqlite_asset"] != f"taiwan-new-books-{manifest['content_version']}.sqlite"):
        raise artifact_error("Invalid v2 artifact layout or asset name")
    files = {path.name: path for path in directory.iterdir()}
    if (set(files) != {ARTIFACT_IDENTITY, RUNNER_REPORT, OUTPUT_MANIFEST, name}
            or any(path.is_symlink() or not path.is_file() for path in files.values())):
        raise artifact_error("Unexpected or missing files in candidate artifact")
    # Check size/hash before copying to the private validation workspace.
    packed = files[name]
    verify_file(packed, manifest["compressed_size"], manifest["gzip_sha256"],
                limit=MAX_GZIP, stage="artifact.validate")
    (validated / OUTPUT_MANIFEST).write_bytes(body)
    with packed.open("rb") as source, (validated / name).open("xb") as target:
        remaining = manifest["compressed_size"]
        while remaining:
            chunk = source.read(min(remaining, 1024**2))
            if not chunk:
                raise artifact_error("Artifact gzip shortened during copy")
            target.write(chunk)
            remaining -= len(chunk)
        if source.read(1):
            raise artifact_error("Artifact gzip grew during copy")
    materialize_database(validated, manifest, stage="artifact.validate")
    validate_publication_database(validated, manifest, raw_layout_count=report["raw_layout_count"])
    return body


def validate_publication_database(directory, manifest, *, raw_layout_count=None):
    validate_outputs(directory)
    database = directory / manifest["sqlite_asset"]
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        metadata = dict(connection.execute("SELECT key, value FROM metadata"))
        expected = {key: manifest[key] for key in ("builder_version", "dataset", "source_homepage", "attribution")}
        expected["schema_version"] = str(manifest["sqlite_schema_version"])
        expected["license"] = canonical(manifest["license"])
        differences = [key for key, value in expected.items() if metadata.get(key) != value]
        if differences:
            raise BuildError(diagnostic("publication.sqlite", "SQLite metadata differs from manifest", fields=differences))
        if raw_layout_count is not None:
            actual = connection.execute("SELECT COUNT(*) FROM raw_layouts").fetchone()[0]
            if type(raw_layout_count) is not int or actual != raw_layout_count:
                raise artifact_error("Runner raw layout count does not match SQLite")
