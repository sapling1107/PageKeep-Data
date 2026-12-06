import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from build_index import OUTPUT_MANIFEST, BuildError, build_index, digest_bytes
from publish_index_v2 import (
    Asset, GitHubRelease, PublicationError, V2_POINTER, publish, rollback,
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


def fixture_build(path, title):
    path.mkdir()
    source = path / "source.csv"
    with source.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["申請書名", "作者", "出版機構簡稱", "預訂出版日", "ISBN", "頁數", "作品語文", "作品語文(其他)", "出版形式"])
        writer.writerow([title, "", "書房", "2026-10-00", "", "", "", "", ""])
    builder_file = path / "index"
    build_index(builder_file, [{"month": "2026-10", "url": "https://isbn.ncl.edu.tw/fixture.csv",
                                "path": source, "sha256": digest_bytes(source.read_bytes())}])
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
        with self.assertRaisesRegex(PublicationError, "Remote asset verification failed"):
            publish(self.output, self.release)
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
        with self.assertRaisesRegex(PublicationError, "Injected pointer upload failure"):
            publish(next_output, self.release)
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
