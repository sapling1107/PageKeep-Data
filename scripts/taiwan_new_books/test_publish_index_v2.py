from contextlib import redirect_stderr
import csv
import io
import gzip
import json
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess
import sqlite3
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from build_index import OUTPUT_MANIFEST, BuildError, build_index, data_asset_name, digest_bytes
from publish_index_v2 import (
    Asset, GitHubRelease, PublicationError, V2_POINTER, check_actions_publication,
    main, publish, rollback, verify_public_pointer, verify_remote,
)

LEGACY = "taiwan-new-books-manifest.json"


class MockRelease:
    def __init__(self):
        self.assets = {}
        self.operations = []
        self.next_id = 1
        self.fail_pointer_upload = False
        self.concurrent_pointer = None
        self.corrupt_readback = None

    def seed(self, name, body):
        asset = Asset(self.next_id, name)
        self.next_id += 1
        self.assets[name] = (asset, body)
        return asset

    def find(self, name):
        self.operations.append(("find", name))
        return self.assets[name][0] if name in self.assets else None

    def download(self, asset, path):
        self.operations.append(("download", asset.name))
        existing, body = self.assets[asset.name]
        if existing != asset:
            raise PublicationError("Unexpected asset ID")
        path.write_bytes(body if self.corrupt_readback != asset.name else b"invalid read-back")

    def upload(self, path):
        self.operations.append(("upload", path.name))
        if path.name == V2_POINTER and self.fail_pointer_upload:
            self.fail_pointer_upload = False
            if self.concurrent_pointer is not None:
                self.seed(V2_POINTER, self.concurrent_pointer)
            raise PublicationError("Injected pointer upload failure")
        if path.name in self.assets:
            raise PublicationError("Asset already exists")
        self.seed(path.name, path.read_bytes())

    def remove_pointer(self, expected):
        self.operations.append(("remove", expected.name))
        if self.find(V2_POINTER) != expected:
            raise PublicationError("Concurrent pointer replacement")
        del self.assets[V2_POINTER]


def fixture_build(path, title, *, resources=None):
    if resources is None:
        resources = [("2026-10", "fixture", [title])]
    path.mkdir()
    inputs = []
    for month, name, titles in resources:
        source = path / (name + ".csv")
        with source.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["申請書名", "作者", "出版機構簡稱", "預訂出版日", "ISBN", "頁數",
                             "作品語文", "作品語文(其他)", "出版形式"])
            for item in titles:
                writer.writerow([item, "", "書房", month + "-00", "", "", "", "", ""])
        inputs.append({"month": month, "url": f"https://isbn.ncl.edu.tw/{name}.csv",
                       "path": source, "sha256": digest_bytes(source.read_bytes())})
    builder_file = path / "index"
    build_index(builder_file, inputs)
    return builder_file


class PublishIndexTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.release = MockRelease()
        self.release.seed(LEGACY, b"legacy stable manifest")
        self.release.seed("legacy.sqlite.gz", b"legacy gzip")
        self.release.seed("historical-archive.json", b"historical archive")
        self.legacy_assets = dict(self.release.assets)
        self.addCleanup(self.assert_legacy_unchanged)
        self.output = fixture_build(self.root / "first", "第一版")
        self.body = self.output.joinpath(OUTPUT_MANIFEST).read_bytes()
        self.manifest = json.loads(self.body)
        self.archive = f"taiwan-new-books-manifest-{digest_bytes(self.body)}.json"

    def assert_legacy_unchanged(self):
        for name, asset in self.legacy_assets.items():
            self.assertEqual(asset, self.release.assets[name])
        self.assertFalse(any(name == LEGACY for _, name in self.release.operations))

    def publish_next(self):
        self.assertTrue(publish(self.output, self.release))
        return fixture_build(self.root / "second", "第二版")

    def test_publish_orders_gzip_archive_pointer_and_rechecks_real_bytes(self):
        self.assertTrue(publish(self.output, self.release))
        writes = [name for op, name in self.release.operations if op == "upload"]
        self.assertEqual([self.manifest["data_asset"], self.archive, V2_POINTER], writes)
        self.assertEqual(self.body, self.release.assets[V2_POINTER][1])
        self.assertEqual(self.body, self.release.assets[self.archive][1])
        self.release.operations.clear()
        self.assertFalse(publish(self.output, self.release))
        self.assertIn(("download", self.manifest["data_asset"]), self.release.operations)
        self.assertFalse(any(op in {"upload", "remove"} for op, _ in self.release.operations))

    def automatic(self, output):
        with patch("publish_index_v2.check_main_head"), patch("publish_index_v2.verify_public_pointer"):
            return publish(output, self.release, automatic_commit="a" * 40)

    def assert_rejected_without_writes(self, path, reason):
        original = dict(self.release.assets)
        self.release.operations.clear()
        with self.assertRaisesRegex((PublicationError, BuildError, ValueError), reason):
            self.automatic(path)
        self.assertEqual(original, self.release.assets)
        self.assertFalse(any(op in {"upload", "remove"} for op, _ in self.release.operations))

    def seed_current(self, document):
        body = json.dumps(document).encode()
        self.release.seed(V2_POINTER, body)
        self.release.seed(f"taiwan-new-books-manifest-{digest_bytes(body)}.json", body)

    def test_automatic_equal_or_metadata_only_noop(self):
        publish(self.output, self.release)
        for metadata_only in (False, True):
            with self.subTest(metadata_only=metadata_only):
                if metadata_only:
                    manifest = json.loads(self.body)
                    manifest["built_at"] = "2026-12-05T00:00:00Z"
                    manifest["sources"][0].update(retrieved_at="2026-12-05T00:00:00Z", last_modified="changed")
                    (self.output / OUTPUT_MANIFEST).write_text(json.dumps(manifest))
                self.release.operations.clear()
                old = dict(self.release.assets)
                self.assertFalse(self.automatic(self.output))
                self.assertEqual(old, self.release.assets)
                self.assertIn(("download", self.archive), self.release.operations)
                self.assertFalse(any(op in {"upload", "remove"} for op, _ in self.release.operations))

    def test_automatic_new_month_or_updated_official_bytes(self):
        publish(self.output, self.release)
        for label, resources in (
            ("new_month", [("2026-10", "fixture", ["第一版"]), ("2026-11", "next", ["新書"])]),
            ("updated", [("2026-10", "fixture", ["第一版", "修訂"]), ("2026-11", "next", ["新書"])]),
        ):
            with self.subTest(label=label):
                candidate = fixture_build(self.root / label, "", resources=resources)
                self.release.operations.clear()
                self.assertTrue(self.automatic(candidate))
                self.assertEqual(V2_POINTER, [name for op, name in self.release.operations if op == "upload"][-1])
                self.assertEqual((candidate / OUTPUT_MANIFEST).read_bytes(), self.release.assets[V2_POINTER][1])

    def test_automatic_replacement_requires_unambiguous_official_dated_link(self):
        publish(self.output, self.release)
        candidate = fixture_build(self.root / "replacement", "",
                                  resources=[("2026-10", "replacement", ["更新"])])
        listed_url = "https://isbn.ncl.edu.tw/replacement.csv"
        with patch("publish_index_v2.discover_sources", return_value=[]):
            self.assert_rejected_without_writes(candidate, "replacement is unconfirmed")
        with patch("publish_index_v2.discover_sources", return_value=[
                    {"month": "2026-10", "identifier": listed_url, "url": listed_url}]) as discovery:
            self.assertTrue(self.automatic(candidate))
            discovery.assert_called_once_with()

    def test_automatic_source_disappearance_without_replacement(self):
        first = fixture_build(self.root / "two_sources", "", resources=[
            ("2026-10", "a", ["書一"]), ("2026-10", "b", ["書二"]),
        ])
        publish(first, self.release)
        candidate = fixture_build(self.root / "one_source", "", resources=[
            ("2026-10", "a", ["書一", "書三"]),
        ])
        with patch("publish_index_v2.discover_sources", return_value=[]):
            self.assert_rejected_without_writes(candidate, "replacement is unconfirmed")

    def test_automatic_coverage_total_and_per_month_regression(self):
        first = fixture_build(self.root / "prior", "", resources=[
            ("2026-10", "earlier", ["甲", "乙"]), ("2026-11", "later", ["丙"]),
        ])
        publish(first, self.release)
        cases = [
            ("coverage", [("2026-10", "earlier", ["甲", "乙", "新書"])], "Coverage months are missing"),
            ("total", [("2026-10", "earlier", ["甲"]), ("2026-11", "later", ["丙"])], "Total record count decreased"),
            ("month", [("2026-10", "earlier", ["甲"]), ("2026-11", "later", ["丙", "新一", "新二"])],
             "Existing month record count decreased"),
        ]
        for name, resources, reason in cases:
            with self.subTest(name=name):
                self.assert_rejected_without_writes(fixture_build(self.root / name, "", resources=resources), reason)

    def test_automatic_same_content_different_binary_requires_review(self):
        publish(self.output, self.release)
        variant = self.root / "variant"
        shutil.copytree(self.output, variant)
        manifest = json.loads(self.body)
        packed = gzip.compress((variant / manifest["sqlite_asset"]).read_bytes(), compresslevel=1, mtime=0)
        old_name = manifest["data_asset"]
        manifest.update(gzip_sha256=digest_bytes(packed), compressed_size=len(packed))
        manifest["data_asset"] = data_asset_name(manifest["content_version"], manifest["gzip_sha256"])
        self.assertNotEqual(old_name, manifest["data_asset"])
        (variant / manifest["data_asset"]).write_bytes(packed)
        (variant / OUTPUT_MANIFEST).write_text(json.dumps(manifest))
        self.assert_rejected_without_writes(variant, "Same content version has different binary identity")

    def test_automatic_rejects_unicode_change_unknown_pointer_and_missing_pointer(self):
        self.assert_rejected_without_writes(self.output, "Current V2 pointer is absent")
        self.release.seed(V2_POINTER, b"not a manifest")
        self.assert_rejected_without_writes(self.output, "Current V2 manifest is invalid")
        del self.release.assets[V2_POINTER]
        publish(self.output, self.release)
        self.seed_current({**self.manifest, "unicode_version": "99.0.0"})
        self.assert_rejected_without_writes(self.output, "Unicode version changed")

    def test_automatic_does_not_repair_missing_or_damaged_current_assets(self):
        publish(self.output, self.release)
        for asset in (self.archive, self.manifest["data_asset"]):
            with self.subTest(asset=asset):
                self.release.corrupt_readback = asset
                self.assert_rejected_without_writes(self.output, "Remote asset verification failed")
                self.release.corrupt_readback = None
                original = self.release.assets.pop(asset)
                self.assert_rejected_without_writes(self.output, "is absent")
                self.release.assets[asset] = original

    def test_automatic_holds_after_v1_rollback_manual_publish_still_recovers(self):
        publish(self.output, self.release)
        # A historical v1 database has the same schema but distinct raw layout and identity.
        prior_output = self.root / "legacy-fixture"
        with patch("build_index.RAW_LAYOUT_VERSION", 1):
            source = self.root / "canonical.csv"
            source.write_text("申請書名,作者,出版機構,預訂出版日,ISBN,頁數,作品語文,作品語文(其他),出版形式\n舊書,,書房,,,,,,\n", encoding="utf-8")
            prior = build_index(prior_output, [{"month": "2026-09", "url": "https://isbn.ncl.edu.tw/legacy.csv",
                                               "path": source, "sha256": digest_bytes(source.read_bytes())}])
        body = (prior_output / OUTPUT_MANIFEST).read_bytes()
        self.release.seed(prior["data_asset"], (prior_output / prior["data_asset"]).read_bytes())
        self.release.seed(f"taiwan-new-books-manifest-{digest_bytes(body)}.json", body)
        rollback(self.release, expected_sha256=digest_bytes(self.body), archive_sha256=digest_bytes(body))
        self.assert_rejected_without_writes(self.output, "layout v1 rollback")
        self.assertTrue(publish(self.output, self.release))

    def test_candidate_archive_collision_blocks_gzip_upload(self):
        publish(self.output, self.release)
        candidate = fixture_build(self.root / "next_collision", "新版")
        name = f"taiwan-new-books-manifest-{digest_bytes((candidate / OUTPUT_MANIFEST).read_bytes())}.json"
        self.release.seed(name, b"collision")
        self.assert_rejected_without_writes(candidate, "Remote asset verification failed")

    def test_stale_checkout_or_main_stops_before_first_write(self):
        publish(self.output, self.release)
        output = fixture_build(self.root / "stale", "新版")
        for local, remote in (("b", "a"), ("a", "b")):
            with self.subTest(local=local, remote=remote):
                self.release.operations.clear()
                results = [CompletedProcess([], 0, stdout=local * 40 + "\n"),
                           CompletedProcess([], 0, stdout=remote * 40 + "\trefs/heads/main\n")]
                with patch("publish_index_v2.subprocess.run", side_effect=results):
                    with self.assertRaisesRegex(PublicationError, "no longer current main"):
                        publish(output, self.release, automatic_commit="a" * 40)
                self.assertFalse(any(op in {"upload", "remove"} for op, _ in self.release.operations))

    def test_public_readback_retries_without_writing_and_reports_unknown(self):
        expected = self.release.seed(V2_POINTER, self.body)
        response = Mock(status=200)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = self.body
        with patch("publish_index_v2.urlopen", side_effect=[
                HTTPError("https://example.invalid", 404, "missing", None, None), response]) as download, \
                patch("publish_index_v2.time.sleep"):
            verify_public_pointer(self.release, expected, self.body)
        self.assertEqual(2, download.call_count)
        response.read.return_value = b"stale"
        with patch("publish_index_v2.urlopen", return_value=response) as download, patch("publish_index_v2.time.sleep"):
            with self.assertRaisesRegex(PublicationError, "unconfirmed"):
                verify_public_pointer(self.release, expected, self.body)
        self.assertEqual(3, download.call_count)
        self.assertFalse(any(op in {"upload", "remove"} for op, _ in self.release.operations))

    def test_actions_publication_context_fails_closed(self):
        baseline = {"GITHUB_REPOSITORY": "sapling1107/PageKeep-Data", "GITHUB_REF": "refs/heads/main",
                    "V2_PUBLICATION_ENABLED": "1", "GITHUB_EVENT_NAME": "workflow_dispatch",
                    "MANUAL_PUBLISH_V2": "true"}
        cases = {
            "V2_PUBLICATION_ENABLED": (None, "", "0", "01", "1 ", "true"),
            "GITHUB_REF": ("refs/heads/MAIN", "refs/tags/main", "refs/heads/other"),
            "GITHUB_REPOSITORY": ("someone/PageKeep-Data",),
            "GITHUB_EVENT_NAME": ("pull_request", "push", "schedule"),
            "MANUAL_PUBLISH_V2": (None, "false", "", "1"),
        }
        for key, values in cases.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    env = dict(baseline)
                    if value is None:
                        env.pop(key)
                    else:
                        env[key] = value
                    with patch.dict("os.environ", env, clear=True):
                        with self.assertRaisesRegex(PublicationError, "does not authorize"):
                            check_actions_publication()
        for env in (baseline, {**baseline, "GITHUB_EVENT_NAME": "schedule", "EXPECTED_CRON": "17 2 5,15 * *",
                               "MANUAL_PUBLISH_V2": ""}):
            with patch.dict("os.environ", env, clear=True):
                check_actions_publication()

    def test_failed_builder_leaves_no_publishable_output(self):
        failed = self.root / "failed"
        with self.assertRaises(BuildError):
            build_index(failed, [])
        with self.assertRaises(FileNotFoundError):
            publish(failed, self.release)
        self.assertEqual([], self.release.operations)

    def test_invalid_manifest_and_layout_never_contact_release(self):
        path = self.output / OUTPUT_MANIFEST
        for body in (b"not json", json.dumps({**self.manifest, "raw_layout_version": 1}).encode(),
                     json.dumps({**self.manifest, "record_count": 2}).encode()):
            with self.subTest(body=body[:30]):
                path.write_bytes(body)
                with self.assertRaises((ValueError, PublicationError, BuildError)):
                    publish(self.output, self.release)
        self.assertEqual([], self.release.operations)

    def test_layout_v2_publication_requires_hash_addressed_gzip(self):
        self.manifest["data_asset"] = self.manifest["sqlite_asset"] + ".gz"
        (self.output / OUTPUT_MANIFEST).write_text(json.dumps(self.manifest))
        with self.assertRaisesRegex(PublicationError, "Manifest asset identity mismatch"):
            publish(self.output, self.release)
        self.assertEqual([], self.release.operations)

    def test_invalid_local_gzip_never_contacts_release(self):
        path = self.output / self.manifest["data_asset"]
        body = path.read_bytes()
        path.write_bytes(bytes([body[0] ^ 1]) + body[1:])
        with self.assertRaisesRegex(BuildError, "Hash/size mismatch"):
            publish(self.output, self.release)
        self.assertEqual([], self.release.operations)

    def test_same_name_conflict_is_not_overwritten(self):
        asset = self.release.seed(self.manifest["data_asset"], b"wrong bytes")
        with self.assertRaisesRegex(PublicationError, "Remote asset verification failed") as raised:
            publish(self.output, self.release)
        for token in ("asset.readback", "size_mismatch", "immutable_asset_conflict", asset.name):
            self.assertIn(token, str(raised.exception))
        self.assertEqual((asset, b"wrong bytes"), self.release.assets[asset.name])
        self.assertNotIn(V2_POINTER, self.release.assets)

    def test_gzip_readback_or_archive_verification_failure_blocks_pointer_write(self):
        for name in (self.manifest["data_asset"], self.archive):
            with self.subTest(asset=name):
                self.release.corrupt_readback = name
                with self.assertRaisesRegex(PublicationError, "Remote asset verification failed"):
                    publish(self.output, self.release)
                self.assertNotIn(V2_POINTER, self.release.assets)

    def test_pointer_upload_failure_restores_previous_v2_pointer(self):
        next_output = self.publish_next()
        self.release.fail_pointer_upload = True
        with self.assertRaisesRegex(PublicationError, "previous v2 pointer restored and verified"):
            publish(next_output, self.release)
        self.assertEqual(self.body, self.release.assets[V2_POINTER][1])

    def test_pointer_upload_failure_does_not_overwrite_concurrent_pointer(self):
        next_output = self.publish_next()
        self.release.fail_pointer_upload = True
        self.release.concurrent_pointer = b"another publisher"
        with self.assertRaisesRegex(PublicationError, "V2 pointer upload failed") as raised:
            publish(next_output, self.release)
        self.assertIn('"pointer_state":"unconfirmed"', str(raised.exception))
        self.assertEqual(b"another publisher", self.release.assets[V2_POINTER][1])

    def test_pointer_readback_failure_keeps_archives_for_guarded_rollback(self):
        next_output = self.publish_next()
        candidate = (next_output / OUTPUT_MANIFEST).read_bytes()
        original_upload = self.release.upload

        def fail_readback_on_new_pointer(path):
            original_upload(path)
            if path.name == V2_POINTER:
                self.release.corrupt_readback = V2_POINTER

        with patch.object(self.release, "upload", side_effect=fail_readback_on_new_pointer):
            with self.assertRaisesRegex(PublicationError, "Remote asset verification failed"):
                publish(next_output, self.release)
        self.assertEqual(candidate, self.release.assets[V2_POINTER][1])
        self.assertEqual(self.body, self.release.assets[self.archive][1])
        self.release.corrupt_readback = None
        rollback(self.release, expected_sha256=digest_bytes(candidate), archive_sha256=digest_bytes(self.body))
        self.assertEqual(self.body, self.release.assets[V2_POINTER][1])

    def test_rollback_requires_expected_hash_and_restores_archived_bytes(self):
        next_output = self.publish_next()
        publish(next_output, self.release)
        current = next_output.joinpath(OUTPUT_MANIFEST).read_bytes()
        with self.assertRaisesRegex(PublicationError, "differs from the expected"):
            rollback(self.release, expected_sha256="0" * 64, archive_sha256=digest_bytes(self.body))
        self.assertEqual(current, self.release.assets[V2_POINTER][1])
        rollback(self.release, expected_sha256=digest_bytes(current), archive_sha256=digest_bytes(self.body))
        self.assertEqual(self.body, self.release.assets[V2_POINTER][1])
        self.assertTrue(all(name in self.release.assets for name in
                            [self.manifest["data_asset"], self.archive]))

    def test_readback_distinguishes_hash_and_asset_id_mismatches(self):
        name = self.manifest["data_asset"]
        body = (self.output / name).read_bytes()
        asset = self.release.seed(name, bytes([body[0] ^ 1]) + body[1:])
        with self.assertRaisesRegex(PublicationError, "sha256_mismatch") as raised:
            verify_remote(self.release, self.root, asset, len(body), digest_bytes(body))
        self.assertIn(digest_bytes(body), str(raised.exception))
        asset = self.release.seed(name, body)
        changed = Asset(asset.id + 1, name)
        with patch.object(self.release, "find", return_value=changed):
            with self.assertRaisesRegex(PublicationError, "asset_id_mismatch") as mismatch:
                verify_remote(self.release, self.root, asset, len(body), digest_bytes(body))
        self.assertIn(f'"actual_asset_id":{changed.id}', str(mismatch.exception))
        self.assertNotIn(V2_POINTER, self.release.assets)

    def test_publisher_cli_does_not_echo_gh_stderr_command_or_sqlite_error(self):
        argv = ["publish_index_v2", "publish", "--output-dir", str(self.output)]
        injected = CalledProcessError(7, ["gh", "api", "CREDENTIAL"], stderr=b"CREDENTIAL\r\n::error::secret")
        with patch("sys.argv", argv), patch("publish_index_v2.subprocess.run", side_effect=injected) as cli, \
                redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(1, main())
        self.assertNotIn("CREDENTIAL", stderr.getvalue())
        self.assertNotIn("::error::", stderr.getvalue())
        self.assertIn("release.cli", stderr.getvalue())
        self.assertIn('"exit_code":7', stderr.getvalue())
        self.assertIsNotNone(cli.call_args.kwargs["stderr"])
        with patch("sys.argv", argv), patch("publish_index_v2.GitHubRelease", return_value=self.release), \
                patch("publish_index_v2.validate_outputs", side_effect=sqlite3.DatabaseError("CREDENTIAL")), \
                redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(1, main())
        self.assertIn("publication.publish", stderr.getvalue())
        self.assertIn("DatabaseError", stderr.getvalue())
        self.assertNotIn("CREDENTIAL", stderr.getvalue())
        self.assertNotIn(V2_POINTER, self.release.assets)
        with patch("sys.argv", ["publish_index_v2", "--CREDENTIAL"]), redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit) as raised:
                main()
        self.assertEqual(2, raised.exception.code)
        self.assertNotIn("CREDENTIAL", stderr.getvalue())

    def test_failed_recovery_reports_unconfirmed_and_never_claims_restoration(self):
        next_output = self.publish_next()
        original_upload = self.release.upload

        def fail_pointer_upload(path):
            if path.name == V2_POINTER:
                raise PublicationError("SECRET")
            original_upload(path)

        with patch.object(self.release, "upload", side_effect=fail_pointer_upload):
            with self.assertRaisesRegex(PublicationError, "V2 pointer recovery failed") as raised:
                publish(next_output, self.release)
        message = str(raised.exception)
        self.assertIn('"pointer_state":"unconfirmed"', message)
        self.assertNotIn("SECRET", message)
        self.assertNotIn("restored and verified", message)

    def test_github_backend_rejects_direct_legacy_upload_and_delete(self):
        release = GitHubRelease.__new__(GitHubRelease)
        with patch.object(release, "_gh") as cli:
            with self.assertRaisesRegex(PublicationError, "outside the v2 write scope"):
                release.upload(self.root / LEGACY)
            with self.assertRaisesRegex(PublicationError, "Only the observed v2 pointer"):
                release.remove_pointer(self.release.assets[LEGACY][0])
            cli.assert_not_called()


if __name__ == "__main__":
    unittest.main()
