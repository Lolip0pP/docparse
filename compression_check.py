#!/usr/bin/env python3
"""Коэффициент сжатия (zlib ratio) как индикатор качества распарсенного текста.

Задумка: нормальный текст (связные абзацы, разные слова) сжимается zlib'ом
с коэффициентом len(raw)/len(compressed) примерно 1.5-4.5. Повторяющиеся
блоки символов/тегов/ячеек таблицы (сетки, одинаковые строки, галлюцинированные
повторы) дают 6.0-8.0+. Значение > 6.0 — сигнал, что в странице есть
структурная дублирующая подстрока; > 8.0 — сильный сигнал (почти гарантированно
повторяющийся блок).

Модуль на ЧИСТОМ stdlib (zlib, math, dataclasses) — без numpy/scipy/matplotlib.
Импорт в боевой openwebui_docparse.py не тащит ничего тяжёлого.

Использование в runtime (fallback на более умную модель):
    from compression_check import check_text, THRESHOLDS

    info = check_text(content)
    if info.category == "strong":   # ratio >= 8.0
        # ... триггер fallback на Qwen / другую модель
    elif info.category == "suspicious":   # 6.0 <= ratio < 8.0
        # ... логирование / пометка
    meta["compression_ratio"] = info.ratio

Использование в offline-аналитике (см. build_compression_report.py):
    from compression_check import analyze_pages, percentile, kde_curve
    pages = json.load(open("result.json"))
    items = analyze_pages(pages)
    ...
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import zlib
from typing import Iterable, List, Optional, Sequence, Tuple

# --- Пороговые значения (можно переопределить через env) ---
# NORMAL: интервал, где сжатие "как у нормального текста".
# SUSPECT: первый порог — ratio выше — сигнал на повтор.
# STRONG:  "сильный" сигнал — почти гарантированно повторяющийся блок
#          (табличная сетка из одинаковых строк, галлюцинированный повтор).
#
# Значения подобраны на прогоне nemotron-parse (2045 страниц, GfK 2024 PDF):
#   p50=2.61  p75=3.06  p95=5.27  p99=7.18  max=15.84
#   > 6.0 — 45 шт. (2.2%); > 8.0 — 3 шт.
def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


NORMAL_LOW = _env_float("COMPRESSION_NORMAL_LOW", 1.5)
NORMAL_HIGH = _env_float("COMPRESSION_NORMAL_HIGH", 4.5)
SUSPECT = _env_float("COMPRESSION_SUSPECT", 6.0)
STRONG = _env_float("COMPRESSION_STRONG", 8.0)


def ratio_of_text(text: str, level: int = 9) -> float:
    """len(raw_utf8) / len(zlib.compress(raw_utf8, level)).

    Пустая/None-строка -> 0.0. При level=9 максимальное сжатие (самые
    "жирные" коэффициенты у повторяющегося контента).

    Note: zlib.compress возвращает 2-байтный заголовок + 4-байтный trailer
    поверх deflate-потока, поэтому на очень коротких текстах ratio будет
    ниже реального (закладывается в минимуме ~0.98 на коротких страницах).
    Для страниц с len > ~200 байт заголовок ничтожен.
    """
    if not text:
        return 0.0
    raw = text.encode("utf-8", errors="replace")
    compressed = zlib.compress(raw, level)
    if not compressed:
        return 0.0
    return len(raw) / len(compressed)


@dataclasses.dataclass(frozen=True)
class CompressionResult:
    """Одна страница: ratio + категория + размеры raw/compressed.

    category:
      "empty"       — text пустой (len < 10 символов); ratio=0.0
      "normal"      — NORMAL_LOW <= ratio <= SUSPECT
      "low"         — 0 < ratio < NORMAL_LOW (не сжимается: шум/бинарный мусор)
      "suspicious"  — SUSPECT <= ratio < STRONG
      "strong"      — ratio >= STRONG
    """

    ratio: float
    category: str
    raw_bytes: int
    compressed_bytes: int
    text_len: int = 0  # len(text) в символах (не в байтах)

    @property
    def is_repeat_signal(self) -> bool:
        """True, если ratio >= SUSPECT — кандидат на fallback-повтор."""
        return self.ratio >= SUSPECT

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        d["is_repeat_signal"] = self.is_repeat_signal
        return d


def classify(ratio: float, text_len: int = 0) -> str:
    """Категория по числу ratio (см. docstring CompressionResult)."""
    if text_len < 10:
        return "empty"
    if ratio <= 0:
        return "empty"
    if ratio < NORMAL_LOW:
        return "low"
    if ratio < SUSPECT:
        return "normal"
    if ratio < STRONG:
        return "suspicious"
    return "strong"


def check_text(text: Optional[str], level: int = 9) -> CompressionResult:
    """Точка входа для runtime-fallback: страница/чанк -> CompressionResult."""
    if not text:
        return CompressionResult(0.0, "empty", 0, 0, 0)
    raw = text.encode("utf-8", errors="replace")
    compressed = zlib.compress(raw, level)
    ratio = len(raw) / len(compressed) if compressed else 0.0
    return CompressionResult(
        ratio=ratio,
        category=classify(ratio, len(text)),
        raw_bytes=len(raw),
        compressed_bytes=len(compressed),
        text_len=len(text),
    )


# --- Batch-анализ (для offline-отчётов) ---

@dataclasses.dataclass
class PageCompression:
    """Одна страница из batch: ratio + метаданные для таблицы в отчёте."""

    idx: int            # порядковый номер в исходном списке
    page: object        # metadata.page (может быть int/str/None)
    source: object      # metadata.source
    backend: object     # metadata.backend
    ratio: float
    category: str
    raw_bytes: int
    compressed_bytes: int
    text_len: int
    snippet: str = ""   # первые N символов (для таблицы выбросов)

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


def analyze_pages(
    pages: Sequence[dict],
    *,
    content_key: str = "page_content",
    meta_key: str = "metadata",
    snippet_len: int = 160,
    level: int = 9,
) -> List[PageCompression]:
    """Просчитывает ratio по списку документов (формат result.json:
    [{"page_content": str, "metadata": dict}, ...]).

    Не падает на отсутствие полей (metadata может быть пустым dict).
    """
    out: List[PageCompression] = []
    for i, doc in enumerate(pages):
        text = (doc or {}).get(content_key) or ""
        meta = (doc or {}).get(meta_key) or {}
        raw = text.encode("utf-8", errors="replace")
        compressed = zlib.compress(raw, level)
        ratio = len(raw) / len(compressed) if compressed else 0.0
        snippet = text[:snippet_len].replace("\n", " | ").strip()
        out.append(
            PageCompression(
                idx=i,
                page=meta.get("page"),
                source=meta.get("source"),
                backend=meta.get("backend"),
                ratio=ratio,
                category=classify(ratio, len(text)),
                raw_bytes=len(raw),
                compressed_bytes=len(compressed),
                text_len=len(text),
                snippet=snippet,
            )
        )
    return out


# --- Статистика (чистый stdlib, без numpy/scipy) ---

def percentile(sorted_vals: Sequence[float], p: float) -> float:
    """Перцентиль (linear interpolation) по ОТСОРТИРОВАННОМУ списку.

    p в диапазоне [0, 100]. Для n=1 возвращает единственное значение.
    """
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    p = max(0.0, min(100.0, p))
    # позиция с дробной частью (numpy-стиль: "linear")
    idx = p / 100.0 * (len(sorted_vals) - 1)
    lo = int(math.floor(idx))
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = idx - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def summary_stats(values: Sequence[float]) -> dict:
    """min, p1, p5, p10, p25, p50, p75, p90, p95, p99, max, mean, n, stdev."""
    vals = [v for v in values if v is not None and v == v and v != float("inf")]
    n = len(vals)
    if n == 0:
        return {
            "n": 0, "min": 0.0, "p1": 0.0, "p5": 0.0, "p10": 0.0,
            "p25": 0.0, "p50": 0.0, "p75": 0.0, "p90": 0.0, "p95": 0.0,
            "p99": 0.0, "max": 0.0, "mean": 0.0, "stdev": 0.0,
        }
    s = sorted(vals)
    mean = sum(vals) / n
    var = sum((v - mean) ** 2 for v in vals) / n
    out = {
        "n": n,
        "min": s[0],
        "p1": percentile(s, 1),
        "p5": percentile(s, 5),
        "p10": percentile(s, 10),
        "p25": percentile(s, 25),
        "p50": percentile(s, 50),
        "p75": percentile(s, 75),
        "p90": percentile(s, 90),
        "p95": percentile(s, 95),
        "p99": percentile(s, 99),
        "max": s[-1],
        "mean": mean,
        "stdev": math.sqrt(var),
    }
    return out

def kde_curve(
    values: Sequence[float],
    *,
    grid: Optional[Sequence[float]] = None,
    bandwidth: Optional[float] = None,
    grid_size: int = 256,
) -> Tuple[List[float], List[float]]:
    """Гауссовский KDE (Silverman-поправка). Чистый stdlib, без scipy.

    Возвращает (grid, densities), len(grid) == grid_size (по умолчанию).
    `bandwidth=None` — автоматический (Silverman):
        h = 0.9 * min(stdev, IQR/1.34) * n^(-1/5)
    (см. Scott 1979 / Silverman 1986).

    Сложность: O(n * grid_size) — для 2045 точек и 256 ячеек ~500k ops,
    <100ms.
    """
    vals = [v for v in values if v == v and v != float("inf")]
    n = len(vals)
    if n == 0:
        return [], []
    if n == 1:
        v = vals[0]
        if grid is None:
            grid = [v - 1.0, v, v + 1.0]
        return [float(g) for g in grid], [1.0] * len(grid)
    s = sorted(vals)
    mean = sum(vals) / n
    var = sum((v - mean) ** 2 for v in vals) / n
    stdev = math.sqrt(var) if var > 0 else 1.0
    iqr = percentile(s, 75) - percentile(s, 25)
    if iqr <= 0:
        iqr = stdev
    if bandwidth is None:
        bandwidth = 0.9 * min(stdev, iqr / 1.34) * (n ** (-1.0 / 5.0))
        if bandwidth <= 0 or bandwidth != bandwidth:
            bandwidth = stdev / max(1.0, math.sqrt(n))

    if grid is None:
        lo = s[0] - 3.0 * bandwidth
        hi = s[-1] + 3.0 * bandwidth
        if hi - lo < 1e-9:
            lo, hi = s[0] - 1.0, s[1] + 1.0
        step = (hi - lo) / (grid_size - 1)
        grid = [lo + i * step for i in range(grid_size)]
    grid = [float(g) for g in grid]

    inv_h = 1.0 / bandwidth
    inv_sqrt_2pi_h = inv_h / math.sqrt(2.0 * math.pi)
    densities = []
    for x in grid:
        acc = 0.0
        for v in vals:
            u = (x - v) * inv_h
            # быстрая отсечка: |u|>8 -> гауссиан < 1e-14
            if -8.0 <= u <= 8.0:
                acc += math.exp(-0.5 * u * u)
        densities.append(acc * inv_sqrt_2pi_h / n)
    return grid, densities


# --- CLI: quick sanity-чек (без HTML, без matplotlib) ---

def _main(argv: List[str]) -> int:
    import argparse
    import time

    parser = argparse.ArgumentParser(
        description="Зlib-ratio analysis (pure stdlib). Для HTML-отчёта — "
                    "build_compression_report.py."
    )
    parser.add_argument("json_path", help="result.json (list of {page_content, metadata})")
    parser.add_argument("--level", type=int, default=9, help="zlib level (default 9)")
    args = parser.parse_args(argv)

    t0 = time.time()
    with open(args.json_path, "r", encoding="utf-8") as f:
        pages = json.load(f)
    items = analyze_pages(pages, level=args.level)
    ratios = [it.ratio for it in items if it.text_len >= 10]
    stats = summary_stats(ratios)
    n_strong = sum(1 for it in items if it.category == "strong")
    n_susp = sum(1 for it in items if it.category == "suspicious")
    n_normal = sum(1 for it in items if it.category == "normal")
    print(f"n={len(items)} (non-empty: {stats['n']})  time={time.time()-t0:.2f}s")
    for k in ("min", "p1", "p5", "p10", "p25", "p50", "p75", "p90", "p95", "p99", "max",
              "mean", "stdev"):
        print(f"  {k:6s}  {stats[k]:10.3f}")
    print(f"categories: normal={n_normal}  suspicious={n_susp}  strong={n_strong}")
    print(f"thresholds: NORMAL=[{NORMAL_LOW}, {NORMAL_HIGH}]  SUSPECT={SUSPECT}  STRONG={STRONG}")
    print("top 10 by ratio:")
    top = sorted(items, key=lambda x: x.ratio, reverse=True)[:10]
    for it in top:
        print(f"  idx={it.idx:5d}  page={it.page!s:>6s}  ratio={it.ratio:8.3f}  "
              f"len={it.text_len:6d}  {it.category:10s}  {it.snippet[:70]!r}")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(_main(sys.argv[1:]))