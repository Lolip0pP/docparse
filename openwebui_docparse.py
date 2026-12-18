#!/usr/bin/env python3
"""Open WebUI External Document Loader -> Nemotron-3.5-Parse (vLLM).

Тонкий entrypoint: FastAPI-эндпоинты /health и /process + запуск uvicorn.
Вся логика — в пакете docparse/ (config, pipeline, branches, ...).
"""
from __future__ import annotations
import asyncio
import os

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from docparse import config
from docparse import limits as limits_mod
from docparse.branches import run_document_pipeline
from docparse.logging_setup import log
from docparse.routing import route_by_extension
from docparse.vllm_client import _health_check

import compression_check

# --- FastAPI app ---
app = FastAPI()


@app.get("/health")
async def health():
    loop = asyncio.get_running_loop()
    ok = await loop.run_in_executor(config.doc_pool, _health_check)
    return JSONResponse(
        {
            "status": "ok" if ok else "degraded",
            "vllm": config.VLLM_BASE_URL,
            "vllm_reachable": ok,
            "doc_workers": config.DOC_WORKERS,
            "max_workers": config.MAX_WORKERS,
            "vllm_global_limit": config.VLLM_GLOBAL_LIMIT,
            "pdf_dpi": config.PDF_DPI,
            "max_pages": config.MAX_PAGES,
            "clean_markdown": config.CLEAN_MARKDOWN,
            "postprocess": {
                "enabled": config.POSTPROCESS_ENABLED,
                "mode": config.POSTPROCESS_MODE,
                "dir": config.POSTPROCESS_DIR,
                "max_regions": config.POSTPROCESS_MAX_REGIONS,
            },
            "fallback": {
                "enabled": config.FALLBACK_ENABLED,
                "model": config.FALLBACK_MODEL,
                "url": config.FALLBACK_BASE_URL,
                "trigger": "finish_reason==length",
                "slow_page_hint_s": config.SLOW_PAGE_S,
            },
            "compression": {
                "module": "compression_check (stdlib zlib)",
                "normal_low": compression_check.NORMAL_LOW,
                "normal_high": compression_check.NORMAL_HIGH,
                "suspect": compression_check.SUSPECT,
                "strong": compression_check.STRONG,
                "fallback_enabled": config.COMPRESSION_FALLBACK_ENABLED,
                "fallback_threshold": config.COMPRESSION_FALLBACK_THRESHOLD,
                "fallback_workers": config.COMPRESSION_FB_WORKERS,
                "fallback_model": config.FALLBACK_MODEL if config.COMPRESSION_FALLBACK_ENABLED else None,
                "log_file": config.LOG_COMPRESSION,
                "policy": "ratio >= threshold -> parallel Qwen reparse; qwen fail -> [NEEDS REPARSE]",
            },
            "excel": {
                "workers": config.EXCEL_WORKERS,
                "queue_size": config.EXCEL_QUEUE_SIZE,
                "slots_free": config.excel_slots._value,
                "slots_in_use": config.EXCEL_QUEUE_SIZE - config.excel_slots._value,
                "cpu_total_limit": config.CPU_TOTAL_LIMIT,
                "max_file_mb": config.EXCEL_MAX_FILE_MB,
                "max_cells_per_sheet": config.EXCEL_MAX_CELLS_PER_SHEET,
                "max_chunk_tokens": config.EXCEL_MAX_CHUNK_TOKENS,
                "max_total_tokens": config.EXCEL_MAX_TOTAL_TOKENS,
                "tiktoken_encoding": config.TIKTOKEN_ENCODING,
            },
            "csv": {
                "max_file_mb": config.CSV_MAX_FILE_MB,
                "max_rows": config.CSV_MAX_ROWS,
                "max_chunk_tokens": config.CSV_MAX_CHUNK_TOKENS,
                "log_file": config.EXCEL_LOG_FILE,
            },
            "limits": _limits_health(),
        },
        status_code=200 if ok else 503,
    )


