"""Конвейер обработки: vLLM-воркеры и ЕДИНЫЙ PDF/image pipeline.

Состав:
  vllm_work            — одна страница → vLLM (Qwen fallback при finish_reason=length)
  process_page         — обёртка для одиночной страницы (image-ветка)
  stream_vllm          — конвейер MAX_WORKERS worker'ов (рендер и vLLM пересекаются)
  run_pdf_pipeline     — лимит размера → probe страниц → рендер → vLLM → постпроцессинг (превышение лимитов — 413, truncate убран)
                         → compression fallback → chunks
  run_image_pipeline   — одна страница (image) + общий finalize
  _finalize_pages      — общий PHASE 1/2/3: postprocess, compression check,
                         параллельный Qwen reparse, сборка chunks с metadata
"""
from __future__ import annotations

import base64
import queue
import threading
import time

from . import config
from . import limits as limits_mod
from .compression import _run_compression_fallback
from .logging_setup import compression_log, log
from .postprocess import clean_markdown, postprocess_page
from .progress import _progress_done, _progress_reset, _progress_tick
from .prompts import TASK_PROMPT
from .render import _pdf_page_count, render_pdf_streaming
from .vllm_client import qwen_chat, vllm_chat, vllm_preemptions

import compression_check


def vllm_work(idx: int, total: int, png_bytes: bytes, is_pdf: bool = False) -> dict:
    """Один vLLM-вызов (вызывается в worker-потоке). Без логирования — логи пишет
    главный поток, чтобы строки PAGE не перемешивались.

    Fallback (PDF-ветка): если finish_reason == "length" (генерация упирается
    в max_tokens, выход обрезан; аналог network/timeout -> "error") — шлём
    страницу в Qwen (LiteLLM) и берём ответ Qwen. Qwen недоступен ->
    Nemotron-ответ (как есть), кроме случая network-error (тогда content
    пометки). Qwen-ответ — чистый markdown (clean_markdown на нём — no-op),
    postprocess_document к нему неприменим (нет формат-токенов).
    """
    t0 = time.time()
    b64 = base64.b64encode(png_bytes).decode()
    data_url = f"data:image/png;base64,{b64}"
    t_enc = time.time() - t0
    # Глобальный semaphore: ждёт, если уже VLLM_GLOBAL_LIMIT запросов в полёте.
    # Остальные потоки ждут в очереди (blocking, не ошибка).
    t_wait_start = time.time()
    config.vllm_semaphore.acquire()
    t_waited = time.time() - t_wait_start
    t_req = time.time()
    try:
        resp, t_vllm, fr = vllm_chat(data_url, TASK_PROMPT)
    finally:
        config.vllm_semaphore.release()

    # Fallback-триггер: обрезанная/неполная генерация (PDF-ветка).
    truncated = is_pdf and config.FALLBACK_ENABLED and (
        fr == "length" or resp is None or not resp.get("choices")
    )
    if truncated:
        fb = qwen_chat(data_url)
        if fb is not None:
            content, usage = fb
            _progress_tick(usage.get("completion_tokens", 0))
            return {
                "idx": idx,
                "total": total,
                "backend": "qwen",
                "finish_reason": fr if fr in ("length", "error") else "stop",
                "truncated": True,
                "t_enc": t_enc,
                "t_vllm": t_vllm,
                "t_wait": t_waited,
                "t_fallback": time.time() - t_req - t_vllm,
                "prompt_tokens": usage.get("prompt_tokens", 0),
                "completion_tokens": usage.get("completion_tokens", 0),
                "content": clean_markdown(content),
            }
        # Qwen недоступен.
        _progress_tick(0)
        if resp is not None:
            # Немotron отработал (finish_reason=length): честно берём его,
            # помечаем truncated, error-флаг НЕ ставим.
            content = resp["choices"][0]["message"]["content"]
            usage = resp.get("usage", {})
            return {
                "idx": idx,
                "total": total,
                "backend": "nemotron",
                "finish_reason": fr,
                "truncated": True,
                "t_enc": t_enc,
                "t_vllm": t_vllm,
                "t_wait": t_waited,
                "prompt_tokens": usage.get("prompt_tokens", 0),
                "completion_tokens": usage.get("completion_tokens", 0),
                "raw": content,  # postprocess применит главный поток
            }
        # network/timeout: vLLM-ответа нет вообще.
        return {
            "idx": idx,
            "total": total,
            "backend": "nemotron",
            "finish_reason": "error",
            "truncated": True,
            "t_enc": t_enc,
            "t_vllm": t_vllm,
            "t_wait": t_waited,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "content": (
                f"[nemotron unavailable ({fr or 'timeout'}); qwen fallback unavailable]"
            ),
        }

    # Полный ответ Nemotron (или не-PDF-ветка).
    content = resp["choices"][0]["message"]["content"]
    usage = resp.get("usage", {})
    compl_tok = usage.get("completion_tokens", 0)
    _progress_tick(compl_tok)  # Progress bar (только TTY)
    return {
        "idx": idx,
        "total": total,
        "backend": "nemotron",
        "finish_reason": fr,
        "truncated": False,
        "t_enc": t_enc,
        "t_vllm": t_vllm,
        "t_wait": t_waited,
        "prompt_tokens": usage.get("prompt_tokens", 0),
        "completion_tokens": compl_tok,
        "raw": content,  # postprocess (или raw) применит главный поток
    }


