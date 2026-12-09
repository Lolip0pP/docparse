"""Настройка логгеров docparse.

3 логгера (каждый в свой файл + stdout, кроме compression — только файл):
    log             — основной (docparse.log)
    excel_log       — Excel/CSV (docparse_excel.log, делят один лог)
    compression_log — полный трейл zlib-ratio (compression.log, future-аналитика:
                      можно прогнать через compression_check.py как CSV или grep'ить
                      по ratio/category; не заспамливает docparse.log)
"""
from __future__ import annotations

import logging

from . import config


def _make_logger(name: str, log_file: str, with_stdout: bool = True) -> logging.Logger:
    lg = logging.getLogger(name)
    lg.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.FileHandler(log_file)
    fh.setFormatter(fmt)
    lg.addHandler(fh)
    if with_stdout:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        lg.addHandler(sh)
    return lg


# --- Logger (docparse.log + stdout) ---
log = _make_logger("docparse", config.LOG_FILE)

# --- Excel/CSV logger (отдельный файл, не мешать docparse.log) ---
excel_log = _make_logger("docparse_excel", config.EXCEL_LOG_FILE)

# --- Compression logger (отдельный файл, без stdout) ---
compression_log = _make_logger("docparse_compression", config.LOG_COMPRESSION, with_stdout=False)
