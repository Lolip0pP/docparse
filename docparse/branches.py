"""Ветки excel/csv + общая маршрутизация документов.

Excel/CSV: слоты (excel_slots, BoundedSemaphore) + CPU-семафор + parse_workbook/csv_parser
+ tiktoken.

Возвращаемый формат всех process_*: {"status": int, "chunks": list|None, "hint": str|None}.
"""
from __future__ import annotations

import time

from . import config
from . import limits as limits_mod
from .logging_setup import excel_log, log
from .pipeline import run_image_pipeline, run_pdf_pipeline
from .routing import CSV_MIME, TXT_MIME, is_image
from .text import process_text
from .tokens import _token_count

import csv_parser


def _error_chunk(kind: str, filename: str, msg: str,
                 limit: str = None, http: int = None) -> list:
    """Один чанк с текстом ошибки (OpenWebUI покажет его в RAG как 'не распарсился').

    `limit` — имя env-переменной лимита (попадает в metadata.limit),
    `http` — HTTP-статус, который ЛОГИРУЕТСЯ (OpenWebUI получает 200 с чанком
    ошибки; http-статус нужен только для логирования/мониторинга).
    """
    meta = {"source": filename, "page": 0, "error": True}
    if limit:
        meta["limit"] = limit
    if http is not None:
        meta["http_status"] = http
    return [{"page_content": f"[{kind.upper()} PARSE ERROR] {msg}", "metadata": meta}]


