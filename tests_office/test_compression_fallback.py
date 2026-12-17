#!/usr/bin/env python3
"""Regression: compression fallback (Qwen reparse) не должен ронять /process.

Баг 2026-12-17: _compression_fallback_worker не возвращал result при успешном
ответе Qwen -> fut.result() == None -> AttributeError в _run_compression_fallback
-> весь /process отдавал 500 (кейс: 2_ROTEX, candidates=1, Qwen ответил OK).

Запуск (локально, venv с зависимостями): python3 tests_office/test_compression_fallback.py
"""
import os
import sys

# Логи в /tmp (config читает env при импорте) — чтобы тест не писал в /var/log
os.environ.setdefault("LOG_FILE", "/tmp/docparse_test.log")
os.environ.setdefault("LOG_COMPRESSION", "/tmp/docparse_test_compression.log")
os.environ.setdefault("EXCEL_LOG_FILE", "/tmp/docparse_test_excel.log")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from docparse import compression as comp_mod

PNG = b"\x89PNG-fake-bytes"  # содержимое не важно — qwen_chat замокан


def test_qwen_success_no_500():
    """Qwen ответил OK -> result backend=qwen, _run_compression_fallback НЕ падает."""
    calls = []

    def fake_qwen_chat(data_url):
        calls.append(data_url)
        return "Mock qwen markdown", {"prompt_tokens": 10, "completion_tokens": 20}

    original = comp_mod.qwen_chat
    comp_mod.qwen_chat = fake_qwen_chat
    try:
        res = comp_mod._run_compression_fallback([(3, 6.5, "strong")], {3: PNG}, 41)
    finally:
        comp_mod.qwen_chat = original

    assert len(calls) == 1, f"qwen_chat called {len(calls)} times, expected 1"
    r = res[3]
    assert r is not None, "REGRESSION: worker returned None (missing return on success)"
    assert r.get("error") is None, f"unexpected error: {r.get('error')}"
    assert r["backend"] == "qwen"
    assert r["content"] == "Mock qwen markdown"
    assert r["prompt_tokens"] == 10 and r["completion_tokens"] == 20
    print(f"  TEST 1 PASS  backend=qwen  compl_tok={r['completion_tokens']}")


def test_qwen_unavailable():
    """Qwen недоступен (None) -> честный error-result, не исключение."""
    original = comp_mod.qwen_chat
    comp_mod.qwen_chat = lambda data_url: None
    try:
        res = comp_mod._run_compression_fallback([(2, 7.1, "strong")], {2: PNG}, 41)
    finally:
        comp_mod.qwen_chat = original
    r = res[2]
    assert r["error"] == "compression_fallback_fail"
    assert r["content"] is None and r["backend"] == "nemotron"
    print("  TEST 2 PASS  error=compression_fallback_fail")


def test_worker_returns_none_guard():
    """Defense-in-depth: воркер вернул None -> error-result, БЕЗ AttributeError."""
    original = comp_mod._compression_fallback_worker
    comp_mod._compression_fallback_worker = lambda png, idx, total: None
    try:
        res = comp_mod._run_compression_fallback([(5, 6.2, "suspect")], {5: PNG}, 41)
    finally:
        comp_mod._compression_fallback_worker = original
    r = res[5]
    assert r is not None and r["error"] == "compression_fallback_worker_none"
    print("  TEST 3 PASS  guard: worker None -> error result (no AttributeError)")


def test_no_png_candidate():
    """PNG нет в кэше -> сразу fail, в пул не уходит."""
    res = comp_mod._run_compression_fallback([(7, 6.0, "strong")], {}, 41)
    assert res[7]["error"] == "compression_fallback_no_png"
    print("  TEST 4 PASS  no png -> compression_fallback_no_png")


if __name__ == "__main__":
    print("=" * 60)
    print("TEST: compression fallback regression (2_ROTEX Error 500 fix)")
    test_qwen_success_no_500()
    test_qwen_unavailable()
    test_worker_returns_none_guard()
    test_no_png_candidate()
    print("=" * 60)
    print("ALL PASS")
