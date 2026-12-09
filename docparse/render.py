"""Рендер PDF в PNG: PyMuPDF (fitz) + ProcessPoolExecutor (стриминг).

Без системных утилит (poppler-utils): pdfinfo/pdftoppm заменены на PyMuPDF
(fitz.open + get_pixmap). PyMuPDF держит GIL во время rasterization, поэтому
параллелизм достигается через ProcessPoolExecutor (не ThreadPool): каждый
воркер — отдельный процесс со своим fitz.

RENDER_WORKERS процессов делят PDF на чанки страниц; каждый процесс открывает
свой fitz (отдельный MuPDF-экземпляр, параллельный, GIL не мешает) и рендерит
свои страницы в PNG. Result по мере готовности — yield (idx, png_bytes).
"""
from __future__ import annotations

import time
from concurrent.futures import ProcessPoolExecutor, as_completed

from . import config
from .logging_setup import log

try:
    import fitz  # PyMuPDF
except ImportError:  # pragma: no cover — только для ранней ошибки
    fitz = None


def _pdf_page_count(pdf_bytes: bytes) -> int:
    """Число страниц в PDF (fitz.open по bytes)."""
    if fitz is None:
        raise RuntimeError("pymupdf not installed (pip install pymupdf)")
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        n = doc.page_count
    finally:
        doc.close()
    if n == 0:
        raise RuntimeError("PDF has 0 pages")
    return n


def _render_chunk_worker(args: tuple) -> list:
    """Воркер-процесс: один чанк -> список (page_idx, png_bytes).

    args: (pdf_bytes, first, last) — 1-based границы страниц (включительно).
    Возвращает list[(page_idx_1based, png_bytes)] в порядке страниц.

    Каждый воркер открывает СВОЙ fitz-документ (отдельный MuPDF-экземпляр,
    нет общих состояний между процессами). GIL не мешает: процессы.
    """
    pdf_bytes, first, last = args
    if fitz is None:
        raise RuntimeError("pymupdf not installed (pip install pymupdf)")
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    out = []
    try:
        dpi = config.PDF_DPI
        # fitz page indices: 0-based. first/last — 1-based (включительно).
        for p in range(first, last + 1):
            page = doc[p - 1]
            pix = page.get_pixmap(dpi=dpi)
            out.append((p, pix.tobytes("png")))
    finally:
        doc.close()
    return out


def render_pdf_streaming(pdf_bytes: bytes):
    """Стриминговый рендер: ProcessPoolExecutor(RENDER_WORKERS), yield (idx, png) по мере готовности.

    Архитектура:
    1. fitz: n_pages (pdfinfo-замена)
    2. Разбивка на RENDER_WORKERS чанков
    3. ProcessPoolExecutor(RENDER_WORKERS): каждый процесс -> _render_chunk_worker
       (отдельный fitz-документ, GIL не мешает)
    4. Как только процесс готов -> читаем его PNG и yield-им (потребитель уже
       может отправлять в vLLM, пока остальные процессы ещё рендерятся)

    Yield: (page_idx_1based, png_bytes) в порядке ГОТОВНОСТИ чанков (не строго
    по порядку страниц — порядок восстановит consumer через idx).
    """
    t0 = time.time()
    n_pages = _pdf_page_count(pdf_bytes)
    if n_pages == 0:
        raise RuntimeError("PDF has 0 pages")

    # Разбивка на чанки
    K = min(config.RENDER_WORKERS, n_pages)
    chunk_size = (n_pages + K - 1) // K  # округление вверх
    ranges = [
        (i * chunk_size + 1, min((i + 1) * chunk_size, n_pages)) for i in range(K)
    ]
    # Убрать пустые (если K > n_pages)
    ranges = [(a, b) for a, b in ranges if a <= b]

    log.info(
        "RENDER START  pages=%d  chunks=%d  dpi=%d  workers=%d (ProcessPool)",
        n_pages, len(ranges), config.PDF_DPI, K,
    )

    t_wait_start = time.time()
    config.cpu_semaphore.acquire()
    t_waited = time.time() - t_wait_start
    if t_waited > 1.0:
        log.info("RENDER WAIT  waited=%.2fs (CPU busy)", t_waited)

    done_chunks = 0
    try:
        with ProcessPoolExecutor(max_workers=K, mp_context=None) as ex:
            futs = {
                ex.submit(_render_chunk_worker, (pdf_bytes, a, b)): (i + 1, a, b)
                for i, (a, b) in enumerate(ranges)
            }
            for fut in as_completed(futs):
                chunk_idx, first, last = futs[fut]
                t_chunk = time.time()
                # fut.result() — список (page_idx, png_bytes) из воркера
                pages = fut.result()  # propagate exception
                done_chunks += 1
                for p, png in pages:
                    yield (p, png)
                log.info(
                    "RENDER chunk %d  pages %d-%d  %d pages  chunk_time=%.2fs",
                    chunk_idx, first, last, len(pages), time.time() - t_chunk,
                )
    finally:
        config.cpu_semaphore.release()

    t_render_wall = time.time() - t0
    log.info(
        "RENDER DONE  pages=%d  chunks=%d  wall=%.2fs  dpi=%d",
        n_pages, done_chunks, t_render_wall, config.PDF_DPI,
    )