def process_page(idx: int, total: int, png_bytes: bytes) -> dict:
    """Одиночная страница (image-ветка): vLLM без fallback (is_pdf=False).

    Обёртка над vllm_work для PNG/JPEG-ветки: одна страница, один worker-вызов,
    без Qwen-fallback (fallback нужен только для PDF, где finish_reason=length
    может означать обрезанную страницу).
    """
    return vllm_work(idx, total, png_bytes, is_pdf=False)


def stream_vllm(
    q: "queue.Queue",
    n_pages: int,
    producer_done: threading.Event,
    timeout: float = None,
    is_pdf: bool = False,
    png_cache: dict = None,
) -> list:
    """Стриминговый конвейер: MAX_WORKERS worker'ов тянут (idx, png) из q по мере
    готовности рендера. Возвращает список results (в порядке ГОТОВНОСТИ, НЕ по idx).

    Рендер (producer, отдельный поток) кладёт в q по мере готовности чанков; workers
    уже отправляют в vLLM, пока остальные чанки ещё рендерятся. Рендер и vLLM
    пересекаются.

    is_pdf=True: fallback-триггер finish_reason=="length" -> Qwen.
    Для image-ветки is_pdf=False — без fallback (одна страница).

    png_cache: если задан (dict), worker кэширует (idx -> png_bytes) для
    postprocess (double/triple pass режут исходную страницу).

    Синхронизация (БЕЗ q.join() — он мог зависнуть при ошибке producer'а):
    - worker: q.get(timeout=0.1) — blocking, НЕ get_nowait (не выйдет на пустой q).
    - producer: в finally вызывает producer_done.set() (гарантирует, что все put()
      уже в q или producer упал).
    - main: producer_done.wait(timeout) → worker.join() (workers выйдут, увидев
      пустую q + producer_done.is_set()).
    - timeout: если producer_done не set за timeout секунд — считаем зависание,
      возвращаем то, что есть (worker'ы daemon, умрут с процессом).
    """
    results = []

    def _worker():
        while True:
            try:
                idx, png = q.get(timeout=0.1)
            except queue.Empty:
                if producer_done.is_set():
                    return
                continue  # producer ещё работает, ждём
            if png_cache is not None:
                png_cache[idx] = png
            try:
                results.append(vllm_work(idx, n_pages, png, is_pdf=is_pdf))
            except Exception as e:
                results.append(
                    {"idx": idx, "total": n_pages, "error": f"{type(e).__name__}: {e}"}
                )
            finally:
                q.task_done()

    workers = [
        threading.Thread(target=_worker, daemon=True) for _ in range(config.MAX_WORKERS)
    ]
    for w in workers:
        w.start()
    # Ждём producer_done (producer закончил — успех или ошибка).
    # timeout: если producer завис (например, pymupdf на очень большом PDF),
    # не ждём вечно — возвращаем то, что есть.
    if timeout is not None:
        if not producer_done.wait(timeout=timeout):
            log.error(
                "STREAM TIMEOUT: producer_done not set within %.0fs; "
                "returning %d/%d pages (render may still be running in background)",
                timeout,
                len(results),
                n_pages,
            )
            # Не ждём worker'ов (daemon, умрут с процессом). Возвращаем что есть.
            return results
    else:
        producer_done.wait()
    # producer закончил — даём worker'ам опустить остаток очереди и выйти.
    for w in workers:
        w.join()
    return results


