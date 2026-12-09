"""Подсчёт токенов через tiktoken (лениво, кэш в TIKTOKEN_CACHE_DIR)."""
from __future__ import annotations

import threading

from . import config

_tiktok_enc = None
_tiktok_lock = threading.Lock()


def _token_count(text: str) -> int:
    """Точный подсчёт токенов через tiktoken (o200k_base по умолчанию).

    Кэш BPE-файла ожидается в TIKTOKEN_CACHE_DIR (прогревается при деплое,
    см. DEPLOYMENT.md). При отсутствии кэша и офлайн-сети — ValueError.
    """
    global _tiktok_enc
    if _tiktok_enc is None:
        with _tiktok_lock:
            if _tiktok_enc is None:
                import tiktoken

                _tiktok_enc = tiktoken.get_encoding(config.TIKTOKEN_ENCODING)
    return len(_tiktok_enc.encode(text))
