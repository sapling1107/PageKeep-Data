"""Build from one runner-local snapshot and report input, runtime and output identity."""
import json
from contextlib import closing
from pathlib import Path
import os
import platform
import sqlite3
import tempfile
import unicodedata
import zlib

from build_index import (
    BuildError, build_index, digest_bytes, discover_sources, request_bytes, source_identity, timestamp,
)

from diagnostics import SafeArgumentParser, diagnostic, failure, report_failure, safe_asset, safe_hash, safe_identifier, safe_url

def snapshot_sources(directory: Path) -> list[dict]:
    resources = []
    for index, source in enumerate(discover_sources()):
        response = {}
        body, last_modified, _ = request_bytes(source["url"], month=source["month"], response_details=response)
        path = directory / f"{index}.csv"
        path.write_bytes(body)
        resources.append({**source, "path": str(path), "sha256": digest_bytes(body),
                          "last_modified": last_modified, "retrieved_at": timestamp(),
                          "_content_type": response.get("content_type")})
    return resources


def validate_runner(output: Path, resources: list[dict], *, repeat: bool) -> dict:
    built_at = timestamp()
    manifest = build_index(output, resources, built_at=built_at)
    binary_identity = ("content_version", "data_asset", "sqlite_asset", "gzip_sha256", "sqlite_sha256",
                       "compressed_size", "uncompressed_size")
    if repeat:
        with tempfile.TemporaryDirectory(prefix="taiwan-index-repeat-") as temporary:
            second = build_index(Path(temporary), resources, built_at=built_at)
            differences = {}
            for key in binary_identity:
                if second[key] != manifest[key]:
                    redact = safe_asset if key in {"data_asset", "sqlite_asset"} else safe_hash
                    expected, actual = manifest[key], second[key]
                    differences[key] = {"expected": expected if type(expected) is int else redact(expected),
                                        "actual": actual if type(actual) is int else redact(actual)}
            if differences:
                raise BuildError(diagnostic("runner.repeat", "Repeated build changed asset identity",
                                            differences=differences))

    with closing(sqlite3.connect((output / manifest["sqlite_asset"]).resolve().as_uri()
                                 + "?mode=ro&immutable=1", uri=True)) as connection:
        layout_count = connection.execute("SELECT COUNT(*) FROM raw_layouts").fetchone()[0]
    report = {
        "runtime": {"python": platform.python_version(), "unicode": unicodedata.unidata_version,
                    "sqlite": sqlite3.sqlite_version, "zlib_compile": zlib.ZLIB_VERSION,
                    "zlib_runtime": zlib.ZLIB_RUNTIME_VERSION},
        **{key: manifest[key] for key in (*binary_identity, "record_count", "coverage_months",
                                         "raw_layout_version", "builder_version", "format_version",
                                         "sqlite_schema_version", "source_round_trip")},
        "source_count": len(manifest["sources"]),
        "sources": [{**source_identity(source), "record_count": source["record_count"]}
                    for source in manifest["sources"]],
        "raw_layout_count": layout_count,
        "same_snapshot_rebuild": "identical" if repeat else "not_run",
    }
    return report


def main() -> int:
    parser = SafeArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--repeat", action="store_true")
    args = parser.parse_args()
    stage = "runner.snapshot"
    try:
        with tempfile.TemporaryDirectory(prefix="taiwan-index-live-") as temporary:
            resources = snapshot_sources(Path(temporary))
            stage = "runner.build"
            report = validate_runner(args.output_dir, resources, repeat=args.repeat)
        stage = "runner.report"
        text = json.dumps(report, ensure_ascii=False, indent=2)
        (args.output_dir / "runner-validation.json").write_text(text + "\n", encoding="utf-8")
        log_sources = [{**source, "url": safe_url(source["url"]),
                        "identifier": safe_identifier(source["identifier"], source["url"])}
                       for source in report["sources"]]
        print(json.dumps({**report, "sources": log_sources}, ensure_ascii=False, indent=2))
    except (BuildError, OSError, ValueError, sqlite3.Error, zlib.error, EOFError, KeyError, TypeError) as error:
        report_failure(failure(error, stage), actions=os.environ.get("GITHUB_ACTIONS") == "true")
        return 1
    except Exception as error:
        report_failure(failure(error, stage, internal=True), actions=os.environ.get("GITHUB_ACTIONS") == "true")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