def run_pdf_pipeline(pdf_bytes: bytes, source_name: str, elevated: bool = False) -> dict:
    """PDF-конвейер (прямая PDF-ветка).

    0. Лимит размера файла (до probe/рендера — превышение -> 413, сервер не грузится)
    1. fitz: число страниц (до старта конвейера); превышение лимита -> 413
       (truncate убран: файл либо грузится целиком, либо ошибка)
    2. Конвейер: producer (рендер, в отдельном потоке) + consumers (vLLM)
    3. Общие логи PAGE / HINTS / DONE + PHASE 1/2/3 (postprocess, compression)

    Возвращает {"status": int, "chunks": list|None, "hint": str|None}.
    """
    filename = source_name
    hints: list = []
    truncated = False
    n_total_pages = 0
    t_start = time.time()

    lim = limits_mod.get_limits("pdf", elevated)

    # 0. Лимит размера файла (elevated-флаг повышает лимит, limits.py).
    size_mb = len(pdf_bytes) / (1024 * 1024)
    if size_mb > lim["max_file_mb"]:
        msg = (
            f"file too large: {size_mb:.1f}MB > limit {lim['max_file_mb']}MB "
            f"(env PDF_MAX_FILE_MB" + ("; elevated" if elevated else "") + ")"
        )
        log.error("PDF LIMIT  file=%s  %s", filename, msg)
        return {
            "status": 413,
            "chunks": [{
                "page_content": f"[PDF PARSE ERROR] {msg}",
                "metadata": {"source": filename, "page": 0, "error": True,
                             "limit": "PDF_MAX_FILE_MB"},
            }],
            "hint": None,
        }

    # 1. fitz: число страниц (до старта конвейера). Превышение -> 413, не truncate.
    try:
        n_total = _pdf_page_count(pdf_bytes)
    except Exception as e:
        log.error("PDF PROBE FAIL: %r", e)
        return {"status": 500, "chunks": None, "hint": f"pdf probe failed: {e}"}
    if n_total > lim["max_pages"]:
        msg = (
            f"document too large: {n_total} pages > limit {lim['max_pages']} pages "
            f"(env MAX_PAGES" + ("; elevated" if elevated else "") + ")"
        )
        log.error("PDF LIMIT  file=%s  %s", filename, msg)
        return {
            "status": 413,
            "chunks": [{
                "page_content": f"[PDF PARSE ERROR] {msg}",
                "metadata": {"source": filename, "page": 0, "error": True,
                             "limit": "MAX_PAGES"},
            }],
            "hint": None,
        }
    n_pages = n_total

    # 2. Конвейер: producer (рендер, в отдельном потоке) + consumers (vLLM)
    q: "queue.Queue" = queue.Queue()
    render_error = []
    producer_done = threading.Event()
    # Timeout на весь конвейер: RENDER_TIMEOUT (рендер) + VLLM_TIMEOUT * n_pages
    # (vLLM на все страницы) + запас 60s. Если конвейер не завершится за это
    # время — возвращаем то, что есть (честная ошибка в лог, не зависание).
    stream_timeout = config.RENDER_TIMEOUT + config.VLLM_TIMEOUT * n_pages + 60

    def _producer():
        try:
            for idx, png in render_pdf_streaming(pdf_bytes):
                q.put((idx, png))
        except Exception as e:
            log.error("RENDER FAIL in producer: %r", e)
            render_error.append(e)
        finally:
            # producer_done.set() гарантирует, что все q.put() уже сделаны
            # (цикл for завершён) или producer упал. Workers выйдут, увидев
            # пустую q + producer_done.is_set().
            producer_done.set()

    prod = threading.Thread(target=_producer, daemon=True)
    t0 = time.time()
    png_cache: dict = {}
    _progress_reset(n_pages)  # Progress bar (только TTY)
    prod.start()  # producer стартует ПЕРВЫМ (кладёт в q)
    # stream_vllm: стартует workers, ждёт producer_done (с timeout)
    results = stream_vllm(
        q,
        n_pages,
        producer_done,
        timeout=stream_timeout,
        is_pdf=True,
        png_cache=png_cache,
    )
    _progress_done()  # Финальная строка (только TTY)
    prod.join()

    if render_error:
        log.error("RENDER FAIL: %r", render_error[0])
        return {
            "status": 500,
            "chunks": None,
            "hint": f"render failed: {render_error[0]}",
        }

    t_render = time.time() - t0  # wall: рендер + vLLM (пересекаются)
    # t_render_first: время до первой страницы (ориентир UX)
    # (не измеряем отдельно — видно в логах по RENDER START -> первый PAGE)

    # 3. Общие логи PAGE / HINTS / DONE + PHASE 1/2/3
    chunks = _finalize_pages(
        results, png_cache,
        filename=filename, n_pages=n_pages,
        t_start=t_start, t_render=t_render,
        hints=hints, truncated=truncated, n_total_pages=n_total_pages,
        is_pdf=True,
    )
    return {"status": 200, "chunks": chunks, "hint": None}


