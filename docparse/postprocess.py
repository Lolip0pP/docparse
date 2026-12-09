"""Официальный постпроцессинг (nemotron_parse из репо модели).

raw-ответ Nemotron (с <x_><y_><class_>-токенами) -> postprocess_document:
  markdown (таблицы HTML->md, chart-caption association, value/percent split)
  blocks  (class, bbox, text) -> metadata
Double/triple pass: по bbox Table/Chart-блоков первого прохода режем страницу
и делаем второй (double) или детекционный (triple) проход; результат кропа
чинит/дополняет страницу через официальный merge_crops (inference.py).
"""
from __future__ import annotations

import base64
import re
import threading
from io import BytesIO
from types import SimpleNamespace

from . import config
from .logging_setup import log
from .vllm_client import vllm_generate

_np_mod = None
_np_lock = threading.Lock()


def _get_np():
    """Ленивый импорт nemotron_parse (тяжёлый: bs4/PIL/engine). None, если POSTPROCESS=0."""
    global _np_mod
    if not config.POSTPROCESS_ENABLED:
        return None
    if _np_mod is None:
        with _np_lock:
            if _np_mod is None:
                import nemotron_parse as _mod  # (sys.path подставлен в config)

                _np_mod = _mod
    return _np_mod


def _crop_png(png_bytes: bytes, norm_bbox) -> bytes:
    """Режет страницу (PNG) по bbox в content-нормализованных координатах
    (x по ширине, y по высоте) — аналог crop_bbox_pixels из inference.py."""
    from PIL import Image

    with Image.open(BytesIO(png_bytes)) as img:
        w, h = img.size
        x1, y1, x2, y2 = (float(v) for v in norm_bbox)
        px = (
            max(0, min(w, int(x1 * w))),
            max(0, min(h, int(y1 * h))),
            max(0, min(w, int(x2 * w))),
            max(0, min(h, int(y2 * h))),
        )
        crop = img.convert("RGB").crop(px)
        out = BytesIO()
        crop.save(out, format="PNG")
        return out.getvalue()


def _to_data_url(png_bytes: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png_bytes).decode()


def _refine_page(png_bytes: bytes, fullpage_raw: str, hints: list) -> tuple:
    """Double/triple pass по bbox Table/Chart из fullpage-прохода.

    Возвращает (final_raw, extra_requests, extra_compl_tokens). При любом
    сбое — (fullpage_raw, 0, 0) (degrade, не ошибка). Использует официальный
    merge_crops из nemotron_parse.inference (policy="alternatives").
    """
    np = _get_np()
    if np is None or config.POSTPROCESS_MODE == "single":
        return fullpage_raw, 0, 0
    from PIL import Image
    from nemotron_parse import inference as np_inf
    from nemotron_parse.postprocessing import clean_raw_output
    from nemotron_parse.engine import geometry as np_geometry

    # Размеры исходной страницы (для model->image bbox-нормализации).
    with Image.open(BytesIO(png_bytes)) as _img:
        img_w, img_h = _img.size
    page = np_geometry.PageImage("page", "page.png", "page.png", img_w, img_h)
    cleaned_full = clean_raw_output(fullpage_raw)
    args = SimpleNamespace(
        include_detector_labels="table,chart",
        detector_order="model",
        detector_score_min=0.0,
        max_elements_per_page=config.POSTPROCESS_MAX_REGIONS,
        model_coordinate_frame="content_normalized",
        canvas_width=1664.0,
        canvas_height=2048.0,
        pad_position="top-left",
    )

    def _regions(raw_text):
        try:
            return np_geometry.parse_model_detection_predictions(
                args,
                [page],
                [{"key": "page", "raw_out": clean_raw_output(raw_text)}],
            )[0]["detections"]
        except Exception:
            return []

    regions = _regions(cleaned_full)
    extra_requests, extra_compl = 0, 0

    def _gen_crop(png: bytes, prompt: str) -> dict:
        nonlocal extra_requests, extra_compl
        raw, usage, fr, _t = vllm_generate(_to_data_url(png), prompt)
        extra_requests += 1
        extra_compl += usage.get("completion_tokens", 0)
        if not raw.strip() or fr in ("length", "content_filter"):
            return {"error": fr or "empty"}
        return {"raw_out": raw, "finish_reason": fr, "usage": usage}

    crop_rows = []
    try:
        if config.POSTPROCESS_MODE == "triple":
            det_raw, det_usage, det_fr, _ = vllm_generate(
                _to_data_url(png_bytes), np_inf.DETECT_PROMPT
            )
            extra_requests += 1
            extra_compl += det_usage.get("completion_tokens", 0)
            if det_raw.strip() and det_fr not in ("length", "content_filter"):
                regions = _regions(det_raw)
        for i, region in enumerate(regions):
            try:
                b = tuple(region["bbox_norm"])
                if len(b) != 4:
                    continue
            except Exception:
                continue
            try:
                crop_png = _crop_png(png_bytes, b)
            except Exception:
                continue
            row = _gen_crop(crop_png, np_inf.PROMPT)
            row.update(
                {
                    "crop_id": f"page__{i:03d}",
                    "page_key": "page",
                    "detector_label": region.get("label"),
                    "detector_score": region.get("score"),
                    "detector_bbox_norm": b,
                    "crop_bbox_pixels": list(b),
                    "page_size": (img_w, img_h),
                }
            )
            crop_rows.append(row)
        if crop_rows:
            try:
                final_raw = np_inf.merge_crops(
                    cleaned_full, crop_rows, policy="alternatives"
                )
            except Exception as e:
                log.warning("REFINE MERGE FAIL: %r (using fullpage)", e)
                return fullpage_raw, extra_requests, extra_compl
            return final_raw, extra_requests, extra_compl
    except Exception as e:
        log.warning("REFINE FAIL (using fullpage): %r", e)
    return fullpage_raw, extra_requests, extra_compl


def postprocess_page(png_bytes: bytes, raw: str, hints: list) -> tuple:
    """Официальный postprocess: markdown -> page_content, blocks -> metadata.

    Возвращает (content, meta_extra). При POSTPROCESS=0 или ошибке —
    (raw, {}) + warning (не падает весь ответ).
    """
    np = _get_np()
    if np is None:
        return raw, {}
    try:
        refined_raw, extra_req, extra_tok = _refine_page(png_bytes, raw, hints)
        doc = np.postprocess_document(refined_raw, image_size=None)
        meta = {"blocks": doc.get("blocks", []), "pp_warnings": doc.get("warnings", [])}
        if extra_req:
            meta["pp_extra_requests"] = extra_req
            hints.append(
                f"postprocess {config.POSTPROCESS_MODE} pass: +{extra_req} vLLM request(s), "
                f"+{extra_tok} completion tokens"
            )
        return doc.get("markdown", raw), meta
    except Exception as e:
        log.warning("POSTPROCESS FAIL (raw fallback): %r", e)
        return raw, {"postprocess_error": f"{type(e).__name__}: {e}"}


def clean_markdown(text: str) -> str:
    """Legacy regex-режим: вырезать <x_><y_><class_> из текста.

    Включается env CLEAN_MARKDOWN=1. Используется ТОЛЬКО для ветки Qwen-fallback
    (Qwen отвечает чистым markdown без формат-токенов — там postprocess_document
    неприменим); по умолчанию off (no-op).
    """
    if not config.CLEAN_MARKDOWN:
        return text
    text = re.sub(r"<x_[0-9.]+>", "", text)
    text = re.sub(r"<y_[0-9.]+>", "", text)
    text = re.sub(r"<class_[A-Za-z0-9_\-]+>", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()

