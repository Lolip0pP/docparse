"""Конфигурация docparse: все env-переменные, семафоры и пулы.

Единая точка правды: чтобы понять, какой env влияет на поведение, достаточно
смотреть только этот файл. .env читается из каталога, где лежит
openwebui_docparse.py (родитель каталога docparse/).
"""
from __future__ import annotations
import os

# --- Внутренний CA Nestle: если /certs/root-ca.cer смонтирован — Python-SSL использует его.
# Должно быть ДО load_dotenv и любого HTTPS-запроса (ssl-контекст создаётся при первом urlopen).
if os.path.exists("/certs/root-ca.cer"):
    os.environ.setdefault("SSL_CERT_FILE", "/certs/root-ca.cer")

import sys
import threading
from concurrent.futures import ThreadPoolExecutor

from dotenv import load_dotenv

# --- Load .env (все env для сервиса в одном файле рядом со скриптом) ---
_ENV_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(_ENV_DIR, ".env"))


def _int(name: str, default: str) -> int:
    return int(os.environ.get(name, default))


def _float(name: str, default: str) -> float:
    return float(os.environ.get(name, default))


def _bool(name: str, default: str) -> bool:
    return os.environ.get(name, default) == "1"


# --- Официальный постпроцессинг модели (nemotron_parse из репо модели) ---
# postprocess_document / merge_crops / DETECT_PROMPT берутся из каталога модели.
# Зависимости (bs4, PIL) уже есть в venv. Путь подставляется ДО import
# (ленивый импорт в postprocess.py).
POSTPROCESS_DIR = os.environ.get("POSTPROCESS_DIR", "/data/models+data/Nemotron-3.5-Parse")
POSTPROCESS_ENABLED = _bool("POSTPROCESS", "1")
POSTPROCESS_MODE = os.environ.get("POSTPROCESS_MODE", "single")  # single|double|triple
POSTPROCESS_MAX_REGIONS = _int("POSTPROCESS_MAX_REGIONS", "80")
if POSTPROCESS_ENABLED:
    if POSTPROCESS_DIR not in sys.path:
        sys.path.insert(0, POSTPROCESS_DIR)

# --- Process-пул (event loop НЕ блокируется) ---
# Вся тяжёлая работа (pymupdf-рендер, urllib-вызовы vLLM/Qwen,
# process_excel, postprocess) исполняется в потоках этого пула, а async
# end-points делают `await loop.run_in_executor(...)`. Это даёт:
#  * параллельные документы не ждут друг друга;
#  * /health отвечает мгновенно во время парсинга;
#  * vllm_semaphore(VLLM_GLOBAL_LIMIT) реально видит до DOC_WORKERS*MAX_WORKERS
#    vLLM-запросов в полёте (vLLM --max-num-seqs 64 это пропустит).
DOC_WORKERS = _int("DOC_WORKERS", "4")
doc_pool = ThreadPoolExecutor(max_workers=DOC_WORKERS, thread_name_prefix="doc")