# --- Elevated-флаг (повышенные лимиты, docparse/limits.py) ---
_ELEVATED_HEADER = "x-docparse-elevated"
_ELEVATED_TOKEN_HEADER = "x-docparse-token"
_ROUTES = ("pdf", "image", "txt", "office", "excel", "csv")


def _limits_health() -> dict:
    """Секция limits для /health: обычные и elevated-значения по маршрутам."""
    return {
        "elevated_header": "X-Docparse-Elevated: 1"
        + (" (+ X-Docparse-Token)" if limits_mod.ELEVATED_TOKEN else ""),
        "normal": {r: limits_mod.get_limits(r) for r in _ROUTES},
        "elevated": {r: limits_mod.get_limits(r, elevated=True) for r in _ROUTES},
    }


def _resolve_elevated(request: Request):
    """X-Docparse-Elevated: 1 -> (True, None); иначе (False, None).

    Если задан env ELEVATED_TOKEN — требуется X-Docparse-Token с тем же
    значением, иначе (False, JSONResponse 403).
    """
    val = (request.headers.get(_ELEVATED_HEADER) or "").strip().lower()
    if val not in ("1", "true", "yes"):
        return False, None
    if limits_mod.ELEVATED_TOKEN:
        token = (request.headers.get(_ELEVATED_TOKEN_HEADER) or "").strip()
        if token != limits_mod.ELEVATED_TOKEN:
            return False, JSONResponse(
                {
                    "detail": (
                        "X-Docparse-Elevated requires a valid X-Docparse-Token "
                        "header (env ELEVATED_TOKEN)"
                    )
                },
                status_code=403,
            )
    return True, None


def _pre_body_limit(route: str, elevated: bool, request: Request):
    """Pre-body reject: для нетабличных маршрутов отклоняем файл по
    Content-Length ДО чтения тела — большой файл вообще не качается в сервис.

    Возвращает JSONResponse(413) или None. Если Content-Length отсутствует
    (chunked) — None, фактическую проверку сделает ветка по len(raw).
    """
    if route not in limits_mod.NON_TABLE_ROUTES:
        return None
    lim = limits_mod.get_limits(route, elevated)
    max_mb = lim.get("max_file_mb")
    if not max_mb:
        return None
    try:
        cl = int(request.headers.get("content-length") or "")
    except ValueError:
        return None
    if cl > max_mb * 1024 * 1024:
        msg = (
            f"file too large: Content-Length {cl / (1024 * 1024):.1f}MB > limit "
            f"{max_mb}MB (route '{route}'"
            + ("; elevated" if elevated else "") + ")"
        )
        log.info("PRE-BODY LIMIT  route=%s  %s", route, msg)
        return JSONResponse({"detail": msg}, status_code=413)
    return None


@app.api_route("/process", methods=["PUT", "POST"])
async def process(
    request: Request, x_filename: str = Header(default="", alias="X-Filename")
):
    """Async end-point: читает body и ДЕЛЕГИРУЕТ тяжёлую работу в doc_pool.

    Event loop НЕ блокируется: pymupdf/vLLM/Qwen/excel/postprocess
    исполняются в потоках пула (DOC_WORKERS). Параллельные документы не ждут
    друг друга; /health отвечает мгновенно.

    Методы: PUT (исторический) + POST (OpenWebUI External Document Loader
    шлёт POST — через заголовки метод не переопределить, поэтому принимаем оба).
    """
    ct = request.headers.get("content-type", "")
    elevated, err = _resolve_elevated(request)
    if err is not None:
        return err
    route = route_by_extension(x_filename)
    # Нетабличные форматы: отклоняем слишком большие файлы ДО чтения тела.
    early = _pre_body_limit(route, elevated, request)
    if early is not None:
        return early
    raw = await request.body()
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            config.doc_pool, run_document_pipeline, raw, ct, route, x_filename, elevated
        )
    except Exception as e:
        # Непредвиденное исключение конвейера (вне обработанных веток):
        # отдаем 500 с detail вместо "голого" Internal Server Error, чтобы
        # OpenWebUI/логи показывали причину, а не пустой 500.
        log.exception("PIPELINE EXCEPTION  file=%s", x_filename or "?")
        return JSONResponse(
            {"detail": f"pipeline exception: {type(e).__name__}: {e}"},
            status_code=500,
        )
    status = result["status"]
    hint = result.get("hint")
    chunks = result["chunks"]
    if hint is not None and chunks is None:
        # 4xx/5xx: detail-ответ
        return JSONResponse({"detail": hint}, status_code=status)
    if hint is not None:
        # 200 с hint (например, excel-ошибка): hint в логи, chunks как есть
        log.info("HINT  file=%s  %s", x_filename or "?", hint)
    return JSONResponse(chunks, status_code=status)


