"""Compression fallback: параллельный Qwen reparse страниц с высоким zlib-ratio.

Триггер 2 (compression fallback): zlib-ratio распарсенного текста >=
COMPRESSION_FALLBACK_THRESHOLD (повторяющийся контент: табличные сетки,
одинаковые строки, галлюцинированные повторы) → page_content заменяется на
ответ Qwen (LiteLLM) или на пометку "[NEEDS REPARSE: ...]", чтобы
RAG-индексатор мог отправить страницу на более умную модель.

Логи: отдельный файл LOG_COMPRESSION (compression_log) для всех страниц
(полный трейл для future-аналитики) + основной docparse.log для
fallback-событий.
"""
from __future__ import annotations

import base64
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import config
from .logging_setup import log
from .vllm_client import qwen_chat


def _make_result(idx: int, total: int, *, error=None, content=None,
                 t_enc=0.0, t_fallback=0.0,
                 prompt_tokens=0, completion_tokens=0) -> dict:
    """Формирует result-dict (формат как из _vllm_work, backend="qwen").

    Успех:  backend="qwen", finish_reason="stop", truncated=False, content=markdown.
    Ошибка: backend="nemotron", error=..., content=None.
    """
    if error is None:
        return {
            "idx": idx,
            "total": total,
            "backend": "qwen",
            "finish_reason": "stop",
            "truncated": False,
            "t_enc": t_enc,
            "t_vllm": 0.0,
            "t_wait": 0.0,
            "t_fallback": t_fallback,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "content": content,
        }
    return {
        "idx": idx,
        "total": total,
        "backend": "nemotron",
        "error": error,
        "t_enc": t_enc,
        "t_vllm": 0.0,
        "t_wait": 0.0,
        "t_fallback": t_fallback,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "content": None,
    }


def _compression_fallback_worker(png_bytes: bytes, page_idx: int, total: int) -> dict:
    """Одна страница → Qwen (LiteLLM). Используется в ThreadPoolExecutor.

    Возвращает result-dict (формат _make_result).
    """
    t0 = time.time()
    b64 = base64.b64encode(png_bytes).decode()
    data_url = f"data:image/png;base64,{b64}"
    t_enc = time.time() - t0
    fb = qwen_chat(data_url)
    t_fb = time.time() - t0
    if fb is None:
        return _make_result(page_idx, total, error="compression_fallback_fail",
                            t_enc=t_enc, t_fallback=t_fb)
    # Успех: Qwen ответил. ВАЖНО: return обязателен — без него воркер возвращает
    # None, и _run_compression_fallback падает с AttributeError на r.get("error"),
    # роняя весь /process в 500 (багфикс 2026-12-17: ROTEX 2_ROTEX Error 500).
    content, usage = fb
    return _make_result(
        page_idx, total,
        content=content,
        t_enc=t_enc, t_fallback=t_fb,
        prompt_tokens=usage.get("prompt_tokens", 0),
        completion_tokens=usage.get("completion_tokens", 0),
    )


def _run_compression_fallback(
    candidates: list, png_cache: dict, n_pages: int
) -> dict:
    """Параллельный Qwen reparse для страниц с ratio >= COMPRESSION_FALLBACK_THRESHOLD.

    candidates: list of (idx, ratio, category) — страницы, которые нужно
        пере-парсить (из pre-scan в out-цикле).
    png_cache: dict idx → png_bytes (уже заполнен при рендере / для image).
    n_pages: общее число страниц (для total в result-dict).

    Возвращает: dict idx → result-dict (формат _vllm_work).
        Успех: backend="qwen", content=markdown.
        Ошибка: backend="nemotron", error="compression_fallback_fail", content=None.

    ThreadPoolExecutor с COMPRESSION_FB_WORKERS воркерами (def 4).
    Если нет кандидатов — возвращает пустой dict (не создаёт пул).
    """
    if not candidates:
        return {}
    results: dict = {}
    workers = min(config.COMPRESSION_FB_WORKERS, len(candidates))
    log.info(
        "COMPRESSION FB START  candidates=%d  workers=%d  threshold=%.1f  model=%s",
        len(candidates), workers, config.COMPRESSION_FALLBACK_THRESHOLD,
        config.FALLBACK_MODEL,
    )
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="compfb") as ex:
        futs = {}
        for idx, ratio, cat in candidates:
            png = png_cache.get(idx)
            if png is None:
                # PNG нет в кэше — сразу fail (не отправлять в пул)
                results[idx] = _make_result(idx, n_pages, error="compression_fallback_no_png")
                log.warning(
                    "PAGE %d/%d  COMPRESSION FB SKIP  ratio=%.2f  cat=%s  "
                    "no PNG in cache", idx, n_pages, ratio, cat,
                )
                continue
            fut = ex.submit(_compression_fallback_worker, png, idx, n_pages)
            futs[fut] = (idx, ratio, cat)
        for fut in as_completed(futs):
            idx, ratio, cat = futs[fut]
            try:
                r = fut.result()
            except Exception as e:
                r = _make_result(
                    idx, n_pages,
                    error=f"compression_fallback_exc: {type(e).__name__}: {e}",
                )
            if r is None:
                # Defense-in-depth: воркер вернул None (баг воркера) — не ронять
                # весь /process в 500, а отдать честную ошибку страницы
                # (pipeline превратит её в [NEEDS REPARSE]).
                r = _make_result(idx, n_pages, error="compression_fallback_worker_none")
            results[idx] = r
            if r.get("error"):
                log.warning(
                    "PAGE %d/%d  COMPRESSION FB FAIL  ratio=%.2f  cat=%s  "
                    "err=%s  t_fb=%.1fs",
                    idx, n_pages, ratio, cat, r["error"], r.get("t_fallback", 0),
                )
            else:
                log.info(
                    "PAGE %d/%d  COMPRESSION FB OK  ratio=%.2f  cat=%s  "
                    "backend=nemotron->qwen  t_fb=%.1fs  compl_tok=%d",
                    idx, n_pages, ratio, cat, r.get("t_fallback", 0),
                    r.get("completion_tokens", 0),
                )
    elapsed = time.time() - t0
    n_ok = sum(1 for r in results.values() if not r.get("error"))
    log.info(
        "COMPRESSION FB DONE  candidates=%d  ok=%d  fail=%d  wall=%.1fs  workers=%d",
        len(candidates), n_ok, len(candidates) - n_ok, elapsed, workers,
    )
    return results
