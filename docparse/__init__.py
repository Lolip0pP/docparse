"""Пакет docparse: логика сервиса Open WebUI Document Loader -> Nemotron-3.5-Parse.

Без системных утилит: PDF-рендер на PyMuPDF (fitz), не на poppler-utils.
Office-ветка (DOCX/PPTX) — чистый Python (zipfile + xml.etree), без LibreOffice.
DOC/PPT (бинарный OLE2) НЕ поддерживается — 415 с ясным сообщением.

Структура:
    config.py          — все env-константы, семафоры и пулы (одна точка правды)
    prompts.py         — TASK_PROMPT (Nemotron) и FALLBACK_PROMPT (Qwen)
    logging_setup.py   — 3 логгера: docparse / excel / compression
    progress.py        — TTY progress bar
    tokens.py          — подсчёт токенов (tiktoken, лениво)
    vllm_client.py     — HTTP-клиенты vLLM (Nemotron) и LiteLLM (Qwen)
    render.py          — PyMuPDF (fitz) + ProcessPoolExecutor (стриминговый рендер)
    postprocess.py     — официальный postprocess nemotron_parse (single/double/triple)
    compression.py     — compression fallback (zlib-ratio -> Qwen reparse)
    pipeline.py        — vLLM-конвейер и ЕДИНЫЙ PDF/image pipeline
    branches.py        — excel/csv-ветки + маршрутизация
    routing.py         — роутинг по расширению/MIME
    office.py          — DOCX/PPTX → markdown (zipfile + xml.etree, без LibreOffice)

Тяжёлая работа (PDF, image) исполняется в doc_pool (ThreadPoolExecutor из
config.py) — event loop FastAPI не блокируется.
"""
