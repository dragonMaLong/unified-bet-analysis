"""Build the structural fingerprint reported when a file fails to import.

Only structure is described (see ``bet_telemetry.fingerprint``): no sample
names, file names, paths or measured values.  Every step is best effort; any
problem simply yields a smaller fingerprint.
"""
from __future__ import annotations

import traceback
from pathlib import Path
from typing import Any

from bet_telemetry.fingerprint import (
    HEADER_TEXT_LIMIT,
    MAX_HEADERS,
    MAX_SHEETS,
    PRESSURE_HINTS,
    SHEET_TEXT_LIMIT,
    find_markers,
    fit_fingerprint,
    keywords_in,
    sanitize_text,
    validate_fingerprint,
)

HEAD_BYTES = 65536
TEXT_SAMPLE_BYTES = 4096
MAX_WORKBOOK_BYTES = 20 * 1024 * 1024
MAX_SCAN_ROWS = 400
MAX_SCAN_COLUMNS = 40
EXCEL_SUFFIXES = {".xls", ".xlsx", ".xlsm"}
_PACKAGE_DIR = Path(__file__).resolve().parent
# Report only fixed, recognized container signatures. Arbitrary leading bytes
# can contain sample names even when a NUL later makes the file look binary.
_BINARY_SIGNATURES = (
    (0, b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"),  # OLE/BIFF workbook
    (0, b"PK\x03\x04"),  # ZIP/OOXML workbook
    (0, b"QBINa"),  # Quantachrome QPS
    (2, b"MIC##&&FS"),  # Micromeritics SMP (two variable bytes precede it)
)


def import_failure_fingerprint(path: str | Path, error: BaseException | None = None) -> dict[str, Any] | None:
    """Fingerprint for ``path`` after a failed import, or ``None`` when nothing safe can be said."""
    try:
        fingerprint: dict[str, Any] = {}
        if error is not None:
            fingerprint["exc"] = type(error).__name__[:48]
            site = _error_site(error)
            if site:
                fingerprint["site"] = site
        file_path = Path(path)
        _add_file_facts(file_path, fingerprint)
        if file_path.suffix.lower() in EXCEL_SUFFIXES:
            _add_workbook_facts(file_path, fingerprint)
        fingerprint = fit_fingerprint({key: value for key, value in fingerprint.items() if value not in ("", [], None)})
        return validate_fingerprint(fingerprint) if fingerprint else None
    except Exception:
        return None


def _error_site(error: BaseException) -> str:
    """``module:function:line`` of the innermost frame inside this package."""
    site = ""
    for frame in traceback.extract_tb(error.__traceback__):
        try:
            frame_path = Path(frame.filename).resolve()
        except (OSError, ValueError):
            continue
        if _PACKAGE_DIR in frame_path.parents and frame_path.stem != "import_fingerprint":
            name = "".join(char for char in frame.name if char.isalnum() or char in "_<>")[:60] or "unknown"
            site = f"{frame_path.stem.lower()[:40]}:{name}:{int(frame.lineno or 0)}"
    return site


def _add_file_facts(path: Path, fingerprint: dict[str, Any]) -> None:
    try:
        fingerprint["size_kb"] = min(100_000_000, (path.stat().st_size + 1023) // 1024)
        with path.open("rb") as stream:
            head = stream.read(HEAD_BYTES)
    except OSError:
        fingerprint["head"] = "unreadable"
        return
    if not head:
        fingerprint["head"] = "empty"
        return
    text = _decode_text(head[:TEXT_SAMPLE_BYTES])
    if text is None:
        fingerprint["head"] = "binary"
        for offset, signature in _BINARY_SIGNATURES:
            if head[offset:offset + len(signature)] == signature:
                fingerprint["magic"] = signature[:8].hex()
                break
        searchable = head.decode("latin-1") + "\n" + head.decode("utf-16-le", errors="ignore")
    else:
        fingerprint["head"] = "text"
        keywords = keywords_in(text)
        if keywords:
            fingerprint["keywords"] = keywords
        searchable = _decode_text(head) or text
    markers = find_markers(searchable)
    if markers:
        fingerprint["markers"] = markers


def _decode_text(data: bytes) -> str | None:
    """Decoded text when ``data`` looks like a text file, else ``None``."""
    for bom, encoding in ((b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"), (b"\xef\xbb\xbf", "utf-8")):
        if data.startswith(bom):
            return data[len(bom):].decode(encoding, errors="ignore")
    if b"\x00" in data:
        return None
    control = sum(1 for byte in data if byte < 9 or 13 < byte < 32)
    if control > len(data) // 50:
        return None
    for encoding in ("utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _add_workbook_facts(path: Path, fingerprint: dict[str, Any]) -> None:
    try:
        if path.stat().st_size > MAX_WORKBOOK_BYTES:
            return
        from .excel_import import _read_workbook

        workbook = _read_workbook(path)
    except Exception:
        return
    sheets = workbook.sheets
    fingerprint["sheet_count"] = len(sheets)
    names: list[str] = []
    for sheet in sheets:
        name = sanitize_text(sheet.name, SHEET_TEXT_LIMIT) or "?"
        if name not in names:
            names.append(name)
    if names:
        fingerprint["sheets"] = names[:MAX_SHEETS]

    headers: list[str] = []
    texts: list[str] = []
    for sheet in sheets:
        rows = sheet.values[:MAX_SCAN_ROWS]
        for row in rows:
            texts.extend(str(cell) for cell in row[:MAX_SCAN_COLUMNS] if isinstance(cell, str))
        for header in _table_headers(rows):
            if header not in headers:
                headers.append(header)
    # Pressure tables first: they are what an isotherm import looks for.
    headers.sort(key=lambda header: not any(hint in header for hint in PRESSURE_HINTS))
    if headers:
        fingerprint["headers"] = headers[:MAX_HEADERS]
    markers = list(fingerprint.get("markers", []))
    for marker in find_markers("\n".join(texts)):
        if marker.lower() not in {item.lower() for item in markers}:
            markers.append(marker)
    if markers:
        fingerprint["markers"] = markers[:8]


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _table_headers(rows: list[list[Any]]) -> list[str]:
    """Column-title rows: text cells standing directly above numeric columns.

    Label/value pairs such as a sample name are not column titles and are skipped.
    """
    headers: list[str] = []
    for index, row in enumerate(rows[:-1]):
        columns = [column for column, cell in enumerate(row[:MAX_SCAN_COLUMNS])
                   if isinstance(cell, str) and cell.strip()]
        if len(columns) < 2:
            continue
        below = next((candidate for candidate in rows[index + 1:index + 3]
                      if any(cell not in (None, "") for cell in candidate)), None)
        if below is None:
            continue
        numeric = sum(1 for column in columns if column < len(below) and _is_number(below[column]))
        if numeric < 2 or numeric * 5 < len(columns) * 3:
            continue
        cells = [sanitize_text(row[column], 32) or "?" for column in columns]
        header = sanitize_text(" | ".join(cells), HEADER_TEXT_LIMIT)
        if header and header not in headers:
            headers.append(header)
    return headers
