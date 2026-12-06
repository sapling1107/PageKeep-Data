from contextlib import closing
import gzip
import json
from pathlib import Path
import platform
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from build_index import BuildError, OUTPUT_MANIFEST, data_asset_name, digest_bytes
from publication_candidate import (
    ARTIFACT_IDENTITY, BINARY_IDENTITY, RUNNER_REPORT, artifact_context, seal_artifact, validate_artifact,
)
from publish_index_v2 import main
from test_publish_index_v2 import fixture_build


class PublicationCandidateTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.output = fixture_build(self.root / "build", "書目")
        self.artifact = self.root / "artifact"
        self.artifact.mkdir()
        self.validated = self.root / "validated"
        self.validated.mkdir()
        self.manifest = json.loads((self.output / OUTPUT_MANIFEST).read_bytes())
        self.packed = (self.output / self.manifest["data_asset"]).read_bytes()
        self.context = artifact_context("sapling1107/PageKeep-Data", "742", "2", "a" * 40)
        self.reseal()

    def reseal(self):
        (self.artifact / OUTPUT_MANIFEST).write_text(json.dumps(self.manifest), encoding="utf-8")
        report = {**{key: self.manifest[key] for key in BINARY_IDENTITY},
                  "source_round_trip": self.manifest["source_round_trip"], "record_count": self.manifest["record_count"],
                  "coverage_months": self.manifest["coverage_months"], "source_count": len(self.manifest["sources"]),
                  "raw_layout_count": 1, "same_snapshot_rebuild": "identical",
                  "runtime": {"python": platform.python_version(), "unicode": self.manifest["unicode_version"]}}
        (self.artifact / RUNNER_REPORT).write_text(json.dumps(report), encoding="utf-8")
        for stale in self.artifact.glob("*.sqlite.gz"):
            stale.unlink()
        (self.artifact / self.manifest["data_asset"]).write_bytes(self.packed)
        self.receipt_sha256, _ = seal_artifact(self.artifact, self.context)

    def validate(self, *, context=None, asset_id="77", receipt=None):
        return validate_artifact(self.artifact, self.validated, self.context if context is None else context,
                                 asset_id, self.receipt_sha256 if receipt is None else receipt)

    def assert_rejected_before_backend(self, reason):
        with self.assertRaisesRegex(BuildError, reason):
            self.validate()
        env = {"GITHUB_REPOSITORY": self.context["repository"], "GITHUB_RUN_ID": self.context["run_id"],
               "GITHUB_RUN_ATTEMPT": self.context["attempt"], "GITHUB_SHA": self.context["commit"],
               "BUILD_ARTIFACT_ID": "77", "BUILD_RECEIPT_SHA256": self.receipt_sha256,
               "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "schedule",
               "EXPECTED_CRON": "17 2 5,15 * *", "V2_PUBLICATION_ENABLED": "1"}
        with (patch.dict("os.environ", env, clear=True),
              patch("sys.argv", ["publisher", "publish-automatic", "--artifact-dir", str(self.artifact)]),
              patch("publish_index_v2.GitHubRelease") as backend, patch("sys.stderr")):
            self.assertEqual(1, main())
            backend.assert_not_called()

    def test_preserves_the_exact_manifest_gzip_and_sqlite(self):
        body = self.validate()
        self.assertEqual((self.artifact / OUTPUT_MANIFEST).read_bytes(), body)
        for key in ("data_asset", "sqlite_asset"):
            name = self.manifest[key]
            self.assertEqual((self.output / name).read_bytes(), (self.validated / name).read_bytes())

    def test_wrong_artifact_receipt_run_attempt_or_commit(self):
        for key, value in (("repository", "other/repo"), ("run_id", "743"), ("attempt", "1"), ("commit", "b" * 40)):
            with self.subTest(key=key):
                with self.assertRaisesRegex(BuildError, "workflow identity mismatch"):
                    self.validate(context={**self.context, key: value})
        for bad in ("", "1,2", "../77"):
            with self.subTest(bad=bad), self.assertRaisesRegex(BuildError, "invalid artifact ID"):
                self.validate(asset_id=bad)
        with self.assertRaisesRegex(BuildError, "receipt or workflow identity mismatch"):
            self.validate(receipt="0" * 64)

    def test_missing_and_extra_files(self):
        packed = self.artifact / self.manifest["data_asset"]
        packed.unlink()
        self.assert_rejected_before_backend("Unexpected or missing files")
        packed.write_bytes(self.packed)
        (self.artifact / "unexpected.sqlite").write_bytes(b"extra")
        self.assert_rejected_before_backend("Unexpected or missing files")

    def test_symlink_is_rejected(self):
        (self.artifact / ARTIFACT_IDENTITY).unlink()
        (self.artifact / ARTIFACT_IDENTITY).symlink_to(self.output / OUTPUT_MANIFEST)
        self.assert_rejected_before_backend("Missing, invalid or oversized JSON")

    def test_manifest_and_report_are_independently_bound(self):
        for name in (OUTPUT_MANIFEST, RUNNER_REPORT):
            with self.subTest(name=name):
                path = self.artifact / name
                original = path.read_bytes()
                path.write_bytes(original + b" ")
                self.assert_rejected_before_backend("differs from build receipt")
                path.write_bytes(original)

    def test_gzip_size_and_hash_mismatch_prevent_release_access(self):
        path = self.artifact / self.manifest["data_asset"]
        for packed in (self.packed + b"X", b"x" + self.packed[1:]):
            with self.subTest(size=len(packed)):
                path.write_bytes(packed)
                self.assert_rejected_before_backend("Hash/size mismatch")

    def test_sqlite_hash_and_truncated_uncompressed_size_fail(self):
        original = dict(self.manifest)
        for fields in ({"sqlite_sha256": "0" * 64}, {"uncompressed_size": original["uncompressed_size"] + 1}):
            with self.subTest(fields=fields):
                self.manifest = {**original, **fields}
                self.reseal()
                self.assert_rejected_before_backend("SQLite hash/size mismatch")
                shutil.rmtree(self.validated)
                self.validated.mkdir()

    def test_sqlite_decompression_bound(self):
        self.manifest["uncompressed_size"] -= 1
        self.reseal()
        self.assert_rejected_before_backend("decompression exceeds declared size")

    def test_contract_layout_and_schema_remain_strict(self):
        original = dict(self.manifest)
        for field, value, reason in (("raw_layout_version", 1, "Invalid v2 artifact layout"),
                                     ("sqlite_schema_version", 99, "Manifest contract mismatch"),
                                     ("format_version", 9, "Manifest contract mismatch")):
            with self.subTest(field=field):
                self.manifest = {**original, field: value}
                self.reseal()
                self.assert_rejected_before_backend(reason)
                shutil.rmtree(self.validated)
                self.validated.mkdir()

    def test_sqlite_metadata_must_match_manifest_even_with_self_consistent_hashes(self):
        self.repack_sqlite("UPDATE metadata SET value='unexpected' WHERE key='builder_version'")
        self.assert_rejected_before_backend("SQLite metadata differs from manifest")

    def test_wrong_sqlite_schema_is_rejected_even_with_self_consistent_hashes(self):
        self.repack_sqlite("PRAGMA user_version = 99")
        self.assert_rejected_before_backend("SQLite contract mismatch")

    def repack_sqlite(self, sql):
        sqlite = self.output / self.manifest["sqlite_asset"]
        with closing(sqlite3.connect(sqlite)) as connection, connection:
            connection.execute(sql)
        body = sqlite.read_bytes()
        self.packed = gzip.compress(body, mtime=0)
        self.manifest.update(sqlite_sha256=digest_bytes(body), gzip_sha256=digest_bytes(self.packed),
                             compressed_size=len(self.packed), uncompressed_size=len(body))
        self.manifest["data_asset"] = data_asset_name(self.manifest["content_version"], self.manifest["gzip_sha256"])
        self.reseal()


if __name__ == "__main__":
    unittest.main()