def run_image_pipeline(raw: bytes, filename: str, elevated: bool = False) -> dict:
    """Image-ветка: одна страница (png/jpeg/webp) через vLLM, без fallback.

    Лимит размера файла (IMAGE_MAX_FILE_MB; elevated повышает) -> 413 при
    превышении, до вызова vLLM.

    Возвращает {"status": 200, "chunks": list, "hint": None}.
    """
    t_start = time.time()
    lim = limits_mod.get_limits("image", elevated)
    size_mb = len(raw) / (1024 * 1024)
    if size_mb > lim["max_file_mb"]:
        msg = (
            f"file too large: {size_mb:.1f}MB > limit {lim['max_file_mb']}MB "
            f"(env IMAGE_MAX_FILE_MB" + ("; elevated" if elevated else "") + ")"
        )
        log.error("IMAGE LIMIT  file=%s  %s", filename, msg)
        return {
            "status": 413,
            "chunks": [{
                "page_content": f"[IMAGE PARSE ERROR] {msg}",
                "metadata": {"source": filename, "page": 0, "error": True,
                             "limit": "IMAGE_MAX_FILE_MB"},
            }],
            "hint": None,
        }
    pngs = [raw]
    png_cache = {1: raw}
    t_render = 0.0
    n_pages = 1
    t0 = time.time()
    _progress_reset(n_pages)  # Progress bar (только TTY)
    results = [process_page(1, 1, raw)]
    _progress_done()  # Финальная строка (только TTY)
    t_render = time.time() - t0

    chunks = _finalize_pages(
        results, png_cache,
        filename=filename, n_pages=n_pages,
        t_start=t_start, t_render=t_render,
        hints=[], truncated=False, n_total_pages=0,
        is_pdf=False,
    )
    return {"status": 200, "chunks": chunks, "hint": None}


