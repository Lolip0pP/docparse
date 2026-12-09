#!/usr/bin/env python3
"""РЕПРОДУКТОР: excel queue full 503 в проде (2026-12-07 14:36 -> 12-08 07:33).

ВЫЯВЛЕННАЯ ПРИЧИНА (100% воспроизведено в тестовой среде):

  docparse/config.py:119   excel_queue = queue.Queue(maxsize=EXCEL_QUEUE_SIZE)
  docparse/branches.py:67  config.excel_queue.put(None, block=False)   # занять слот
  docparse/branches.py:154 config.excel_queue.task_done()              # освободить

  Конструкция "Queue(maxsize) как счётчик слотов" сломана: put() кладёт item
  во ВНУТРЕННИЙ deque очереди, task_done() уменьшает unfinished_tasks, но
  НЕ удаляет item из deque (для этого нужен q.get(), которого branches.py
  НИКОГДА не вызывает). А queue.Full при put(block=False) определяется
  std-lib как  queue.qsize() + 1 > maxsize  (queue.py, метод put) — т.е.
  Full привязан к ФИЗИЧЕСКОМУ qsize(), а не к логическому unfinished_tasks.
  qsize() монотонно РАСТЁТ с каждым успешным put.

  СЛЕДСТВИЕ: после ровно EXCEL_QUEUE_SIZE=8 УСПЕШНЫХ Excel/CSV-запросов
  (каждый: put -> parse -> task_done, unfinished=0) очередь ФИЗИЧЕСКИ
  заполнена (qsize=8=maxsize), и КАЖДЫЙ следующий запрос получает
  queue.Full -> 503 "excel queue full", Навсегда (до рестарта процесса).

  Это ТОЧНО объясняет лог:
    12-07 14:36:25 EXCEL DONE  (Vendors FNS)   <- 8-й успешный с рестарта
    12-07 15:08:15 EXCEL QUEUE FULL (7.4MB)    <- первый 503
    12-08 07:33:18 EXCEL QUEUE FULL (...)      <- 503 идёт 16 часов
  TXT-ветка (process_text) не использует excel_queue — TXT прошёл в 14:52.
  CSV использует ту же очередь (branches.py:180) — CSV QUEUE FULL тоже.
  "Некоторое время работало нормально" = первые 8 Excel/CSV после каждого
  restart контейнера; дальше — 503 на всё до следующего рестарта.

ЗАПУСК:  python3 tests_office/test_excel_queue_leak.py
РЕЗУЛЬТАТ: exit 0 = баг воспроизведён (8x200 + 4x503), exit 1 = иначе.
"""
from __future__ import annotations

import os
import sys
import time

os.environ.update({
    "LOG_FILE": "/tmp/repro_logs/docparse.log",
    "EXCEL_LOG_FILE": "/tmp/repro_logs/docparse_excel.log",
    "LOG_COMPRESSION": "/tmp/repro_logs/compression.log",
    "TIKTOKEN_CACHE_DIR": "/tmp/tiktok",
    "TIKTOKEN_ENCODING": "o200k_base",
    "EXCEL_QUEUE_SIZE": "8",
    "CPU_TOTAL_LIMIT": "20",
    "EXCEL_MAX_FILE_MB": "100",
    "POSTPROCESS": "0",
})

STUB_DIR = os.environ.get("STUB_DIR", "/tmp/stubs")
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, STUB_DIR)   # stub excel_parser ПЕРЕД реальным
sys.path.insert(0, REPO)

import excel_parser as stub_mod  # noqa: E402
from docparse import config  # noqa: E402
from docparse.branches import run_document_pipeline  # noqa: E402


def run_one_excel(filename, size_mb=0.05):
    """Excel-запрос через process_excel (ровно как в /process)."""
    raw = b"x" * int(size_mb * 1024 * 1024)
    ct = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return run_document_pipeline(raw, ct, "excel", filename)


def main():
    # Поддержка обоих вариантов: старый баг (queue.Queue) и фикс (BoundedSemaphore).
    # --expect-bug:  ожидаем 8x200 + 4x503 (баг воспроизведён, exit 0)
    # --expect-fix:  ожидаем 12x200 (фикс работает, exit 0)
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--expect-bug", action="store_true",
                    help="ожидаем баг (8x200 + 4x503) — для проверки репродуктора ДО фикса")
    ap.add_argument("--expect-fix", action="store_true",
                    help="ожидаем фикс (12x200) — для проверки ПОСЛЕ фикса (по умолчанию)")
    args = ap.parse_args()

    have_old_queue = hasattr(config, "excel_queue")
    have_new_slots = hasattr(config, "excel_slots")
    print("=" * 72)
    print("ТЕСТ: excel queue/slots 503")
    print(f"EXCEL_QUEUE_SIZE={config.EXCEL_QUEUE_SIZE}")
    print(f"config.excel_queue (старый баг) = {have_old_queue}")
    print(f"config.excel_slots (фикс)       = {have_new_slots}")
    print("Имитируем 12 последовательных Excel-запросов (каждый ~0.1s).")
    print("=" * 72, flush=True)

    statuses = []
    for i in range(12):
        stub_mod.BEHAVIOUR[f"base{i}.xlsx"] = {"hang": 0.1}
        r = run_one_excel(f"base{i}.xlsx")
        statuses.append(r["status"])
        mark = "" if r["status"] == 200 else "  <-- 503"
        print(f"  base{i}: status={r['status']}{mark}", flush=True)

    all200 = all(s == 200 for s in statuses)
    bug_pattern = (all(s == 200 for s in statuses[:8])
                   and all(s == 503 for s in statuses[8:]))

    print("\n" + "=" * 72)
    if args.expect_bug:
        ok = bug_pattern and have_old_queue
        print(f"РЕЗУЛЬТАТ: bug_pattern={bug_pattern} old_queue={have_old_queue}")
        print("БАГ ВОСПРОИЗВЕДЁН: 8x200 + 4x503 (старая конструкция queue.Queue)"
              if ok else "БАГ НЕ ВОСПРОИЗВЕДЁН")
        return 0 if ok else 1

    # по умолчанию: expect-fix
    ok = all200 and have_new_slots and not have_old_queue
    print(f"РЕЗУЛЬТАТ: all200={all200} new_slots={have_new_slots} "
          f"old_queue_gone={not have_old_queue}")
    if ok:
        print("ФИКС ПОДТВЕРЖДЁН: 12x200 (BoundedSemaphore, без бага queue.Queue)")
        return 0
    print("ФИКС НЕ ПОДТВЕРЖДЁН")
    return 1


if __name__ == "__main__":
    _rc = main()
    sys.stdout.flush()
    os._exit(_rc)  # doc_pool (non-daemon) держит живые потоки
