"""Роутинг документов по расширению/MIME."""
from __future__ import annotations

import os

EXCEL_EXTENSIONS = {".xlsx", ".xlsm", ".xls"}
CSV_EXTENSIONS = {".csv", ".tsv"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
PDF_EXTENSIONS = {".pdf"}
TXT_EXTENSIONS = {".txt", ".text", ".log", ".md"}
OFFICE_EXTENSIONS = {".docx", ".pptx", ".doc", ".ppt"}
CSV_MIME = {"text/csv", "text/tab-separated-values"}
TXT_MIME = {"text/plain", "text/markdown"}


def route_by_extension(filename: str) -> str:
    """Роутинг по расширению файла (из X-Filename). MIME не используем:
    браузеры часто шлют application/octet-stream для .xlsx.

    Возвращает: "pdf" | "image" | "excel" | "csv" | "txt" | "unknown".
    """
    ext = os.path.splitext(filename or "")[1].lower()
    if ext in PDF_EXTENSIONS:
        return "pdf"
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in EXCEL_EXTENSIONS:
        return "excel"
    if ext in CSV_EXTENSIONS:
        return "csv"
    if ext in TXT_EXTENSIONS:
        return "txt"
    if ext in OFFICE_EXTENSIONS:
        return "office"
    return "unknown"


def is_image(ct: str) -> bool:
    return ct in ("image/png", "image/jpeg", "image/webp")