# --- Config (env) ---
VLLM_BASE_URL = os.environ.get("VLLM_BASE_URL", "http://127.0.0.1:8000")
VLLM_API_KEY = os.environ.get("VLLM_API_KEY", "EMPTY")
VLLM_MODEL = os.environ.get("VLLM_MODEL", "nemotron-parse")
PDF_DPI = _int("PDF_DPI", "200")
# MAX_PAGES: обычный лимит страниц PDF. Превышение -> 413-ошибка
# (truncate по страницам убран: файл либо грузится целиком, либо ошибка;
# разрешение обычный/elevated — docparse/limits.py).
MAX_PAGES = _int("MAX_PAGES", "250")
MAX_WORKERS = _int("MAX_WORKERS", "4")
# Глобальный лимит параллельных vLLM-запросов на ВЕСЬ процесс (все документы
# вместе). Так как каждый документ исполняется в своём потоке из doc_pool
# (DOC_WORKERS), в полёте к vLLM может быть до DOC_WORKERS * MAX_WORKERS
# запросов; семафор ограничивает это число VLLM_GLOBAL_LIMIT. Остальные ждут в
# очереди (semaphore blocking, не ошибка).
VLLM_GLOBAL_LIMIT = _int("VLLM_GLOBAL_LIMIT", "16")
vllm_semaphore = threading.Semaphore(VLLM_GLOBAL_LIMIT)
# RENDER_WORKERS: параллельных pymupdf-рендеров (чанков) для рендера PDF.
# 16 на 24-ядерном CPU: рендер идёт в 16 процессах (ProcessPoolExecutor),
# vLLM начинает работать через ~1-2 сек (после первого чанка), а не после
# всего рендера.
RENDER_WORKERS = _int("RENDER_WORKERS", "16")
RENDER_TIMEOUT = _int("RENDER_TIMEOUT", "3600")
VLLM_TIMEOUT = _float("VLLM_TIMEOUT", "300")
MAX_TOKENS = _int("MAX_TOKENS", "8744")
TEMPERATURE = _float("TEMPERATURE", "0")
# CLEAN_MARKDOWN=1 — legacy regex-режим (вырезать <x_><y_><class_> из текста).
# Используется ТОЛЬКО для ветки Qwen-fallback (Qwen отвечает чистым markdown
# без формат-токенов — там postprocess_document неприменим); по умолчанию off.
# Для Nemotron-ветки официальный postprocess_document включён (см. POSTPROCESS
# выше) и в CLEAN_MARKDOWN не нуждается.
CLEAN_MARKDOWN = _bool("CLEAN_MARKDOWN", "0")
LOG_FILE = os.environ.get("LOG_FILE", "/var/log/nemotron-parse/docparse.log")
# --- Excel/CSV слоты (env) ---
# Excel/CSV-ветка использует excel-parser / csv_parser (CPU-bound), отдельные
# слоты + свой семафор, чтобы не забивать CPU у PDF-рендера и не уходить в GPU.
# CSV и Excel делят один лог (EXCEL_LOG_FILE).
#
# ВАЖНО (багфикс 2026-12-08): раньше это был queue.Queue(maxsize) как
# "счётчик слотов": put(None, block=False) = занять, task_done() = освободить.
# Но item из deque НИКЕМ не читался (q.get() не вызывался), а queue.Full при
# put(block=False) определяется как qsize()+1 > maxsize — т.е. привязан к
# ФИЗИЧЕСКОМУ qsize(), а не к логическому unfinished_tasks. qsize() монотонно
# рос с каждым put, и после EXCEL_QUEUE_SIZE успешных запросов очередь была
# "вечно" Full -> 503 на все Excel/CSV до рестарта процесса.
# threading.BoundedSemaphore не имеет этой проблемы: acquire()/release()
# управляют одним счётчиком, без deque и без побочных эффектов.
EXCEL_WORKERS = _int("EXCEL_WORKERS", "8")
EXCEL_QUEUE_SIZE = _int("EXCEL_QUEUE_SIZE", "8")
CPU_TOTAL_LIMIT = _int("CPU_TOTAL_LIMIT", "20")
EXCEL_MAX_FILE_MB = _int("EXCEL_MAX_FILE_MB", "100")
EXCEL_MAX_CELLS_PER_SHEET = _int("EXCEL_MAX_CELLS_PER_SHEET", "2000000")
EXCEL_MAX_CHUNK_TOKENS = _int("EXCEL_MAX_CHUNK_TOKENS", "2000")
# Суммарный потолок токенов на документ (все чанки вместе).
# Результат парсинга, превышающий этот лимит, обрезается по чанкам:
# отдаются первые чанки, укладывающиеся в бюджет, + пометка truncated=true
# в metadata последнего переданного чанка. Аналог PDF MAX_PAGES=250.
# 150000 = бюджет на чанки документа. Запас 90K до лимита контекста Qwen
# (240K) на system-prompt + user-query + метаданные OpenWebUI.
# Если модели с большим контекстом — поднять через env EXCEL_MAX_TOTAL_TOKENS.
EXCEL_MAX_TOTAL_TOKENS = _int("EXCEL_MAX_TOTAL_TOKENS", "150000")
TIKTOKEN_ENCODING = os.environ.get("TIKTOKEN_ENCODING", "o200k_base")
EXCEL_LOG_FILE = os.environ.get(
    "EXCEL_LOG_FILE", "/var/log/nemotron-parse/docparse_excel.log"
)
# --- CSV config (env) ---
CSV_MAX_FILE_MB = _int("CSV_MAX_FILE_MB", "50")
CSV_MAX_ROWS = _int("CSV_MAX_ROWS", "50000")
CSV_MAX_CHUNK_TOKENS = _int("CSV_MAX_CHUNK_TOKENS", "2000")
# --- TEXT (TXT) config (env) ---
# TXT-ветка: прямой decode (chardet) -> page_content. Без чанков
# (full context mode в OpenWebUI).
TXT_MAX_FILE_MB = _int("TXT_MAX_FILE_MB", "10")
# Глобальный CPU-семафор: берут PDF-рендер (pymupdf), Excel/CSV-парсинг.
# vLLM (GPU) НЕ трогает этот семафор.
cpu_semaphore = threading.Semaphore(CPU_TOTAL_LIMIT)
# Слоты Excel/CSV: BoundedSemaphore как СЧЁТЧИК параллельных документов.
# acquire(blocking=False) = занять слот (False -> 503), release() = освободить.
# (Замена queue.Queue(maxsize) — см. комментарий выше, багфикс 2026-12-08.)
excel_slots = threading.BoundedSemaphore(EXCEL_QUEUE_SIZE)
# HINT-пороги (только логирование, НЕ fallback-эвристика):
SLOW_PAGE_S = _float("SLOW_PAGE_S", "7")
RENDER_S = _float("RENDER_S", "3")

