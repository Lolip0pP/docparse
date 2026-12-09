"""Progress bar (только в TTY, не заспамить лог).

В stdout (если TTY) — с \\r (перерисовка строки).
В docparse.log — только каждые 10 страниц.
"""
from __future__ import annotations

import sys
import threading
import time

from .logging_setup import log

_progress_state = {
    "done": 0,
    "total": 0,
    "start": None,
    "lock": threading.Lock(),
    "tokens": 0,
}


def _fmt_time(s):
    if s < 60:
        return "%.0fs" % s
    m, sec = divmod(int(s), 60)
    if m < 60:
        return "%dm%02ds" % (m, sec)
    h, m = divmod(m, 60)
    return "%dh%02dm" % (h, m)


def _draw_progress():
    with _progress_state["lock"]:
        done = _progress_state["done"]
        total = _progress_state["total"]
        start = _progress_state["start"]
        tokens = _progress_state["tokens"]
        if total == 0 or start is None:
            return
        pct = done * 100.0 / total
        bar_len = 30
        filled = int(bar_len * done / total)
        bar = "#" * filled + "." * (bar_len - filled)
        elapsed = time.time() - start
        if done > 0:
            eta = elapsed / done * (total - done)
            pps = done / elapsed
            tps = tokens / elapsed
        else:
            eta, pps, tps = 0.0, 0.0, 0.0
        line = (
            "PROGRESS [%s] %5.1f%%  %d/%d  elapsed=%s  ETA=%s  %.1f pages/s  %.0f tok/s"
            % (bar, pct, done, total, _fmt_time(elapsed), _fmt_time(eta), pps, tps)
        )
    # В stdout (если TTY) — с \r (перерисовка строки)
    if sys.stdout.isatty():
        sys.stdout.write("\r" + line.lstrip("PROGRESS "))
        sys.stdout.flush()
    # В log (docparse.log) — только каждые 10 страниц (не заспамить)
    if done % 10 == 0 or done == total:
        log.info(line)


def _progress_tick(compl_tokens=0):
    with _progress_state["lock"]:
        _progress_state["done"] += 1
        _progress_state["tokens"] += compl_tokens
    _draw_progress()


def _progress_reset(total):
    with _progress_state["lock"]:
        _progress_state.update(
            {"done": 0, "total": total, "start": time.time(), "tokens": 0}
        )


def _progress_done():
    with _progress_state["lock"]:
        total = _progress_state["total"]
        start = _progress_state["start"]
        tokens = _progress_state["tokens"]
    if total > 0 and start is not None:
        elapsed = time.time() - start
        pps = total / elapsed if elapsed > 0 else 0.0
        tps = tokens / elapsed if elapsed > 0 else 0.0
        line = (
            "PROGRESS ["
            + "#" * 30
            + "] 100.0%%  %d/%d  elapsed=%s  DONE  %.1f pages/s  %.0f tok/s"
            % (total, total, _fmt_time(elapsed), pps, tps)
        )
        if sys.stdout.isatty():
            sys.stdout.write("\r" + line.lstrip("PROGRESS ") + "\n")
            sys.stdout.flush()
        log.info(line)
