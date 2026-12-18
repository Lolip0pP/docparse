"""TXT-ветка: прямой decode (chardet, fallback BOM/utf-8/cp1251/latin-1) -> page_content.

Без чанков (full context mode в OpenWebUI): весь файл в одном чанке.
Расширения: .txt .text .log .md (см. routing.TXT_EXTENSIONS).
Основной детектор — chardet; если chardet недоступен — BOM -> utf-8 strict ->
cp1251 strict (кириллица/Windows) -> latin-1 (всегда работает).
"""
from __future__ import annotations

import time

from . import config
from . import limits as limits_mod
from .logging_setup import log as _log  # переиспользуем основной docparse-лог


# BOM-маркеры (в порядке убывания специфичности) — fallback без chardet.
_BOMS = (
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
    (b"\xef\xbb\xbf", "utf-8-sig"),
)


def _detect_encoding(raw: bytes) -> tuple:
    """Возвращает (encoding, confidence).

    chardet (если установлен) с порогом confidence 0.5; ниже — BOM/strict-fallback.
    """
    try:
        import chardet
        det = chardet.detect(raw[:8192])
        enc = det.get("encoding") or "utf-8"
        conf = det.get("confidence", 0.0)
        if conf >= 0.5:
            return enc, conf
    except ImportError:
        pass
    # Fallback: BOM
    for bom, enc in _BOMS:
        if raw.startswith(bom):
            return enc, 1.0
    # strict-проба: utf-8 -> cp1251
    try:
        raw.decode("utf-8")
        return "utf-8", 0.9
    except UnicodeDecodeError:
        pass
    try:
        raw.decode("cp1251")
        return "cp1251", 0.7
    except UnicodeDecodeError:
        pass
    return "latin-1", 0.0


def _detect_decode(raw: bytes) -> tuple:
    """Возвращает (text, encoding). Декодирует raw в str согласно _detect_encoding."""
    enc, _ = _detect_encoding(raw)
    try:
        return raw.decode(enc), enc
    except (UnicodeDecodeError, LookupError):
        return raw.decode("latin-1"), "latin-1"


def process_text(raw: bytes, filename: str, elevated: bool = False) -> dict:
    """TXT-ветка: decode bytes -> page_content (один чанк).

    Возвращает {"status": int, "chunks": list|None, "hint": str|None}.
    status: 200 (успех), 413 (слишком большой).
    """
    t_start = time.time()
    size_mb = len(raw) / (1024 * 1024)
    _log.info(
        "TXT REQ  file=%s  bytes=%d  size=%.2fMB  elevated=%s",
        filename, len(raw), size_mb, elevated,
    )

    lim = limits_mod.get_limits("txt", elevated)
    max_file_mb = lim["max_file_mb"]
    if size_mb > max_file_mb:
        msg = (
            f"file too large: {size_mb:.1f}MB > limit {max_file_mb}MB "
            f"(env TXT_MAX_FILE_MB" + ("; elevated" if elevated else "") + ")"
        )
        _log.error("TXT LIMIT  file=%s  %s", filename, msg)
        return {
            "status": 413,
            "chunks": [
                {
                    "page_content": f"[TEXT PARSE ERROR] {msg}",
                    "metadata": {"source": filename, "page": 0, "error": True,
                                 "limit": "TXT_MAX_FILE_MB"},
                }
            ],
            "hint": None,
        }

    if not raw:
        return {
            "status": 200,
            "chunks": [
                {
                    "page_content": "[empty text file]",
                    "metadata": {"source": filename, "page": 0, "empty": True},
                }
            ],
            "hint": None,
        }

    # Decode: chardet (fallback BOM/utf-8/cp1251/latin-1) -> str
    text, encoding = _detect_decode(raw)
    _, confidence = _detect_encoding(raw)

    meta = {
        "source": filename,
        "page": 0,
        "text": True,
        "encoding": encoding,
        "encoding_confidence": round(confidence, 3),
        "bytes": len(raw),
    }
    _log.info(
        "TXT DONE  file=%s  enc=%s  conf=%.2f  chars=%d  total=%.3fs",
        filename, encoding, confidence, len(text), time.time() - t_start,
    )
    return {
        "status": 200,
        "chunks": [{"page_content": text, "metadata": meta}],
        "hint": None,
    }