# --- Fallback (Qwen via LiteLLM, PDF-ветка) ---
# Триггер 1: vLLM-ответ с finish_reason == "length" (генерация упирается в
# max_tokens — страница не успела "закрыться", выход обрезан) → берём ответ
# Qwen (LiteLLM) вместо Nemotron. Qwen недоступен → Nemotron (как есть).
# SLOW_PAGE_S больше не является fallback-эвристикой — только HINT-порог в логах.
FALLBACK_ENABLED = _bool("FALLBACK_ENABLED", "1")
FALLBACK_BASE_URL = os.environ.get("FALLBACK_BASE_URL", "https://litellm.ai.nestle.ru")
FALLBACK_API_KEY = os.environ.get("FALLBACK_API_KEY", "")
FALLBACK_MODEL = os.environ.get("FALLBACK_MODEL", "NESTLE/Qwen3.6-35b-a3B-fp8")
FALLBACK_TIMEOUT = _float("FALLBACK_TIMEOUT", "120")
# Compression fallback: порог ratio, выше которого страница пере-парсится
# через Qwen (LiteLLM) — параллельно, COMPRESSION_FB_WORKERS воркеров.
# Qwen недоступен / нет PNG в кэше → degrade: "[NEEDS REPARSE: ...]" в content.
COMPRESSION_FALLBACK_ENABLED = _bool("COMPRESSION_FALLBACK_ENABLED", "1")
COMPRESSION_FALLBACK_THRESHOLD = _float("COMPRESSION_FALLBACK_THRESHOLD", "6.0")
COMPRESSION_FB_WORKERS = _int("COMPRESSION_FB_WORKERS", "4")
LOG_COMPRESSION = os.environ.get(
    "LOG_COMPRESSION", "/var/log/nemotron-parse/compression.log"
)
FALLBACK_MAX_TOKENS = _int("FALLBACK_MAX_TOKENS", "8192")