def process_excel(raw: bytes, filename: str, elevated: bool = False) -> dict:
    """Excel-ветка: слоты (BoundedSemaphore) + CPU-семафор + parse_workbook + tiktoken.

    Возвращает {"status": int, "chunks": list, "hint": None}. status:
      200 — успех (chunks непустые или есть chunks + errors)
      413 — файл больше EXCEL_MAX_FILE_MB
      503 — слоты Excel заняты (EXCEL_QUEUE_SIZE параллельных документов)
    """
    t_start = time.time()
    size_mb = len(raw) / (1024 * 1024)
    excel_log.info(
        "EXCEL REQ  file=%s  size=%.2fMB  elevated=%s", filename, size_mb, elevated
    )

    # 0. Лимиты маршрута (обычные или elevated — docparse/limits.py).
    lim = limits_mod.get_limits("excel", elevated)
    max_file_mb = lim["max_file_mb"]
    max_total_tokens = lim["max_total_tokens"]

    # 1. Лимит размера (до слотов, чтобы не занимать слот зря)
    if size_mb > max_file_mb:
        msg = (
            f"file too large: {size_mb:.1f}MB > limit {max_file_mb}MB "
            f"(env EXCEL_MAX_FILE_MB" + ("; elevated" if elevated else "") + ")"
        )
        excel_log.error("EXCEL LIMIT  file=%s  %s", filename, msg)
        return {"status": 413,
                "chunks": _error_chunk("excel", filename, msg, limit="EXCEL_MAX_FILE_MB", http=413),
                "hint": None}

    # 2. Слоты Excel/CSV: BoundedSemaphore как СЧЁТЧИК параллельных документов.
    #    acquire(blocking=False) = занять слот; False -> 503.
    #    release() в finally — освобождает слот.
    #    (Замена queue.Queue(maxsize): тот подход был сломан — qsize() рос
    #    монотонно, и после EXCEL_QUEUE_SIZE успешных запросов очередь была
    #    "вечно" Full. См. config.excel_slots, багфикс 2026-12-08.)
    if not config.excel_slots.acquire(blocking=False):
        msg = (
            f"excel slots full: {config.EXCEL_QUEUE_SIZE} documents in parallel "
            f"(env EXCEL_QUEUE_SIZE); retry later"
        )
        excel_log.error("EXCEL SLOTS FULL  file=%s  %s", filename, msg)
        return {"status": 503,
                "chunks": _error_chunk("excel", filename, msg, limit="EXCEL_QUEUE_SIZE", http=503),
                "hint": None}

    try:
        # 3. CPU-семафор + парсинг (весь parse_workbook под CPU-семафором,
        #    чтобы не забивать ядра вместе с PDF-рендером)
        config.cpu_semaphore.acquire()
        try:
            from excel_parser import parse_workbook

            result = parse_workbook(
                content=raw,
                filename=filename,
                max_cells_per_sheet=lim["max_cells_per_sheet"],
                max_chunk_tokens=config.EXCEL_MAX_CHUNK_TOKENS,
                compact=True,  # компактный рендер: без boilerplate, −35% токенов
            )
        finally:
            config.cpu_semaphore.release()

        # 4. Ошибки парсера
        wb_errors = list(result.workbook.errors or [])
        if wb_errors and not result.chunks:
            errs = "; ".join(str(e) for e in wb_errors[:3])
            excel_log.error("EXCEL FAIL  file=%s  %s", filename, errs)
            return {"status": 200,
                    "chunks": _error_chunk("excel", filename, f"parse failed: {errs}"),
                    "hint": None}

        # 5. Маппинг chunks -> page_content/metadata (tiktoken, не len//4)
        #    + обрезка по EXCEL_MAX_TOTAL_TOKENS (аналог PDF MAX_PAGES).
        out = []
        total_tokens = 0
        truncated = False
        total_chunks = len(result.chunks)
        for i, ch in enumerate(result.chunks, start=1):
            try:
                tok = _token_count(ch.render_text)
            except Exception as e:
                excel_log.warning(
                    "EXCEL TIKTOKEN FAIL  file=%s  chunk=%d  %r; fallback len//4",
                    filename, i, e,
                )
                tok = max(len(ch.render_text) // 4, 1)

            # Обрезка по суммарному бюджету: если текущий чанк не помещается
            # в max_total_tokens — останавливаемся, помечаем последний
            # переданный чанк как truncated. Аналог PDF MAX_PAGES.
            if total_tokens + tok > max_total_tokens and out:
                truncated = True
                last_meta = out[-1]["metadata"]
                last_meta["truncated"] = True
                last_meta["truncation_reason"] = "token_limit"
                last_meta["truncation_limit"] = max_total_tokens
                last_meta["chunks_total"] = total_chunks
                last_meta["chunks_sent"] = len(out)
                break

            total_tokens += tok
            bt = getattr(ch, "block_type", None)
            if hasattr(bt, "value"):
                bt = bt.value  # BlockType enum -> str
            meta = {
                "source": filename,
                "page": i,
                "sheet": getattr(ch, "sheet_name", ""),
                "source_uri": ch.source_uri,
                "block_type": bt,
                "token_count": tok,  # точный (tiktoken), переопределяем len//4 из парсера
                "workbook_hash": getattr(result.workbook, "workbook_hash", None),
                "chunk_id": getattr(ch, "chunk_id", None),
            }
            # table_part (если чанк — часть большой таблицы) — из ch.metadata
            cm = getattr(ch, "metadata", None) or {}
            if isinstance(cm, dict) and cm.get("table_part"):
                meta["table_part"] = cm["table_part"]
            out.append({"page_content": ch.render_text, "metadata": meta})

        if truncated:
            excel_log.warning(
                "EXCEL TRUNCATED  file=%s  budget=%d  sent=%d/%d chunks  "
                "tokens_used=%d  (env EXCEL_MAX_TOTAL_TOKENS%s)",
                filename, max_total_tokens, "; elevated" if elevated else "",
                len(out), total_chunks, total_tokens,
            )

        # Предупреждение: были и errors, и chunks — логируем, но chunks отдаём
        if wb_errors:
            excel_log.warning(
                "EXCEL PARTIAL  file=%s  chunks=%d  errors=%d  first=%s",
                filename, len(out), len(wb_errors), str(wb_errors[0])[:200],
            )

        excel_log.info(
            "EXCEL DONE  file=%s  chunks=%d  total_tokens=%d  truncated=%s  time=%.2fs",
            filename, len(out), total_tokens, truncated, time.time() - t_start,
        )
        return {"status": 200, "chunks": out, "hint": None}

    except Exception as e:
        msg = f"parse exception: {type(e).__name__}: {e}"
        excel_log.exception("EXCEL EXCEPTION  file=%s", filename)
        return {"status": 200,
                "chunks": _error_chunk("excel", filename, msg), "hint": None}
    finally:
        config.excel_slots.release()


def process_csv(raw: bytes, filename: str, elevated: bool = False) -> dict:
    """CSV-ветка: слоты (BoundedSemaphore) + CPU-семафор + csv_parser + tiktoken.

    Возвращает {"status": int, "chunks": list, "hint": None}. status:
      200 — успех (chunks непустые или есть chunks + errors)
      413 — файл больше CSV_MAX_FILE_MB
      503 — слоты Excel/CSV заняты (EXCEL_QUEUE_SIZE параллельных документов)
    """
    t_start = time.time()
    size_mb = len(raw) / (1024 * 1024)
    excel_log.info(
        "CSV REQ  file=%s  size=%.2fMB  elevated=%s", filename, size_mb, elevated
    )

    lim = limits_mod.get_limits("csv", elevated)
    max_file_mb = lim["max_file_mb"]
    max_total_tokens = lim["max_total_tokens"]

    if size_mb > max_file_mb:
        msg = (
            f"file too large: {size_mb:.1f}MB > limit {max_file_mb}MB "
            f"(env CSV_MAX_FILE_MB" + ("; elevated" if elevated else "") + ")"
        )
        excel_log.error("CSV LIMIT  file=%s  %s", filename, msg)
        return {"status": 413,
                "chunks": _error_chunk("csv", filename, msg, limit="CSV_MAX_FILE_MB", http=413),
                "hint": None}

    if not config.excel_slots.acquire(blocking=False):
        msg = (
            f"CSV slots full: {config.EXCEL_QUEUE_SIZE} documents in parallel "
            f"(env EXCEL_QUEUE_SIZE); retry later"
        )
        excel_log.error("CSV SLOTS FULL  file=%s  %s", filename, msg)
        return {"status": 503,
                "chunks": _error_chunk("csv", filename, msg, limit="EXCEL_QUEUE_SIZE", http=503),
                "hint": None}

    try:
        config.cpu_semaphore.acquire()
        try:
            result = csv_parser.parse_csv(
                raw=raw,
                filename=filename,
                max_file_mb=config.CSV_MAX_FILE_MB,
                max_rows=lim["max_rows"],
                max_chunk_tokens=config.CSV_MAX_CHUNK_TOKENS,
                token_counter=_token_count,
            )
        finally:
            config.cpu_semaphore.release()

        if result.errors and not result.chunks:
            errs = "; ".join(result.errors[:3])
            excel_log.error("CSV FAIL  file=%s  %s", filename, errs)
            return {"status": 200,
                    "chunks": _error_chunk("csv", filename, f"parse failed: {errs}"),
                    "hint": None}

        out = []
        total_tokens = 0
        truncated = False
        total_chunks = len(result.chunks)
        for i, ch in enumerate(result.chunks, start=1):
            content = ch["page_content"]
            tok = ch["metadata"].get("token_count", max(len(content) // 4, 1))

            # Обрезка по суммарному бюджету (аналог Excel)
            if total_tokens + tok > max_total_tokens and out:
                truncated = True
                last_meta = out[-1]["metadata"]
                last_meta["truncated"] = True
                last_meta["truncation_reason"] = "token_limit"
                last_meta["truncation_limit"] = max_total_tokens
                last_meta["chunks_total"] = total_chunks
                last_meta["chunks_sent"] = len(out)
                break

            total_tokens += tok
            meta = {
                "source": filename,
                "page": i,
                "block_type": "table",
                "token_count": tok,
                "encoding": result.encoding,
                "total_rows": result.total_rows,
            }
            out.append({"page_content": content, "metadata": meta})

        if truncated:
            excel_log.warning(
                "CSV TRUNCATED  file=%s  budget=%d  sent=%d/%d chunks  "
                "tokens_used=%d  (env EXCEL_MAX_TOTAL_TOKENS%s)",
                filename, max_total_tokens, "; elevated" if elevated else "",
                len(out), total_chunks, total_tokens,
            )

        if result.errors:
            excel_log.warning(
                "CSV PARTIAL  file=%s  chunks=%d  errors=%d  first=%s",
                filename, len(out), len(result.errors), str(result.errors[0])[:200],
            )

        excel_log.info(
            "CSV DONE  file=%s  chunks=%d  rows=%d  total_tokens=%d  "
            "truncated=%s  encoding=%s  time=%.2fs",
            filename, len(out), result.total_rows, total_tokens,
            truncated, result.encoding, time.time() - t_start,
        )
        return {"status": 200, "chunks": out, "hint": None}

    except Exception as e:
        msg = f"parse exception: {type(e).__name__}: {e}"
        excel_log.exception("CSV EXCEPTION  file=%s", filename)
        return {"status": 200,
                "chunks": _error_chunk("csv", filename, msg), "hint": None}
    finally:
        config.excel_slots.release()



def run_document_pipeline(
    raw: bytes, ct: str, route: str, filename: str, elevated: bool = False
) -> dict:
    """Маршрутизация документов по веткам (исполняется в doc_pool).

    Тяжёлая PDF/image-ветка (pymupdf-рендер + vLLM + postprocess) и CPU-ветки
    (excel/csv) исполняются в потоках _doc_pool — event loop не блокируется.

    elevated: повышенные лимиты (заголовок X-Docparse-Elevated: 1,
    см. docparse/limits.py).

    Возвращает {"status": int, "chunks": list|None, "hint": str|None}.
    """
    t_start = time.time()
    log.info(
        "REQ  file=%s  ctype=%s  bytes=%d  route=%s  elevated=%s",
        filename or "?", ct, len(raw), route, elevated,
    )

    # ===== EXCEL (независимая ветка, свои слоты + CPU-семафор) =====
    if route == "excel" or (
        route == "unknown"
        and ("spreadsheetml" in ct or ct == "application/vnd.ms-excel")
    ):
        return process_excel(raw, filename or "<in-memory>", elevated)

    # ===== CSV (слоты + CPU-семафор + csv_parser) =====
    if route == "csv" or (
        route == "unknown" and ct in CSV_MIME
    ):
        return process_csv(raw, filename or "<in-memory>", elevated)

    # ===== TXT (прямой decode, без чанков) =====
    if route == "txt" or (route == "unknown" and ct in TXT_MIME):
        return process_text(raw, filename or "<in-memory>", elevated)

    # ===== OFFICE (DOCX/PPTX → markdown; DOC/PPT → 415) =====
    if route == "office":
        from .office import process_office
        return process_office(raw, filename or "<in-memory>", elevated)

    if route == "unknown":
        return {
            "status": 415,
            "chunks": None,
            "hint": (
                f"Unsupported file: '{filename or '<empty>'}' "
                f"(content-type '{ct}'). "
                f"Supported: .pdf, .png/.jpg/.jpeg/.webp, .xlsx/.xlsm/.xls, "
                f".csv/.tsv, .txt/.md/.log, .docx/.pptx"
            ),
        }

    # ===== PDF / IMAGE: тяжёлые ветки (vLLM) =====
    if ct == "application/pdf" or route == "pdf":
        # PDF: стриминговый конвейер (рендер чанками + vLLM пересекаются)
        return run_pdf_pipeline(raw, filename, elevated)
    elif is_image(ct) or route == "image":
        # Изображение: одна страница
        return run_image_pipeline(raw, filename, elevated)
    else:
        return {
            "status": 415,
            "chunks": None,
            "hint": f"Unsupported content-type: {ct}",
        }