"""Turn an uploaded file into plain text for indexing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

SUPPORTED = {".txt", ".md", ".pdf", ".csv", ".vtt"}
MAX_BYTES = 20 * 1024 * 1024

# Limits on reading one PDF (see pdf_worker.py for why it gets its own process).
PDF_TIMEOUT_S = 30
PDF_MEMORY_BYTES = 1024 ** 3
PDF_MAX_PAGES = 2000
PDF_MAX_CHARS = 20 * 1024 * 1024
_PDF_ERRORS = {
    "too_many_pages": f"This PDF has more than {PDF_MAX_PAGES} pages. Split it into smaller files.",
    "too_much_text": "This PDF contains more text than can be indexed. Split it into smaller files.",
    "too_complex": "This PDF needs too much memory to read. Try re-saving it, or split it into smaller files.",
    "unreadable": "This PDF could not be read. It may be damaged or password-protected.",
}


class UnsupportedDocument(ValueError):
    pass


def extract_text(filename: str, data: bytes) -> str:
    """Blocking, and for a PDF it can take seconds: call it off the event loop."""
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED:
        raise UnsupportedDocument(f"Unsupported file type {suffix or '(none)'}. Supported: {', '.join(sorted(SUPPORTED))}.")
    if len(data) > MAX_BYTES:
        raise UnsupportedDocument("The file is larger than 20 MB.")
    if suffix == ".pdf":
        text = _pdf_text(data)
        if not text.strip():
            raise UnsupportedDocument("No text could be read from this PDF (it may be a scan without OCR).")
        return text
    return data.decode("utf-8", errors="replace")


def _pdf_text(data: bytes) -> str:
    worker = Path(__file__).with_name("pdf_worker.py")
    # The child reads a file from a stranger: it gets none of the app's configuration.
    env = {k: v for k, v in os.environ.items() if not k.startswith("SHOPPI_")}
    try:
        proc = subprocess.run(
            [sys.executable, "-I", str(worker), str(PDF_MEMORY_BYTES), str(PDF_MAX_PAGES), str(PDF_MAX_CHARS)],
            input=data, capture_output=True, timeout=PDF_TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired as e:
        raise UnsupportedDocument("This PDF took too long to read. Try re-saving it, or split it into smaller files.") from e
    try:
        out = json.loads(proc.stdout) if proc.returncode == 0 else {"error": "too_complex" if proc.returncode < 0 else "unreadable"}
    except ValueError:
        out = {"error": "unreadable"}
    if "text" not in out:
        raise UnsupportedDocument(_PDF_ERRORS.get(out.get("error"), _PDF_ERRORS["unreadable"]))
    return out["text"]
