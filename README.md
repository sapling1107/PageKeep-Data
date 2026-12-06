# PageKeep Data

Generated public bibliographic indexes used by PageKeep. This repository does **not**
contain the PageKeep application source code and builds independently of it.

## Taiwan New Books

The current pipeline uses **臺灣出版新書預告書訊**, National Central Library (Taiwan)
government open data: pre-publication ISBN bibliographic information, **not a
complete national bibliography**. Resource months describe source exports, not
necessarily each book's publication date. No covers or bookstore data are included.

- [Official dataset](https://data.gov.tw/dataset/6730)
- [Official resource listing](https://isbn.ncl.edu.tw/NEW_ISBNNet/main_ProcessMenuItems.php?Pact=ViewContent&Pfld=Ffile&Ptarget=418&Pval=418)
- [Pipeline, validation and source-snapshot instructions](scripts/taiwan_new_books/README.md)

## Index contract and downloads

- Standalone read-only SQLite, **schema v3**, **normalization v1**; manifest format 2.
- Exact included resources, coverage, record count, versions, hashes and sizes are
  declared by the manifest. The corpus verified on 2026-10-22 covers 2025-01 through
  2026-08: 20 sources and 102,405 occurrences. Future releases must declare their
  actual coverage; this is not a promise of historical completeness.
- Every source occurrence and provenance is preserved, including duplicates and
  lossless raw reconstruction. There is no ISBN/title deduplication or FTS5 requirement.

GitHub Release tag: `taiwan-new-books-index`.

The current app uses the [V2 manifest](https://github.com/sapling1107/PageKeep-Data/releases/download/taiwan-new-books-index/taiwan-new-books-manifest-layout-v2.json).
Earlier clients use the [Legacy manifest](https://github.com/sapling1107/PageKeep-Data/releases/download/taiwan-new-books-index/taiwan-new-books-manifest.json).
Each names an immutable gzip within this public release.

PageKeep-Data owns the scheduled build on the 5th and 15th at 02:17 UTC
(10:17 Hong Kong and Taiwan), and is the only V2 publication repository.
Manual dispatch defaults to build-only. Automatic V2 publication remains
disabled until separately approved and `V2_PUBLICATION_ENABLED` is set to
the string `1`. Publication validates the candidate and any current V2
reference before writes and updates V2 last. Legacy assets are preserved.
See [publishing and rollback](scripts/taiwan_new_books/README.md#scheduled-builds-and-v2-publication)
for the two channels, approvals, and pause, drain and rollback procedure.

## Source data license and attribution

Source: 國家圖書館（National Central Library, Taiwan）— **臺灣出版新書預告書訊**.
Source data is used under the [Taiwan Government Data Open License, version 1.0
(OGDL-1.0)](https://data.gov.tw/license).

Retain the agency, dataset and required license/attribution notices when reusing or
redistributing the data and generated indexes. These notices are included in the
manifest and SQLite metadata. Do not imply official endorsement by the National
Central Library or Taiwan government. This source-data notice does not grant or
claim a separate software license for the pipeline code.
