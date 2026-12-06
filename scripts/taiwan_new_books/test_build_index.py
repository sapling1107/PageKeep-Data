import csv
from contextlib import closing, redirect_stderr, redirect_stdout
from email.message import Message
import io
import gzip
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from urllib.error import HTTPError, URLError
from pathlib import Path
from unittest.mock import patch

from verify_index import compare_v2_rows, verify_index
from verify_runner import main as runner_main, snapshot_sources, validate_runner
from build_index import main as builder_main, request_bytes
from diagnostics import Diagnostic, diagnostic, report_failure

from build_index import (
    APPLICATION_ID, FORMAT_VERSION, NORMALIZATION_VERSION, OUTPUT_MANIFEST, SQLITE_SCHEMA_VERSION,
    SOURCE_PAGE, BuildError, build_index, digest_bytes, discover_sources, isbn10_to_isbn13,
    is_valid_isbn10, is_valid_isbn13, load_sources_config, normalize_text, normalized_isbns,
    parse_isbns, sha256_file, validate_outputs, reconstruct_raw_record, RAW_LAYOUT_VERSION,
    canonical, RAW_FIELDS, read_sources, verify_source_rows, content_version, data_asset_name,
)

HEADERS = ["申請書名", "作者", "出版機構", "預訂出版日", "ISBN", "頁數", "作品語文",
           "作品語文(其他)", "出版形式", "版次", "裝訂方式", "其他裝訂方式", "額外欄位"]


class BuildIndexTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.counter = 0

    def row(self, **changes):
        return {"申請書名": " 測試「書名」 ", "作者": "王小明著; 李小華譯", "出版機構": "出版社",
                "預訂出版日": "2026-03-00", "ISBN": "9780306406157", "頁數": "１２０",
                "作品語文": "中文", "作品語文(其他)": "", "出版形式": "單行本", "版次": "初版",
                "裝訂方式": "平裝", "其他裝訂方式": "", "額外欄位": "不可丟失", **changes}

    def source(self, month="2026-03", rows=None, **changes):
        headers = changes.pop("headers", HEADERS)
        self.counter += 1
        path = self.root / f"source-{self.counter}.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=headers)
            writer.writeheader()
            writer.writerows(rows if rows is not None else [self.row()])
        return {"month": month, "url": f"https://isbn.ncl.edu.tw/test-{self.counter}.csv",
                "path": path, "sha256": sha256_file(path), "retrieved_at": "2026-10-22T00:00:00Z", **changes}

    def build(self, resources, directory="out", **kwargs):
        output = self.root / directory
        manifest = build_index(output, resources, built_at=kwargs.pop("built_at", "2026-10-22T00:00:00Z"), **kwargs)
        return output, manifest

    def query(self, output, manifest, sql):
        with closing(sqlite3.connect((output / manifest["sqlite_asset"]).resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            return connection.execute(sql).fetchall()

    def reconstructed(self, output, manifest):
        with closing(sqlite3.connect((output / manifest["sqlite_asset"]).resolve().as_uri() + "?mode=ro", uri=True)) as c:
            c.row_factory = sqlite3.Row
            layouts = {row["id"]: dict(row) for row in c.execute("SELECT * FROM raw_layouts")}
            return [reconstruct_raw_record(dict(row), layouts[row["raw_layout_id"]])
                    for row in c.execute("SELECT * FROM books ORDER BY id")]

    def test_schema_v3_integer_keys_removed_legacy_columns_and_indexes(self):
        out, m = self.build([self.source(rows=[self.row(), self.row()])])
        self.assertEqual(3, m["sqlite_schema_version"])
        self.assertEqual(1, m["normalization_version"])
        self.assertEqual([("integer", "integer", "integer", "integer")], self.query(out, m,
            "SELECT typeof(id),typeof(source_id),typeof(source_row),typeof(raw_layout_id) FROM books LIMIT 1"))
        self.assertEqual([("integer",)], self.query(out, m, "SELECT typeof(id) FROM sources"))
        columns = {row[1] for row in self.query(out, m, "PRAGMA table_info(books)")}
        self.assertFalse({"source_identifier", "source_key", "raw_record_json"} & columns)
        indexes = self.query(out, m, "PRAGMA index_list(books)")
        self.assertEqual(4, len(indexes))
        self.assertEqual({"books_normalized_isbn_idx", "books_normalized_title_idx", "books_normalized_author_idx"},
                         {row[1] for row in indexes if not row[2]})
        unique = next(row[1] for row in indexes if row[2])
        self.assertEqual(["source_id", "source_row"], [row[2] for row in self.query(out, m, 'PRAGMA index_info("' + unique + '")')])
        self.assertEqual([], self.query(out, m, "SELECT name FROM sqlite_master WHERE upper(sql) LIKE '%CREATE VIRTUAL TABLE%'"))

    def test_unique_source_row_is_enforced(self):
        out, m = self.build([self.source()])
        path = out / m["sqlite_asset"]
        with closing(sqlite3.connect(path)) as c, c:
            columns = [row[1] for row in c.execute("PRAGMA table_info(books)") if row[1] != "id"]
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("INSERT INTO books (" + ",".join(columns) + ") SELECT " + ",".join(columns) + " FROM books")

    def test_all_verified_header_shapes_round_trip(self):
        fixture = json.loads(Path(__file__).with_name("raw_layout_fixtures.json").read_text(encoding="utf-8"))
        self.assertEqual(RAW_LAYOUT_VERSION, fixture["layout_version"])
        self.assertEqual([27, 27, 27, 28], sorted(len(layout["keys"]) for layout in fixture["layouts"]))
        resources, originals = [], []
        for layout in fixture["layouts"]:
            raw = {key: self.row().get(key, "") for key in layout["keys"]}
            # Exercise distinct legacy names and blank values without role interpretation.
            for key in ("常用分類", "建議上架分類", "是否為翻譯書", "是否為引進版權著作"):
                if key in raw:
                    raw[key] = " 原始 " + key + " "
            if "出版機構簡稱" in raw:
                raw["出版機構簡稱"] = "  Ａ\t出版社  "
            originals.append(raw)
            resources.append(self.source(layout["verified_months"][0], [raw], headers=layout["keys"]))
        out, m = self.build(resources)
        reconstructed = self.reconstructed(out, m)
        self.assertEqual(sorted(map(canonical, originals)), sorted(map(canonical, reconstructed)))
        self.assertEqual([(4,)], self.query(out, m, "SELECT count(*) FROM raw_layouts"))
        self.assertEqual({"rows_checked": 4, "mismatch_count": 0, "sources_checked": 4}, m["source_round_trip"])
        reverse_out, reverse_manifest = self.build(list(reversed(resources)), "reversed-layouts")
        self.assertEqual(m, reverse_manifest)
        self.assertEqual((out / m["sqlite_asset"]).read_bytes(), (reverse_out / m["sqlite_asset"]).read_bytes())
        self.assertTrue(any("" in raw and raw[""] == "" for raw in reconstructed))
        self.assertIn(("  Ａ\t出版社  ",), self.query(out, m, "SELECT publisher FROM books"))
        self.assertEqual([(2,)], self.query(out, m, "SELECT DISTINCT layout_version FROM raw_layouts"))

    def test_invalid_publisher_headers_fail_even_with_equal_or_empty_values(self):
        cases = [
            ([], {}),
            (["出版機構", "出版機構簡稱"], {"出版機構": "同值", "出版機構簡稱": "同值"}),
            (["出版機構", "出版機構簡稱"], {"出版機構": "", "出版機構簡稱": "簡稱"}),
            (["出版機構", "出版機構"], {"出版機構": "重複"}),
            (["出版機構簡稱", "出版機構簡稱"], {"出版機構簡稱": "重複"}),
        ]
        for publisher_headers, publisher_values in cases:
            raw = self.row(**publisher_values)
            if "出版機構" not in publisher_headers:
                raw.pop("出版機構")
            headers = [h for h in HEADERS if h != "出版機構"] + publisher_headers
            resource = self.source(rows=[raw], headers=headers)
            with self.subTest(headers=publisher_headers, values=publisher_values):
                with self.assertRaisesRegex(BuildError, "Missing/duplicate CSV headers"):
                    self.build([resource])

    def test_empty_publisher_round_trip_preserves_the_actual_key(self):
        for key in ("出版機構", "出版機構簡稱"):
            raw = self.row()
            raw.pop("出版機構")
            raw[key] = ""
            resource = self.source(rows=[raw], headers=list(raw))
            with self.subTest(header=key):
                out, m = self.build([resource], directory=f"publisher-{self.counter}")
                self.assertEqual([("",)], self.query(out, m, "SELECT publisher FROM books"))
                self.assertEqual([raw], self.reconstructed(out, m))

    def test_layout_v1_keeps_historical_publisher_alternative_as_an_extra(self):
        raw = self.row(**{"出版機構簡稱": " legacy extra "})
        keys = sorted(raw)
        book = {column: raw.get(key, "") for column, key in RAW_FIELDS.items()}
        book["raw_extras_values_json"] = canonical([raw[key] for key in keys if key not in RAW_FIELDS.values()])
        layout = {"layout_version": 1, "keys_json": canonical(keys)}
        self.assertEqual(raw, reconstruct_raw_record(book, layout))
        with self.assertRaisesRegex(BuildError, "Invalid raw layout"):
            reconstruct_raw_record(book, {**layout, "layout_version": 2})

    def test_alternative_publisher_and_provenance_tampering_fail_round_trip(self):
        raw = self.row()
        raw["出版機構簡稱"] = raw.pop("出版機構")
        resource = self.source(rows=[raw], headers=list(raw))
        out, m = self.build([resource])
        _, expected = read_sources([resource])
        for sql, error in (
            ("UPDATE books SET publisher='changed'", "Raw round-trip mismatch"),
            ("UPDATE sources SET source_key='changed'", "Provenance mismatch"),
        ):
            with self.subTest(sql=sql), closing(sqlite3.connect(out / m["sqlite_asset"])) as c:
                c.execute(sql)
                with self.assertRaisesRegex(BuildError, error):
                    verify_source_rows(c, expected)

    def test_same_sources_have_different_v1_and_v2_content_identity(self):
        _, m = self.build([self.source()])
        self.assertEqual("4", m["builder_version"])
        self.assertEqual(2, m["raw_layout_version"])
        with patch("build_index.RAW_LAYOUT_VERSION", 1), patch("build_index.BUILDER_VERSION", "3"):
            self.assertNotEqual(content_version(m["sources"]), m["content_version"])

    def test_shared_layout_and_positional_unknown_empty_and_missing_fields(self):
        raw = self.row(**{"未知新欄位": "  Ａ\t原始值  ", "": ""})
        missing = {key: value for key, value in raw.items() if key not in ("edition", "版次", "未知新欄位", "")}
        resources = [self.source(rows=[raw, raw], headers=list(raw)),
                     self.source("2026-04", [missing], headers=list(missing))]
        out, m = self.build(resources)
        actual = self.reconstructed(out, m)
        self.assertEqual(sorted(map(canonical, [raw, raw, missing])), sorted(map(canonical, actual)))
        self.assertEqual([(2,)], self.query(out, m, "SELECT count(*) FROM raw_layouts"))
        self.assertEqual([1, 2], sorted(row[0] for row in self.query(out, m, "SELECT count(*) FROM books GROUP BY raw_layout_id")))
        for (encoded,) in self.query(out, m, "SELECT raw_extras_values_json FROM books"):
            self.assertIsInstance(json.loads(encoded), list)
            self.assertNotIn("未知新欄位", encoded)
        raw_missing = next(record for record in actual if "未知新欄位" not in record)
        self.assertNotIn("版次", raw_missing)
        self.assertTrue(any(record.get("未知新欄位") == "  Ａ\t原始值  " for record in actual))

    def test_full_source_round_trip_detects_unmapped_value_corruption(self):
        resource = self.source()
        out, m = self.build([resource])
        _, expected = read_sources([resource])
        with closing(sqlite3.connect(out / m["sqlite_asset"])) as c, c:
            c.execute("UPDATE books SET raw_extras_values_json='[\"changed\"]'")
            with self.assertRaisesRegex(BuildError, "Raw round-trip mismatch") as raised:
                verify_source_rows(c, expected)
            for token in ("round_trip", resource["sha256"], '"month":"2026-03"', '"ordinal":2', '"field_count":1'):
                self.assertIn(token, str(raised.exception))
            self.assertNotIn("changed", str(raised.exception))

    def test_source_round_trip_checks_provenance_and_extra_rows(self):
        resource = self.source()
        out, m = self.build([resource])
        _, expected = read_sources([resource])
        with closing(sqlite3.connect(out / m["sqlite_asset"])) as c, c:
            c.execute("UPDATE books SET source_row=100")
            with self.assertRaisesRegex(BuildError, "Provenance mismatch"):
                verify_source_rows(c, expected)

    def test_rejects_invalid_layout_and_extras(self):
        # Out-of-contract versions fail even when binary checksums have been recomputed.
        message = self.corrupt_database("UPDATE raw_layouts SET layout_version=99")
        for field in ("stage=output.layout", '"layout_id":1', '"expected_version":2', '"actual_version":99'):
            self.assertIn(field, message)
        self.corrupt_database("UPDATE raw_layouts SET layout_version=1")
        self.corrupt_database("UPDATE metadata SET value='1' WHERE key='raw_layout_version'")
        self.corrupt_database("UPDATE books SET raw_extras_values_json='[]'")

    def test_schema_change_changes_content_identity_but_not_normalization(self):
        out, m = self.build([self.source()])
        with patch("build_index.SQLITE_SCHEMA_VERSION", 2), patch("build_index.BUILDER_VERSION", "2"):
            previous = content_version(m["sources"])
        self.assertNotEqual(previous, m["content_version"])
        self.assertEqual(1, m["normalization_version"])

    def test_independent_verifier_checks_source_rows_and_source_metadata(self):
        resource = self.source(rows=[self.row(), self.row()])
        out, m = self.build([resource])
        report = verify_index(out, [resource])
        self.assertEqual({"rows_checked": 2, "mismatch_count": 0, "sources_checked": 1}, report["csv_to_v3"])
        self.assertEqual(2, report["record_count"])
        with self.assertRaisesRegex(BuildError, "provenance/retrieval"):
            verify_index(out, [{**resource, "retrieved_at": "different observation"}])

    def test_v2_reference_comparison_requires_complete_payload_and_provenance(self):
        resource = self.source()
        _, expected = read_sources([resource])
        with closing(sqlite3.connect(":memory:")) as c, c:
            c.execute("CREATE TABLE books (id INTEGER PRIMARY KEY,source_key TEXT,source_row INTEGER,raw_record_json TEXT)")
            book = expected[0]
            c.execute("INSERT INTO books VALUES (1,?,?,?)", (book["source_key"], book["source_row"], canonical(book["_raw_record"])))
            self.assertEqual({"rows_checked": 1, "mismatch_count": 0}, compare_v2_rows(c, expected))
            altered = {**book["_raw_record"], "額外欄位": "altered extra"}
            c.execute("UPDATE books SET raw_record_json=?", (canonical(altered),))
            with self.assertRaisesRegex(BuildError, "full raw mismatch"):
                compare_v2_rows(c, expected)
            c.execute("UPDATE books SET source_row=99")
            with self.assertRaisesRegex(BuildError, "provenance mismatch"):
                compare_v2_rows(c, expected)

    def test_v2_reference_comparison_detects_missing_and_extra_occurrences(self):
        _, expected = read_sources([self.source()])
        with closing(sqlite3.connect(":memory:")) as c, c:
            c.execute("CREATE TABLE books (id INTEGER PRIMARY KEY,source_key TEXT,source_row INTEGER,raw_record_json TEXT)")
            with self.assertRaisesRegex(BuildError, "missing"):
                compare_v2_rows(c, expected)
            book = expected[0]
            for index in (1, 2):
                c.execute("INSERT INTO books VALUES (?,?,?,?)", (index, book["source_key"], book["source_row"], canonical(book["_raw_record"])))
            with self.assertRaisesRegex(BuildError, "extra"):
                compare_v2_rows(c, expected)

    def test_multiple_months_coverage_and_provenance(self):
        a, b = self.source(), self.source("2026-05")
        out, m = self.build([b, a])
        self.assertEqual(2, m["record_count"])
        self.assertEqual(["2026-03", "2026-05"], m["coverage_months"])
        self.assertEqual(("2026-03", "2026-05"), (m["coverage_start"], m["coverage_end"]))
        self.assertIn("not_complete", m["coverage_scope"])
        self.assertEqual(2, len(self.query(out, m, "SELECT * FROM sources")))
        self.assertEqual([(2,)], self.query(out, m, "SELECT count(*) FROM books b JOIN sources s ON b.source_id=s.id"))
        self.assertTrue(all(s["sha256"] and s["retrieved_at"] for s in m["sources"]))

    def test_equivalent_input_order_produces_identical_outputs(self):
        a, b = self.source(), self.source("2026-04")
        o1, m1 = self.build([a, b], "first")
        o2, m2 = self.build([b, a], "second")
        self.assertEqual(m1, m2)
        for name in (m1["sqlite_asset"], m1["data_asset"], OUTPUT_MANIFEST):
            self.assertEqual((o1 / name).read_bytes(), (o2 / name).read_bytes())

    def test_data_asset_name_uses_logical_and_binary_identity(self):
        version = "1" * 64
        first_hash = "2" * 64
        second_hash = "3" * 64
        self.assertEqual(
            f"taiwan-new-books-{version}-{first_hash}.sqlite.gz",
            data_asset_name(version, first_hash),
        )
        self.assertEqual(data_asset_name(version, first_hash), data_asset_name(version, first_hash))
        self.assertNotEqual(data_asset_name(version, first_hash), data_asset_name(version, second_hash))

    def test_manifest_data_asset_contains_content_and_gzip_hashes(self):
        _, manifest = self.build([self.source()])
        self.assertEqual(
            f"taiwan-new-books-{manifest['content_version']}-{manifest['gzip_sha256']}.sqlite.gz",
            manifest["data_asset"],
        )

    def test_legacy_content_version_only_data_asset_remains_valid(self):
        output, manifest = self.build([self.source()])
        current_path = output / manifest["data_asset"]
        legacy_name = f"taiwan-new-books-{manifest['content_version']}.sqlite.gz"
        current_path.replace(output / legacy_name)
        manifest["data_asset"] = legacy_name
        (output / OUTPUT_MANIFEST).write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        validate_outputs(output)

    def test_same_isbn_title_different_edition_preserved(self):
        out, m = self.build([self.source(rows=[self.row(), self.row(版次="增訂二版")])])
        self.assertEqual(2, m["record_count"])
        self.assertEqual({"初版", "增訂二版"}, {r[0] for r in self.query(out, m, "SELECT edition_raw FROM books")})

    def test_same_isbn_title_different_binding_preserved(self):
        out, m = self.build([self.source(rows=[self.row(), self.row(裝訂方式="精裝")])])
        self.assertEqual(2, m["record_count"])
        self.assertEqual({"平裝", "精裝"}, {r[0] for r in self.query(out, m, "SELECT binding_raw FROM books")})

    def test_corrected_metadata_across_months_preserved(self):
        a = self.source()
        b = self.source("2026-04", [self.row(作者="王小明編著", 出版機構="更正出版社")])
        out, m = self.build([a, b])
        self.assertEqual(2, m["record_count"])
        self.assertEqual({"出版社", "更正出版社"}, {r[0] for r in self.query(out, m, "SELECT publisher FROM books")})

    def test_exact_duplicate_occurrences_keep_all_provenance(self):
        a = self.source(rows=[self.row(), self.row()])
        b = self.source("2026-04")
        out, m = self.build([a, b])
        self.assertEqual(3, m["record_count"])
        self.assertEqual([(3, 3)], self.query(out, m, "SELECT count(*),count(DISTINCT id) FROM books"))
        self.assertEqual([1, 2], sorted(r[0] for r in self.query(out, m, "SELECT record_count FROM sources")))

    def test_raw_columns_unknown_fields_and_partial_dates_unchanged(self):
        rows = [self.row(預訂出版日=d) for d in ("2026-03-00", "2026-00-00", "2026", "不詳")]
        out, m = self.build([self.source(rows=rows)])
        records = self.query(out, m, "SELECT title,author_raw,publication_date_raw FROM books ORDER BY source_row")
        self.assertEqual([r["預訂出版日"] for r in rows], [r[2] for r in records])
        self.assertEqual(rows[0]["申請書名"], records[0][0])
        self.assertEqual(rows[0]["作者"], records[0][1])
        self.assertEqual(rows[0], self.reconstructed(out, m)[0])

    def test_invalid_isbn_remains_raw_without_valid_key(self):
        out, m = self.build([self.source(rows=[self.row(ISBN="9780306406158")])])
        self.assertEqual([("9780306406158", None, None, None, "[]")], self.query(
            out, m, "SELECT isbn_raw,isbn10,isbn13,normalized_isbn,valid_isbns_json FROM books"))

    def test_normalization_portable_fixtures(self):
        fixtures = json.loads(Path(__file__).with_name("normalization_fixtures.json").read_text(encoding="utf-8"))
        self.assertEqual(NORMALIZATION_VERSION, fixtures["normalization_version"])
        for case in fixtures["text"]:
            with self.subTest(case=case):
                self.assertEqual(case["expected"], normalize_text(case["input"]))
        for case in fixtures["isbn"]:
            with self.subTest(case=case):
                self.assertEqual((case["isbn10"], case["isbn13"], case["comparison"]), parse_isbns(case["input"]))

    def test_isbn10_x_and_multiple_identifiers_remain_consistent(self):
        self.assertTrue(is_valid_isbn10("080442957X"))
        self.assertTrue(is_valid_isbn13("9780804429573"))
        self.assertEqual("9780804429573", isbn10_to_isbn13("080442957X"))
        values = normalized_isbns("080442957X;9780306406157")
        self.assertEqual(2, len(values))
        isbn10, _, comparison = parse_isbns("080442957X;9780306406157")
        self.assertEqual(isbn10_to_isbn13(isbn10), comparison)

    def test_built_and_retrieved_timestamps_are_not_content_identity(self):
        a = self.source()
        o1, m1 = self.build([a], "one")
        o2, m2 = self.build([{**a, "retrieved_at": "2027-01-01T00:00:00Z"}], "two", built_at="2027-01-01T00:00:00Z")
        self.assertNotEqual(m1["built_at"], m2["built_at"])
        self.assertEqual(m1["content_version"], m2["content_version"])
        self.assertEqual((o1 / m1["sqlite_asset"]).read_bytes(), (o2 / m2["sqlite_asset"]).read_bytes())
        self.assertEqual(m1["gzip_sha256"], m2["gzip_sha256"])

    def test_content_changes_create_new_version_and_keep_old_asset(self):
        a = self.source()
        out, m1 = self.build([a])
        _, m2 = self.build([self.source(rows=[self.row(版次="二版")])])
        self.assertNotEqual(m1["content_version"], m2["content_version"])
        self.assertTrue((out / m1["data_asset"]).is_file())
        self.assertTrue((out / m2["data_asset"]).is_file())

    def test_hashes_sizes_header_schema_integrity_and_indexes(self):
        out, m = self.build([self.source()])
        validate_outputs(out)
        sqlite_path, gzip_path = out / m["sqlite_asset"], out / m["data_asset"]
        self.assertEqual(FORMAT_VERSION, m["format_version"])
        self.assertEqual(SQLITE_SCHEMA_VERSION, m["sqlite_schema_version"])
        self.assertEqual(sqlite_path.stat().st_size, m["uncompressed_size"])
        self.assertEqual(gzip_path.stat().st_size, m["compressed_size"])
        self.assertEqual(sha256_file(sqlite_path), m["sqlite_sha256"])
        self.assertEqual(sha256_file(gzip_path), m["gzip_sha256"])
        self.assertEqual(sqlite_path.read_bytes(), gzip.decompress(gzip_path.read_bytes()))
        self.assertEqual(b"SQLite format 3\x00", sqlite_path.read_bytes()[:16])
        self.assertEqual([(APPLICATION_ID,)], self.query(out, m, "PRAGMA application_id"))
        self.assertEqual([(SQLITE_SCHEMA_VERSION,)], self.query(out, m, "PRAGMA user_version"))
        self.assertEqual([("ok",)], self.query(out, m, "PRAGMA integrity_check"))

    def corrupt_database(self, sql):
        out, m = self.build([self.source()])
        path = out / m["sqlite_asset"]
        with closing(sqlite3.connect(path)) as c, c:
            c.execute(sql)
        # Rehash to exercise structural validation rather than only hash validation.
        m["sqlite_sha256"] = sha256_file(path)
        m["uncompressed_size"] = path.stat().st_size
        gzip_bytes = gzip.compress(path.read_bytes(), mtime=0)
        m["gzip_sha256"] = digest_bytes(gzip_bytes)
        m["compressed_size"] = len(gzip_bytes)
        m["data_asset"] = data_asset_name(m["content_version"], m["gzip_sha256"])
        (out / m["data_asset"]).write_bytes(gzip_bytes)
        (out / OUTPUT_MANIFEST).write_text(json.dumps(m), encoding="utf-8")
        with self.assertRaises(BuildError) as failure:
            validate_outputs(out)
        return str(failure.exception)

    def test_rejects_wrong_schema(self):
        self.corrupt_database("PRAGMA user_version=99")

    def test_rejects_wrong_application_identity(self):
        self.corrupt_database("PRAGMA application_id=0")

    def test_rejects_missing_required_column(self):
        self.corrupt_database("ALTER TABLE books RENAME COLUMN edition_raw TO lost_edition")

    def test_rejects_bad_header(self):
        out, m = self.build([self.source()])
        path = out / m["sqlite_asset"]
        body = bytearray(path.read_bytes()); body[0] = 0
        path.write_bytes(body)
        m["sqlite_sha256"] = sha256_file(path)
        (out / OUTPUT_MANIFEST).write_text(json.dumps(m), encoding="utf-8")
        with self.assertRaisesRegex(BuildError, "header"):
            validate_outputs(out)

    def test_rejects_gzip_tampering(self):
        out, m = self.build([self.source()])
        (out / m["data_asset"]).write_bytes(b"bad")
        with self.assertRaises(BuildError):
            validate_outputs(out)

    def test_rejects_manifest_coverage_tampering(self):
        out, m = self.build([self.source()])
        m["coverage_start"] = "1900-01"
        (out / OUTPUT_MANIFEST).write_text(json.dumps(m), encoding="utf-8")
        with self.assertRaises(BuildError):
            validate_outputs(out)

    def test_validation_failure_keeps_previous_manifest_and_asset(self):
        a = self.source()
        out, m = self.build([a])
        previous = (out / OUTPUT_MANIFEST).read_bytes()
        with patch("build_index.validate_outputs", side_effect=BuildError("broken")):
            with self.assertRaises(BuildError):
                self.build([self.source("2026-04")])
        self.assertEqual(previous, (out / OUTPUT_MANIFEST).read_bytes())
        self.assertTrue((out / m["data_asset"]).is_file())

    def test_immutable_filename_conflict_fails_before_manifest(self):
        a = self.source()
        out, m = self.build([a])
        previous = (out / OUTPUT_MANIFEST).read_bytes()
        (out / m["data_asset"]).write_bytes(b"conflict")
        with self.assertRaisesRegex(BuildError, "Immutable") as failure:
            self.build([a])
        message = str(failure.exception)
        self.assertIn("stage=output.immutable", message)
        details = json.loads(message[message.index("{"):])
        self.assertEqual(m["data_asset"], details["asset"])
        self.assertEqual(hashlib.sha256(b"conflict").hexdigest(), details["existing_sha256"])
        self.assertEqual(m["gzip_sha256"], details["candidate_sha256"])
        self.assertEqual(previous, (out / OUTPUT_MANIFEST).read_bytes())

    def test_discovery_enumerates_only_explicit_month_links(self):
        html = b'<div>2025\xe5\xb9\xb4 <a href="/a.csv">12\xe6\x9c\x88</a></div><div>2026\xe5\xb9\xb4 <a href="/b.csv">2\xe6\x9c\x88</a> 3\xe6\x9c\x88</div>'
        with patch("build_index.request_bytes", return_value=(html, None, "utf-8")):
            sources = discover_sources()
        self.assertEqual(["2025-12", "2026-02"], [s["month"] for s in sources])
        self.assertEqual(["https://isbn.ncl.edu.tw/a.csv", "https://isbn.ncl.edu.tw/b.csv"], [s["url"] for s in sources])

    def test_discovery_failure_never_falls_back_to_guessed_urls(self):
        with patch("build_index.request_bytes", return_value=(b"no links", None, "utf-8")):
            with self.assertRaises(BuildError):
                discover_sources()

    def test_rejects_unofficial_url_bad_month_hash_and_duplicate_source(self):
        a = self.source()
        for resource in ({**a, "url": "https://example.com/a.csv"}, {**a, "month": "unknown"},
                         {**a, "sha256": "0" * 64}, {k: v for k, v in a.items() if k != "sha256"}):
            with self.subTest(resource=resource), self.assertRaises(BuildError):
                self.build([resource])
        with self.assertRaises(BuildError):
            self.build([a, a])

    def test_downloaded_source_hash_and_retrieval_are_recorded(self):
        a = self.source()
        body = a["path"].read_bytes()
        a.pop("path"); a.pop("retrieved_at")
        with patch("build_index.request_bytes", return_value=(body, "yesterday", "utf-8")):
            _, m = self.build([a])
        self.assertEqual(digest_bytes(body), m["sources"][0]["sha256"])
        self.assertTrue(m["sources"][0]["retrieved_at"].endswith("Z"))

    def test_rejects_malformed_csv(self):
        a = self.source()
        for body in (b"<html>error</html>", b"", b"bad,header\n", a["path"].read_bytes() + b"missing,column\n"):
            a["path"].write_bytes(body); a["sha256"] = digest_bytes(body)
            with self.subTest(body=body[:40]), self.assertRaises(BuildError):
                self.build([a])

    def test_source_config_paths_are_relative_to_config_not_cwd(self):
        a = self.source()
        config = self.root / "sources.json"
        config.write_text(json.dumps({"sources": [{**a, "path": a["path"].name}]}), encoding="utf-8")
        self.assertEqual(a["path"], load_sources_config(config)[0]["path"])

    def test_runner_report_verifies_repeated_build_from_pinned_snapshot(self):
        resource = self.source()
        report = validate_runner(self.root / "runner", [resource], repeat=True)
        self.assertEqual("identical", report["same_snapshot_rebuild"])
        self.assertEqual(1, report["raw_layout_count"])
        self.assertEqual(1, report["source_count"])
        self.assertEqual([resource["month"]], report["coverage_months"])
        self.assertEqual(resource["sha256"], report["sources"][0]["sha256"])
        self.assertEqual({"rows_checked": 1, "mismatch_count": 0, "sources_checked": 1}, report["source_round_trip"])
        self.assertEqual({"python", "unicode", "sqlite", "zlib_compile", "zlib_runtime"}, report["runtime"].keys())

    def error_for_bytes(self, body):
        resource = self.source(
            month="2026-10", url="https://isbn.ncl.edu.tw/FCKEDITOR_UploadFiles/1795412644.csv?token=PRIVATE#fragment")
        resource["path"].write_bytes(body)
        resource["sha256"] = digest_bytes(body)
        with self.assertRaises(BuildError) as raised:
            read_sources([resource])
        message = str(raised.exception)
        for expected in ("2026-10", "1795412644.csv", resource["sha256"]):
            self.assertIn(expected, message)
        self.assertNotIn("PRIVATE", message)
        self.assertNotIn("#fragment", message)
        return message

    def test_listing_http_error_and_empty_discovery_have_distinct_stages(self):
        response_headers = Message()
        response_headers["Content-Type"] = "text/html"
        with patch("build_index.urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = HTTPError(
                "https://user:SECRET@isbn.ncl.edu.tw/path?token=SECRET", 503, "SECRET", response_headers, None)
            with self.assertRaises(BuildError) as raised:
                discover_sources()
        message = str(raised.exception)
        for token in ("listing.fetch", "http_error", '"status":503', "text/html"):
            self.assertIn(token, message)
        self.assertNotIn("SECRET", message)
        with patch("build_index.request_bytes", return_value=(b"no links", None, "utf-8")):
            with self.assertRaisesRegex(BuildError, "listing.discovery"):
                discover_sources()

    def test_snapshot_source_timeout_and_url_credentials_are_redacted(self):
        url = "https://isbn.ncl.edu.tw/FCKEDITOR_UploadFiles/1795412644.csv?token=SECRET"
        with patch("verify_runner.discover_sources", return_value=[{"month": "2026-10", "url": url}]), \
                patch("build_index.urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = URLError(TimeoutError("SECRET"))
            with self.assertRaises(BuildError) as raised:
                snapshot_sources(self.root)
        message = str(raised.exception)
        for token in ("source.fetch", "timeout", "2026-10", "1795412644.csv"):
            self.assertIn(token, message)
        self.assertNotIn("SECRET", message)
        with self.assertRaises(BuildError) as invalid:
            request_bytes("https://user:SECRET@isbn.ncl.edu.tw/FCKEDITOR_UploadFiles/1795412644.csv?token=SECRET#SECRET")
        self.assertNotIn("SECRET", str(invalid.exception))
        self.assertNotIn("user:", str(invalid.exception))

    def test_header_diagnostics_are_precise_and_bounded(self):
        canonical_header = ",".join(HEADERS)
        cases = [
            (canonical_header.replace(",ISBN,", ","), '"missing_headers":["ISBN"]'),
            (canonical_header + ",作者", '"duplicate_headers":["作者"]'),
            (canonical_header + ",出版機構簡稱", '"publisher_issue":"both_present"'),
            (canonical_header.replace(",出版機構,", ","), '"publisher_issue":"neither_present"'),
        ]
        for header, expected in cases:
            with self.subTest(expected=expected):
                report = self.error_for_bytes((header + "\n").encode())
                self.assertIn("source.header", report)
                self.assertIn(expected, report)
        sensitive = "PRIVATE BOOK TITLE"
        headerless = self.error_for_bytes((sensitive + ',"name\r\n::warning::secret",0\n').encode())
        self.assertNotIn(sensitive, headerless)
        self.assertNotIn("::warning::", headerless)
        self.assertIn('"actual_headers":[]', headerless)
        oversized = self.error_for_bytes((",".join(["作者"] * 1000 + [sensitive * 500]) + "\n").encode())
        self.assertLess(len(oversized), 1200)
        self.assertIn('"column_count":1001', oversized)
        self.assertNotIn(sensitive, oversized)

    def test_utf8_csv_syntax_and_row_width_have_distinct_diagnostics(self):
        self.assertIn('"byte_offset":3', self.error_for_bytes(b"\xef\xbb\xbf\xff"))
        header = (",".join(HEADERS) + "\n").encode()
        syntax = self.error_for_bytes(header + b'"unclosed\n')
        self.assertIn("source.parse", syntax)
        self.assertIn('"ordinal":2', syntax)
        self.assertIn('"physical_line":2', syntax)
        width = self.error_for_bytes(header + b"PRIVATE VALUE,only two\n")
        for part in ("source.row", '"ordinal":2', '"expected_columns":13', '"actual_columns":2'):
            self.assertIn(part, width)
        self.assertNotIn("PRIVATE VALUE", width)

    def test_pinned_source_checksum_has_identity_and_both_hashes(self):
        source = self.source(identifier="PRIVATE-TOKEN")
        actual = source["sha256"]
        source["sha256"] = "0" * 64
        with self.assertRaises(BuildError) as raised:
            read_sources([source])
        text = str(raised.exception)
        for token in ("source.checksum", "2026-03", "opaque-sha256", "0" * 64, actual):
            self.assertIn(token, text)
        self.assertNotIn("PRIVATE-TOKEN", text)

    def test_size_and_checksum_diagnostics_report_asset_and_expected_actual(self):
        for key, sha_key in (("data_asset", "gzip_sha256"), ("sqlite_asset", "sqlite_sha256")):
            with self.subTest(key=key):
                out, manifest = self.build([self.source()], directory=f"hash-{key}")
                asset = out / manifest[key]
                body = asset.read_bytes()
                tampered = bytes([body[0] ^ 1]) + body[1:]
                asset.write_bytes(tampered)
                with self.assertRaises(BuildError) as raised:
                    validate_outputs(out)
                for token in ("output.verify", sha_key, asset.name, manifest[sha_key], digest_bytes(tampered)):
                    self.assertIn(token, str(raised.exception))
                asset.write_bytes(tampered + b"x")
                with self.assertRaises(BuildError) as raised:
                    validate_outputs(out)
                self.assertIn(f'"expected_size":{len(body)}', str(raised.exception))
                self.assertIn(f'"actual_size":{len(body) + 1}', str(raised.exception))

    def test_repeat_failure_reports_only_divergent_identity_fields(self):
        def changed(output, resources, built_at):
            result = build_index(output, resources, built_at=built_at)
            if output.name.startswith("taiwan-index-repeat-"):
                result["gzip_sha256"] = "0" * 64
            return result

        with patch("verify_runner.build_index", side_effect=changed):
            with self.assertRaises(BuildError) as raised:
                validate_runner(self.root / "first", [self.source()], repeat=True)
        message = str(raised.exception)
        self.assertIn("runner.repeat", message)
        self.assertIn("gzip_sha256", message)
        self.assertIn("0" * 64, message)
        self.assertNotIn("sqlite_sha256", message)

    def test_cli_preserves_exit_codes_and_suppresses_exception_payloads(self):
        for entry, module, target in ((builder_main, "build_index", "build_index"),
                                      (runner_main, "verify_runner", "snapshot_sources")):
            for error, expected in ((BuildError(diagnostic("source.fetch", "timeout")), "source.fetch"),
                                    (RuntimeError("PRIVATE\r\n::warning::injected"), "internal error")):
                stderr = io.StringIO()
                with patch("sys.argv", [module, "--output-dir", str(self.root)]), \
                        patch(module + "." + target, side_effect=error), patch.dict("os.environ", {"GITHUB_ACTIONS": "false"}), \
                        redirect_stderr(stderr):
                    self.assertEqual(1, entry())
                text = stderr.getvalue()
                self.assertEqual(1, len(text.splitlines()))
                self.assertIn(expected, text)
                self.assertNotIn("PRIVATE", text)
                self.assertNotIn("Traceback", text)
            with patch("sys.argv", [module, "--PRIVATE"]), redirect_stderr(io.StringIO()) as errors:
                with self.assertRaises(SystemExit) as raised:
                    entry()
            self.assertEqual(2, raised.exception.code)
            self.assertNotIn("PRIVATE", errors.getvalue())

    def test_runner_success_and_single_actions_annotation(self):
        with patch("sys.argv", ["verify_runner", "--output-dir", str(self.root / "runner")]), \
                patch("verify_runner.snapshot_sources", return_value=[self.source()]), redirect_stdout(io.StringIO()):
            self.assertEqual(0, runner_main())
        self.assertTrue((self.root / "runner" / "runner-validation.json").exists())
        with patch("sys.argv", ["verify_runner", "--output-dir", str(self.root)]), \
                patch.dict("os.environ", {"GITHUB_ACTIONS": "true"}), \
                patch("verify_runner.snapshot_sources",
                      side_effect=BuildError(diagnostic("source.fetch", "timeout", detail="50%"))), \
                redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(1, runner_main())
        self.assertEqual("", errors.getvalue())
        self.assertEqual(1, len(output.getvalue().splitlines()))
        self.assertTrue(output.getvalue().startswith("::error title=Taiwan index build failed::"))
        self.assertIn("50%25", output.getvalue())
        with redirect_stdout(io.StringIO()) as output:
            report_failure(Diagnostic("first%\r\n::warning::extra"), actions=True)
        self.assertEqual(1, len(output.getvalue().splitlines()))
        self.assertIn("%25%0D%0A::warning::extra", output.getvalue())

    def test_workflow_schedule_manual_and_job_permissions(self):
        workflow = Path(__file__).resolve().parents[2] / ".github/workflows/build-taiwan-new-books-index.yml"
        text = workflow.read_text(encoding="utf-8")
        header, jobs = text.split("\njobs:\n", 1)
        build, rest = jobs.split("\n  validate-candidate:\n", 1)
        verify, publish = rest.split("\n  publish:\n", 1)
        for fragment in ('cron: "17 2 5,15 * *"', "workflow_dispatch:",
                         "publish_v2:", "type: boolean", "default: false",
                         "contents: read", "group: taiwan-new-books-index", "cancel-in-progress: false"):
            self.assertIn(fragment, header)
        for fragment in ("contents: read", "persist-credentials: false", 'python-version: "3.12"',
                         "unittest discover", 'verify_runner.py --output-dir "$OUTPUT_DIR" --repeat',
                         "seal-artifact", "steps.upload.outputs.artifact-id", "steps.seal.outputs.receipt_sha256"):
            self.assertIn(fragment, build)
        for job in (verify, publish):
            for fragment in ("persist-credentials: false", "ref: ${{ github.sha }}",
                             "artifact-ids: ${{ needs.build.outputs.artifact_id }}",
                             "needs.build.outputs.python_version", "needs.build.outputs.receipt_sha256"):
                self.assertIn(fragment, job)
            for cross_run_input in ("github-token:", "run-id:", "repository:"):
                self.assertNotIn(cross_run_input, job)
        self.assertIn("contents: read", verify)
        self.assertIn("publish_index_v2.py validate-artifact", verify)
        self.assertNotIn("publish-automatic", verify)
        self.assertIn("publish_index_v2.py publish-automatic", publish)
        self.assertEqual(1, text.count("contents: write"))
        self.assertEqual(1, text.count("GH_TOKEN:"))
        self.assertNotIn("GH_TOKEN:", header + build + verify)
        for fragment in ("needs: [build, validate-candidate]", "needs.build.result == 'success'",
                         "needs.validate-candidate.result == 'success'",
                         "github.repository == 'sapling1107/PageKeep-Data'",
                         "github.ref == 'refs/heads/main'", "needs.build.outputs.exact_main == 'true'",
                         "vars.V2_PUBLICATION_ENABLED == '1'",
                         "github.event_name == 'schedule' && github.event.schedule == '17 2 5,15 * *'",
                         "github.event_name == 'workflow_dispatch' && inputs.publish_v2 == true"):
            self.assertIn(fragment, publish)
        for forbidden in ("always()", "pull_request:", "pull_request_target:", "workflow_run:", "gh release", "--clobber"):
            self.assertNotIn(forbidden, text)


if __name__ == "__main__":
    unittest.main()
