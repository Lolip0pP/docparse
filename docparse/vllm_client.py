"""HTTP-клиенты: vLLM/LiteLLM (Nemotron) и LiteLLM (Qwen fallback) + health/metrics.

VLLM_BASE_URL может указывать на:
  * vLLM напрямую (http://host.docker.internal:8000) — /metrics отдаёт vllm:num_preemptions_total
  * LiteLLM-прокси (https://litellm.ai.nestle.ru) — /metrics недоступен, vllm_preemptions() -> None

Оба бэкенда принимают OpenAI-совместимый /v1/chat/completions. skip_special_tokens=False
пробрасывается в оба (проверено curl'ом: LiteLLM не съедает формат-токены
<x_><y_><class_>, postprocess_document работает).
"""
from __future__ import annotations

import json
import re
import time
import urllib.request

from . import config
from .prompts import TASK_PROMPT, FALLBACK_PROMPT


def vllm_chat(data_url: str, task_prompt: str) -> tuple:
    """Возвращает (resp_dict | None, elapsed_s, finish_reason).

    Протокол соответствует документированному (model card / README /
    inference.py): text -> image порядок в content, top_k=1,
    repetition_penalty=1.1, temperature=0, max_tokens, и ЯВНЫЙ
    skip_special_tokens=False (дефолт vLLM True съедает спец-токены
    <x_><y_><class_>, которые нужны постпроцессингу). LiteLLM пробрасывает
    skip_special_tokens=False в vLLM (проверено curl'ом).

    Если network/timeout/HTTP-ошибка -> (None, elapsed, "error").
    finish_reason == "length" означает обрезанную генерацию (fallback на Qwen).
    """
    body = {
        "model": config.VLLM_MODEL,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": task_prompt},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
        "temperature": config.TEMPERATURE,
        "top_k": 1,
        "repetition_penalty": 1.1,
        "max_tokens": config.MAX_TOKENS,
        "skip_special_tokens": False,
    }
    req = urllib.request.Request(
        f"{config.VLLM_BASE_URL}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.VLLM_API_KEY}",
        },
        method="POST",
    )
    t0 = time.time()
    try:
        resp = urllib.request.urlopen(req, timeout=config.VLLM_TIMEOUT)
        try:
            raw = resp.read()
        finally:
            resp.close()
        d = json.loads(raw.decode())
        choice = d["choices"][0]
        fr = choice.get("finish_reason")
        return d, time.time() - t0, fr
    except Exception:
        return None, time.time() - t0, "error"


def qwen_chat(data_url: str):
    """Fallback: страница -> Qwen (LiteLLM). Возвращает (content, usage) или None.

    Любой except (network, 5xx, timeout) -> None. Не трогаем основную ветку.
    """
    if not config.FALLBACK_API_KEY:
        return None
    body = {
        "model": config.FALLBACK_MODEL,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_url}},
                    {"type": "text", "text": FALLBACK_PROMPT},
                ],
            }
        ],
        "temperature": 0,
        "max_tokens": config.FALLBACK_MAX_TOKENS,
        # Qwen3.8 — reasoning-модель: без этого весь ответ уходит в reasoning
        # (content=null) и fallback молча отключается. vLLM >= 0.7 поддерживает
        # chat_template_kwargs; у старых серверов поле будет просто проигнорировано.
        "chat_template_kwargs": {"enable_thinking": False},
    }
    try:
        req = urllib.request.Request(
            f"{config.FALLBACK_BASE_URL}/v1/chat/completions",
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {config.FALLBACK_API_KEY}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=config.FALLBACK_TIMEOUT) as resp:
            d = json.loads(resp.read().decode())
        content = d["choices"][0]["message"]["content"]
        usage = d.get("usage", {})
        return content, usage
    except Exception:
        return None


def vllm_generate(data_url: str, prompt: str) -> tuple:
    """Один vLLM-генер-вызов (stage-запрос для double/triple pass).

    Возвращает (raw_str, usage, finish_reason, elapsed). raw_str="" при ошибке.
    """
    resp, t, fr = vllm_chat(data_url, prompt)
    if resp is None or not resp.get("choices"):
        return "", {}, (fr or "error"), t
    content = resp["choices"][0]["message"].get("content") or ""
    return content, resp.get("usage", {}), fr, t


def _health_check() -> bool:
    """GET /v1/models с Authorization (LiteLLM требует Bearer; vLLM не против)."""
    try:
        req = urllib.request.Request(
            f"{config.VLLM_BASE_URL}/v1/models",
            headers={"Authorization": f"Bearer {config.VLLM_API_KEY}"},
        )
        urllib.request.urlopen(req, timeout=5).read()
        return True
    except Exception:
        return False


def vllm_preemptions() -> str | None:
    """vllm:num_preemptions_total из /metrics (строка) или None при ошибке.

    LiteLLM-прокси /metrics не отдаёт (это vLLM-метрика) -> всегда None.
    HINT "vLLM preemptions" в логах появится только при прямом vLLM.
    """
    try:
        metrics = (
            urllib.request.urlopen(
                urllib.request.Request(f"{config.VLLM_BASE_URL}/metrics"), timeout=5
            )
            .read()
            .decode()
        )
        m = re.search(r"vllm:num_preemptions_total\s+([0-9.]+)", metrics)
        return m.group(1) if m else None
    except Exception:
        return None
