#!/usr/bin/env python3
"""CSV/TSV parser: flat file -> markdown table chunks (CPU, no GPU).

Mirrors the Excel pipeline structure: bounded queue + CPU semaphore + tiktoken
chunking. Each chunk repeats the header row so downstream RAG can match columns.
"""

from __future__ import annotations

import csv
import io
import logging
import re
from dataclasses import dataclass, field

log = logging.getLogger("docparse_csv")


class CsvParseError(Exception):
    """CSV parsing failed (encoding, size, format)."""


@dataclass
class CsvResult:
    chunks: list[dict] = field(default_factory=list)  # [{page_content, metadata}]
    errors: list[str] = field(default_factory=list)
    total_rows: int = 0
    total_tokens: int = 0
    encoding: str = ""


def _decode(raw: bytes) -> tuple[str, str]:
    """Try UTF-8 -> cp1251 -> latin-1. Returns (text, encoding_used)."""
    for enc in ("utf-8-sig", "cp1251", "latin-1"):
        try:
            return raw.decode(enc), enc
        except (UnicodeDecodeError, ValueError):
            continue
    raise CsvParseError("undecodable: tried utf-8, cp1251, latin-1")


def _detect_delimiter(text: str) -> str:
    """Detect delimiter from first line (csv.Sniffer with fallback)."""
    first_line = text.split("\n", 1)[0]
    try:
        dialect = csv.Sniffer().sniff(first_line, delimiters=",;\t|")
        return dialect.delimiter
    except csv.Error:
        # Fallback: count occurrences
        counts = {d: first_line.count(d) for d in (",", ";", "\t", "|")}
        best = max(counts, key=counts.get)
        return best if counts[best] > 0 else ","


def parse_csv(
    raw: bytes,
    filename: str,
    max_file_mb: int = 50,
    max_rows: int = 50000,
    max_chunk_tokens: int = 2000,
    token_counter=None,
) -> CsvResult:
    """Parse CSV/TSV bytes into markdown-table chunks.

    Args:
        raw: Raw file bytes.
        filename: Display filename.
        max_file_mb: File size limit.
        max_rows: Row limit.
        max_chunk_tokens: Per-chunk token budget (header repeated per chunk).
        token_counter: callable(text) -> int (tiktoken). Defaults to len//4.

    Returns:
        CsvResult with chunks, errors, metadata.
    """
    result = CsvResult()
    size_mb = len(raw) / (1024 * 1024)

    if size_mb > max_file_mb:
        result.errors.append(f"file too large: {size_mb:.1f}MB > limit {max_file_mb}MB")
        return result

    # Decode
    text, encoding = _decode(raw)
    result.encoding = encoding
    log.info("CSV DECODE  file=%s  encoding=%s  size=%.2fMB", filename, encoding, size_mb)

    # Detect delimiter
    delim = _detect_delimiter(text)
    log.info("CSV DELIM  file=%s  delimiter=%r", filename, delim)

    # Parse rows
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    rows = []
    for i, row in enumerate(reader):
        if i >= max_rows:
            result.errors.append(f"row limit reached: {max_rows} rows (truncated)")
            break
        # Skip completely empty rows
        if all(not cell.strip() for cell in row):
            continue
        rows.append(row)

    if not rows:
        result.errors.append("no data rows found")
        return result

    result.total_rows = len(rows)
    header = rows[0]
    data_rows = rows[1:]

    if not data_rows:
        result.errors.append("header only, no data rows")
        return result

    # Token counter
    if token_counter is None:
        token_counter = lambda t: max(len(t) // 4, 1)

    # Build markdown table chunks
    header_line = "| " + " | ".join(cell.strip() for cell in header) + " |"
    separator_line = "|" + "|".join("---" for _ in header) + "|"
    header_block = f"{header_line}\n{separator_line}\n"

    chunks: list[dict] = []
    current_lines: list[str] = []
    current_tokens = 0
    chunk_idx = 0
    total_rows_in_chunk = 0

    for row in data_rows:
        # Pad/truncate row to header width
        if len(row) < len(header):
            row = row + [""] * (len(header) - len(row))
        elif len(row) > len(header):
            row = row[: len(header)]
        line = "| " + " | ".join(cell.strip() for cell in row) + " |"
        line_tokens = token_counter(line)

        # If adding this line would exceed budget, flush current chunk
        if current_lines and current_tokens + line_tokens > max_chunk_tokens:
            chunk_idx += 1
            _flush_chunk(
                chunks, chunk_idx, header_block, current_lines,
                filename, token_counter, total_rows_in_chunk,
            )
            current_lines = []
            current_tokens = 0
            total_rows_in_chunk = 0

        current_lines.append(line)
        current_tokens += line_tokens
        total_rows_in_chunk += 1

    # Flush last chunk
    if current_lines:
        chunk_idx += 1
        _flush_chunk(
            chunks, chunk_idx, header_block, current_lines,
            filename, token_counter, total_rows_in_chunk,
        )

    result.chunks = chunks
    result.total_tokens = sum(c["metadata"]["token_count"] for c in chunks)
    return result


def _flush_chunk(
    chunks: list[dict],
    chunk_idx: int,
    header_block: str,
    lines: list[str],
    filename: str,
    token_counter,
    rows_in_chunk: int,
):
    text = header_block + "\n".join(lines)
    tok = token_counter(text)
    meta = {
        "source": filename,
        "page": chunk_idx,
        "block_type": "table",
        "token_count": tok,
        "rows": rows_in_chunk,
    }
    chunks.append({"page_content": text, "metadata": meta})
