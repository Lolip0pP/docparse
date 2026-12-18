"""Лимиты маршрутов: обычный режим и elevated (заголовок X-Docparse-Elevated).

Единая точка правды для лимитов по маршрутам.

  * Обычные значения — для запросов из OpenWebUI (лимит "по умолчанию").
  * Elevated-значения — для curl/внешних интеграций: заголовок
    X-Docparse-Elevated: 1 (+ X-Docparse-Token, если задан env ELEVATED_TOKEN).

Нетабличные маршруты (pdf/image/txt/office): превышение ЛЮБОГО лимита —
413-ошибка, truncate убран (файл либо грузится целиком, либо ошибка).
Табличные (excel/csv): truncate по max_total_tokens/max_rows как раньше.
"""
from __future__ import annotations

import os


def _int(name: str, default: str) -> int:
    return int(os.environ.get(name, default))


# --- Elevated-флаг ---
# Если ELEVATED_TOKEN задан (непустой), запрос с X-Docparse-Elevated: 1 обязан
# передать X-Docparse-Token с тем же значением, иначе 403. Пустой = флаг открыт.
ELEVATED_TOKEN = os.environ.get("ELEVATED_TOKEN", "").strip()

# Маршруты, где превышение лимита = 413-ошибка (не truncate).
NON_TABLE_ROUTES = frozenset({"pdf", "image", "txt", "office"})

# --- Обычные лимиты (route -> {лимит: значение}) ---
_LIMITS: dict[str, dict] = {
    "pdf": {
        "max_file_mb": _int("PDF_MAX_FILE_MB", "50"),
        "max_pages": _int("MAX_PAGES", "250"),
    },
    "image": {
        "max_file_mb": _int("IMAGE_MAX_FILE_MB", "20"),
    },
    "txt": {
        "max_file_mb": _int("TXT_MAX_FILE_MB", "10"),
    },
    "office": {
        "max_file_mb": _int("OFFICE_MAX_FILE_MB", "50"),
        "max_chars": _int("OFFICE_MAX_CHARS", "2000000"),
        "max_slides": _int("OFFICE_MAX_SLIDES", "250"),
    },
    "excel": {
        "max_file_mb": _int("EXCEL_MAX_FILE_MB", "100"),
        "max_cells_per_sheet": _int("EXCEL_MAX_CELLS_PER_SHEET", "2000000"),
        "max_total_tokens": _int("EXCEL_MAX_TOTAL_TOKENS", "150000"),
    },
    "csv": {
        "max_file_mb": _int("CSV_MAX_FILE_MB", "50"),
        "max_rows": _int("CSV_MAX_ROWS", "50000"),
        # CSV режется тем же бюджетом, что и Excel (исторически один env).
        "max_total_tokens": _int("EXCEL_MAX_TOTAL_TOKENS", "150000"),
    },
}

# --- Elevated-лимиты (X-Docparse-Elevated: 1) ---
_LIMITS_ELEVATED: dict[str, dict] = {
    "pdf": {
        "max_file_mb": _int("ELEVATED_PDF_MAX_FILE_MB", "500"),
        "max_pages": _int("ELEVATED_MAX_PAGES", "2500"),
    },
    "image": {
        "max_file_mb": _int("ELEVATED_IMAGE_MAX_FILE_MB", "100"),
    },
    "txt": {
        "max_file_mb": _int("ELEVATED_TXT_MAX_FILE_MB", "100"),
    },
    "office": {
        "max_file_mb": _int("ELEVATED_OFFICE_MAX_FILE_MB", "500"),
        "max_chars": _int("ELEVATED_OFFICE_MAX_CHARS", "20000000"),
        "max_slides": _int("ELEVATED_OFFICE_MAX_SLIDES", "2500"),
    },
    "excel": {
        "max_file_mb": _int("ELEVATED_EXCEL_MAX_FILE_MB", "1000"),
        "max_cells_per_sheet": _int("ELEVATED_EXCEL_MAX_CELLS_PER_SHEET", "20000000"),
        "max_total_tokens": _int("ELEVATED_EXCEL_MAX_TOTAL_TOKENS", "1000000"),
    },
    "csv": {
        "max_file_mb": _int("ELEVATED_CSV_MAX_FILE_MB", "500"),
        "max_rows": _int("ELEVATED_CSV_MAX_ROWS", "1000000"),
        "max_total_tokens": _int("ELEVATED_EXCEL_MAX_TOTAL_TOKENS", "1000000"),
    },
}


def get_limits(route: str, elevated: bool = False) -> dict:
    """Лимиты маршрута: обычные или elevated (возвращается копия — можно мутировать)."""
    table = _LIMITS_ELEVATED if elevated else _LIMITS
    return dict(table.get(route, {}))