if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8100"))
    # --- HTTPS (TLS прямо в uvicorn, аналог vLLM --ssl-certfile/--ssl-keyfile) ---
    # SSL_CERTFILE/SSL_KEYFILE: серверный сертификат + приватный ключ (PEM).
    # ВАЖНО: не путать с SSL_CERT_FILE (без второго E) — это CA-бандл для
    # ИСХОДЯЩИХ TLS-вызовов (vLLM/Qwen), задаётся в Dockerfile.
    # Если SSL_CERTFILE/SSL_KEYFILE не заданы — слушаем обычный HTTP.
    ssl_certfile = os.environ.get("SSL_CERTFILE") or None
    ssl_keyfile = os.environ.get("SSL_KEYFILE") or None
    if ssl_certfile and not ssl_keyfile:
        log.warning("SSL_CERTFILE задан, но SSL_KEYFILE нет — HTTPS не включится")
        ssl_certfile = None
    if ssl_keyfile and not ssl_certfile:
        log.warning("SSL_KEYFILE задан, но SSL_CERTFILE нет — HTTPS не включится")
        ssl_keyfile = None
    scheme = "https" if (ssl_certfile and ssl_keyfile) else "http"
    log.info(
        "START  host=%s  port=%d  scheme=%s  vllm=%s  doc_workers=%d  workers=%d  render_workers=%d  "
        "dpi=%d  max_pages=%d  clean=%s  global_limit=%d  postprocess=%s(%s)  "
        "fallback=%s  slow_page_hint=%.0fs  "
        "compression_fallback=%s(threshold=%.1f,workers=%d)  normal=%s/%s  suspect=%s  strong=%s  comp_log=%s  "
        "csv(max=%dMB,rows=%d,tok=%d)  excel(max=%dMB)",
        host,
        port,
        scheme,
        config.VLLM_BASE_URL,
        config.DOC_WORKERS,
        config.MAX_WORKERS,
        config.RENDER_WORKERS,
        config.PDF_DPI,
        config.MAX_PAGES,
        config.CLEAN_MARKDOWN,
        config.VLLM_GLOBAL_LIMIT,
        config.POSTPROCESS_ENABLED,
        config.POSTPROCESS_MODE,
        config.FALLBACK_ENABLED,
        config.SLOW_PAGE_S,
        config.COMPRESSION_FALLBACK_ENABLED,
        config.COMPRESSION_FALLBACK_THRESHOLD,
        config.COMPRESSION_FB_WORKERS,
        compression_check.NORMAL_LOW,
        compression_check.NORMAL_HIGH,
        compression_check.SUSPECT,
        compression_check.STRONG,
        config.LOG_COMPRESSION,
        config.CSV_MAX_FILE_MB,
        config.CSV_MAX_ROWS,
        config.CSV_MAX_CHUNK_TOKENS,
        config.EXCEL_MAX_FILE_MB,
    )
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="info",
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
    )
