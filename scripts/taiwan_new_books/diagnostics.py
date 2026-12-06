"""Bounded single-line diagnostics; callers supply only classified fields."""
import argparse
import hashlib
import json
import re
import sys
import unicodedata
from urllib.parse import urlsplit


class SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default message may echo unrecognized or malformed arguments.
        super().error("invalid arguments (see --help)")


class Diagnostic(str):
    """A message constructed from explicit, safe diagnostic fields."""


def diagnostic(stage: str, reason: str, **fields) -> Diagnostic:
    text = json.dumps({key: value for key, value in fields.items() if value is not None},
                      ensure_ascii=False, separators=(",", ":"))
    text = "".join(f"\\u{ord(ch):04x}" if unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"}
                   else ch for ch in text)
    return Diagnostic(f"stage={stage} reason={reason} {text[:3600]}")


def safe_url(url) -> str:
    if not isinstance(url, str):
        return "<redacted URL>"
    try:
        parsed = urlsplit(url)
        if parsed.hostname in {"isbn.ncl.edu.tw", "www.ncl.edu.tw"}:
            # Only expose the public listing and numbered resource paths.
            path = parsed.path
            if (path == "/NEW_ISBNNet/main_ProcessMenuItems.php"
                    or re.fullmatch(r"/FCKEDITOR_UploadFiles/[0-9]{1,20}\.csv", path, re.IGNORECASE)):
                return f"https://{parsed.hostname}{path}"
            return f"https://{parsed.hostname}/<redacted path>"
    except ValueError:
        pass
    return "<redacted URL>"


def safe_identifier(identifier, url) -> str:
    if identifier == url:
        return safe_url(url)
    if isinstance(identifier, str):
        fingerprint = hashlib.sha256(identifier.encode("utf-8", errors="surrogatepass")).hexdigest()
        return "opaque-sha256:" + fingerprint
    return "<redacted identifier>"


def safe_hash(value) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) else "<invalid SHA-256>"


def safe_asset(value) -> str:
    if isinstance(value, str) and re.fullmatch(
        r"taiwan-new-books-(?:manifest(?:-[0-9a-f]{64}|-layout-v2)?\.json"
        r"|[0-9a-f]{64}(?:-[0-9a-f]{64})?\.sqlite(?:\.gz)?)", value
    ):
        return value
    return "<unrecognized asset name>"


def safe_media_type(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and value in {"text/csv", "text/html", "text/plain", "application/csv", "application/octet-stream",
                 "application/vnd.ms-excel", "application/xhtml+xml", "application/json"}:
        return value
    return "<other content type>"


def exception_type(error: Exception) -> str:
    name = type(error).__name__
    return name if re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,63}", name) else "Exception"


def failure(error: Exception, stage: str, *, internal: bool = False) -> Diagnostic:
    if error.args and isinstance(error.args[0], Diagnostic):
        return error.args[0]
    return diagnostic(stage, "internal error" if internal else "operation failed",
                      exception=exception_type(error))


def report_failure(message: Diagnostic, *, actions: bool = False) -> None:
    if actions:
        escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::error title=Taiwan index build failed::{escaped}")
    else:
        print(f"error: {message}", file=sys.stderr)