def _finalize_pages(results, png_cache, *, filename, n_pages, t_start, t_render,
                    hints, truncated, n_total_pages, is_pdf) -> list:
    """Общий finalize: логи PAGE/HINTS/DONE + PHASE 1/2/3 (postprocess,
    compression check, параллельный Qwen reparse, сборка chunks).

    results: list of result-dict (формат vllm_work) в порядке ГОТОВНОСТИ.
    png_cache: dict idx -> png_bytes (для postprocess double/triple pass).
    Возвращает list of {page_content, metadata}.
    """
    t_vllm_sum, peak = 0.0, 0
    for r in results:
        if "error" in r:
            log.error("PAGE %d/%d FAILED: %s", r["idx"], n_pages, r["error"])
            hints.append(f"page {r['idx']} error: {r['error']}")
            continue
        t_vllm_sum += r["t_vllm"]
        wait_str = "  wait=%.1fs" % r["t_wait"] if r.get("t_wait", 0) > 0.5 else ""
        fr = r.get("finish_reason", "stop")
        fr_str = f"  finish={fr}" if fr != "stop" else ""
        log.info(
            "PAGE %d/%d  vllm=%.2fs  enc=%.3fs  prompt_tok=%d  compl_tok=%d  backend=%s%s%s",
            r["idx"],
            n_pages,
            r["t_vllm"],
            r["t_enc"],
            r["prompt_tokens"],
            r["completion_tokens"],
            r.get("backend", "nemotron"),
            fr_str,
            wait_str,
        )
        # HINT: медленный vLLM (только логирование)
        if r["t_vllm"] > config.SLOW_PAGE_S:
            hints.append(
                f"page {r['idx']} slow vllm={r['t_vllm']:.1f}s > {config.SLOW_PAGE_S:.0f}s -> big page/GPU contention; lower MAX_WORKERS or check vllm.log preemptions"
            )
        # HINT: fallback-триггер (finish_reason=length или error)
        if r.get("truncated"):
            if r.get("backend") == "qwen":
                hints.append(
                    f"page {r['idx']} finish_reason={fr} -> fallback to {config.FALLBACK_MODEL} ({r.get('t_fallback', 0):.1f}s)"
                )
            elif r.get("finish_reason") == "length":
                hints.append(
                    f"page {r['idx']} finish_reason=length -> nemotron truncated (qwen unavailable), kept nemotron output"
                )
            else:
                hints.append(
                    f"page {r['idx']} finish_reason={fr} -> vLLM unavailable (qwen fallback unavailable)"
                )
    # peak_parallel: грубая оценка = min(MAX_WORKERS, n_pages) (реальный peak не трекать
    # в stream-режиме, чтобы не усложнять; для HINT достаточно t_vllm_sum vs t_total)
    peak = min(config.MAX_WORKERS, n_pages)

    results.sort(key=lambda x: x.get("idx", 0))
    t_total = time.time() - t_start
    # HINT "render slow" — только для image (для PDF рендер пересекается с vLLM,
    # t_render = wall конвейера, не чистый рендер; чистый рендер виден в RENDER DONE)
    if is_pdf:
        # Для PDF: если t_vllm_sum >> t_total — стриминг работает (overlap).
        # Если t_total ≈ t_vllm_sum — стриминг не дал выигрыша (vLLM — буттлнек).
        if n_pages >= 2 and t_vllm_sum > 0:
            speedup = t_vllm_sum / t_total if t_total > 0 else 1
            if speedup < 1.15:
                hints.append(
                    f"streaming not helping (wall {t_total:.1f}s vs serial-vllm {t_vllm_sum:.1f}s, speedup {speedup:.1f}x) -> vLLM is bottleneck, render hides in vLLM; check vllm.log 'Running: N' / KV cache"
                )
    else:
        if t_render > config.RENDER_S:
            hints.append(
                f"render slow {t_render:.1f}s > {config.RENDER_S}s -> lower PDF_DPI (e.g. 150)"
            )
    # HINT "parallelism not helping" (для image с 1 страницей не срабатывает;
    # для PDF заменён на "streaming not helping" выше)
    if (
        not is_pdf
        and n_pages >= 2
        and t_vllm_sum > 0
        and t_total >= t_vllm_sum * 0.85
    ):
        speedup = t_vllm_sum / t_total if t_total > 0 else 1
        hints.append(
            f"parallelism not helping (wall {t_total:.1f}s vs serial {t_vllm_sum:.1f}s, speedup {speedup:.1f}x) -> vLLM serializing; check vllm.log 'Running: N' / KV cache; lower --max-num-seqs or raise --gpu-memory-utilization"
        )

    preemptions = vllm_preemptions()
    if preemptions and float(preemptions) > 0:
        hints.append(
            f"vLLM preemptions={preemptions} -> KV cache pressure; raise --gpu-memory-utilization or lower MAX_WORKERS"
        )

    if hints:
        log.info("HINTS:")
        for h in hints:
            log.info("  - %s", h)
    else:
        log.info("HINTS: none (all fast)")
    if is_pdf:
        # Для PDF: render=wall конвейера (рендер+vLLM пересекаются), vllm_sum=сумма
        # постранично. speedup = vllm_sum/total показывает выигрыш от стриминга.
        speedup = (
            f"  speedup={t_vllm_sum/t_total:.2f}x"
            if t_total > 0 and t_vllm_sum > 0
            else ""
        )
        log.info(
            "DONE  file=%s  pages=%d  total=%.2fs  pipeline_wall=%.2fs  vllm_sum=%.2fs  peak_parallel~%d%s",
            filename or "?",
            n_pages,
            t_total,
            t_render,
            t_vllm_sum,
            peak,
            speedup,
        )
    else:
        log.info(
            "DONE  file=%s  pages=%d  total=%.2fs  render=%.2fs  vllm_sum=%.2fs  peak_parallel=%d",
            filename or "?",
            n_pages,
            t_total,
            t_render,
            t_vllm_sum,
            peak,
        )

    out = []
    # Счётчики compression fallback (агрегирование в DONE)
    comp_fallback_pages = 0
    comp_suspicious_pages = 0
    comp_strong_pages = 0
    comp_fb_ok_pages = 0
    comp_fb_fail_pages = 0

    # ===== PHASE 1: postprocess + zlib-ratio pre-scan =====
    _phase1: list = []  # (r, content, meta, comp | None)
    candidates: list = []  # (idx, ratio, category)
    for r in results:
        if "error" in r:
            _phase1.append((r, None, None, None))
            continue
        if r.get("backend") == "nemotron" and "raw" in r:
            content, meta_extra = postprocess_page(
                png_cache.get(r["idx"], b""), r["raw"], hints
            )
        else:
            content, meta_extra = r["content"], {}
        meta = {
            "source": filename,
            "page": r["idx"],
            "backend": r.get("backend", "nemotron"),
            "finish_reason": r.get("finish_reason", "stop"),
            "vllm_seconds": round(r["t_vllm"], 2),
            "prompt_tokens": r["prompt_tokens"],
            "completion_tokens": r["completion_tokens"],
            **({"wait_seconds": round(r["t_wait"], 2)} if r.get("t_wait", 0) > 0.5 else {}),
            **meta_extra,
        }
        comp = None
        if r.get("backend") == "nemotron" and content:
            try:
                comp = compression_check.check_text(content)
                meta["compression_ratio"] = round(comp.ratio, 4)
                meta["compression_category"] = comp.category
                compression_log.info(
                    "COMP  file=%s  page=%d  ratio=%.4f  cat=%s  len=%d  raw=%dB  comp=%dB  backend=%s",
                    filename or "?", r["idx"], comp.ratio, comp.category,
                    comp.text_len, comp.raw_bytes, comp.compressed_bytes,
                    "nemotron",
                )
                if (
                    config.COMPRESSION_FALLBACK_ENABLED
                    and comp.ratio >= config.COMPRESSION_FALLBACK_THRESHOLD
                ):
                    candidates.append((r["idx"], comp.ratio, comp.category))
            except Exception as e:
                log.warning("COMPRESSION CHECK FAIL page=%d: %r", r["idx"], e)
        _phase1.append((r, content, meta, comp))

    # ===== PHASE 2: параллельный Qwen reparse =====
    comp_fb_results: dict = {}
    if candidates:
        comp_fb_results = _run_compression_fallback(candidates, png_cache, n_pages)

    # ===== PHASE 3: сборка out =====
    for r, content, meta, comp in _phase1:
        if meta is None:
            out.append(
                {
                    "page_content": f"[page {r['idx']} failed: {r['error']}]",
                    "metadata": {"source": filename, "page": r["idx"], "error": True},
                }
            )
            continue

        fb_r = comp_fb_results.get(r["idx"])
        if fb_r is not None:
            if fb_r.get("error") or fb_r.get("content") is None:
                meta["compression_fallback"] = True
                meta["compression_fallback_threshold"] = config.COMPRESSION_FALLBACK_THRESHOLD
                meta["compression_fallback_status"] = "fail"
                meta["backend_original"] = "nemotron"
                meta["finish_reason_original"] = r.get("finish_reason", "stop")
                content = (
                    f"[NEEDS REPARSE: compression_ratio={comp.ratio:.2f} >= "
                    f"{config.COMPRESSION_FALLBACK_THRESHOLD:g} "
                    f"(qwen unavailable: {fb_r.get('error', 'unknown')})]"
                )
                comp_fallback_pages += 1
                comp_fb_fail_pages += 1
                if comp.category == "strong":
                    comp_strong_pages += 1
                else:
                    comp_suspicious_pages += 1
                log.warning(
                    "PAGE %d/%d  COMPRESSION FB DEGRADE  ratio=%.2f  cat=%s  "
                    "err=%s  content=[NEEDS REPARSE]",
                    r["idx"], n_pages, comp.ratio, comp.category,
                    fb_r.get("error", "unknown"),
                )
            else:
                meta["compression_fallback"] = True
                meta["compression_fallback_threshold"] = config.COMPRESSION_FALLBACK_THRESHOLD
                meta["compression_fallback_status"] = "ok"
                meta["backend_original"] = "nemotron"
                meta["finish_reason_original"] = r.get("finish_reason", "stop")
                meta["backend"] = "qwen"
                meta["vllm_seconds"] = round(fb_r.get("t_fallback", 0), 2)
                meta["prompt_tokens"] = fb_r.get("prompt_tokens", 0)
                meta["completion_tokens"] = fb_r.get("completion_tokens", 0)
                content = fb_r["content"]
                try:
                    comp2 = compression_check.check_text(content)
                    meta["compression_ratio_qwen"] = round(comp2.ratio, 4)
                    meta["compression_category_qwen"] = comp2.category
                    compression_log.info(
                        "COMP  file=%s  page=%d  ratio=%.4f  cat=%s  len=%d  raw=%dB  comp=%dB  backend=qwen(reparse)",
                        filename or "?", r["idx"], comp2.ratio, comp2.category,
                        comp2.text_len, comp2.raw_bytes, comp2.compressed_bytes,
                    )
                except Exception:
                    pass
                comp_fallback_pages += 1
                comp_fb_ok_pages += 1
                if comp.category == "strong":
                    comp_strong_pages += 1
                else:
                    comp_suspicious_pages += 1

        elif comp is not None and comp.category in ("suspicious", "strong"):
            if comp.category == "strong":
                comp_strong_pages += 1
            else:
                comp_suspicious_pages += 1
            log.info(
                "PAGE %d/%d  COMPRESSION WARN  ratio=%.2f  cat=%s  "
                "(below fallback threshold %.1f; no action)",
                r["idx"], n_pages, comp.ratio, comp.category,
                config.COMPRESSION_FALLBACK_THRESHOLD,
            )

        if r.get("truncated"):
            meta["gen_truncated"] = True
        if truncated:
            meta["truncated"] = True
            meta["total_pages"] = n_total_pages
        out.append({"page_content": content, "metadata": meta})

    # ===== Compression summary =====
    if comp_fallback_pages or comp_suspicious_pages or comp_strong_pages:
        log.info(
            "COMPRESSION SUMMARY  file=%s  pages=%d  fallback=%d  "
            "ok=%d  fail=%d  suspicious=%d  strong=%d  threshold=%.1f  workers=%d",
            filename or "?", n_pages, comp_fallback_pages,
            comp_fb_ok_pages, comp_fb_fail_pages,
            comp_suspicious_pages, comp_strong_pages,
            config.COMPRESSION_FALLBACK_THRESHOLD,
            min(config.COMPRESSION_FB_WORKERS, max(len(candidates), 1)),
        )
        compression_log.info(
            "SUMMARY  file=%s  pages=%d  fallback=%d  ok=%d  fail=%d  "
            "suspicious=%d  strong=%d  threshold=%.1f  enabled=%s  workers=%d",
            filename or "?", n_pages, comp_fallback_pages,
            comp_fb_ok_pages, comp_fb_fail_pages,
            comp_suspicious_pages, comp_strong_pages,
            config.COMPRESSION_FALLBACK_THRESHOLD, config.COMPRESSION_FALLBACK_ENABLED,
            min(config.COMPRESSION_FB_WORKERS, max(len(candidates), 1)),
        )
    return out
