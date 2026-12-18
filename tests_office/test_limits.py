#!/usr/bin/env python3
"""Тесты лимитов (обычный/elevated) и 413-веток. Без GPU/vLLM: OCR_IMAGES=0.

Запуск: /data/projects/embed_rerank/.venv/bin/python tests_office/test_limits.py
"""
import os
import sys
import zipfile
from io import BytesIO
from types import SimpleNamespace

os.environ.setdefault("OCR_IMAGES", "0")  # office-ветка без OCR (без vLLM)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from docparse import limits  # noqa: E402
from docparse.branches import run_document_pipeline  # noqa: E402
from docparse.office import (  # noqa: E402
    OfficeLimitError,
    parse_docx,
    parse_pptx,
    process_office,
)
from docparse.text import process_text  # noqa: E402

PASS = 0


def ok(name):
    global PASS
    PASS += 1
    print(f"TEST {PASS}: {name} PASS")


# ---------- 1. limits: обычные vs elevated ----------
for route in ("pdf", "image", "txt", "office", "excel", "csv"):
    normal = limits.get_limits(route)
    elev = limits.get_limits(route, elevated=True)
    assert normal, route
    assert all(elev[k] > v for k, v in normal.items()), (route, normal, elev)
assert limits.NON_TABLE_ROUTES == {"pdf", "image", "txt", "office"}
ok("limits: elevated строже больше обычных по всем маршрутам")

# ---------- 2. синтетический DOCX ----------
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def make_docx(text: str) -> bytes:
    doc = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{W_NS}"><w:body>'
        f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p>'
        f'</w:body></w:document>'
    )
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", doc)
    return buf.getvalue()


docx_small = make_docx("hello world")
md, _ = parse_docx(docx_small)
assert "hello world" in md
md, _ = parse_docx(docx_small, max_chars=100)  # в лимите
ok("parse_docx: базовый разбор + max_chars в лимите")

try:
    parse_docx(docx_small, max_chars=5)
    raise AssertionError("expected OfficeLimitError")
except OfficeLimitError as e:
    assert "chars" in str(e)
ok("parse_docx: превышение max_chars -> OfficeLimitError")

# ---------- 3. синтетический PPTX ----------
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"


def make_pptx(n_slides: int, text: str = "slide text") -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for i in range(1, n_slides + 1):
            xml = (
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<p:sld xmlns:p="{P_NS}" xmlns:a="{A_NS}"><p:cSld><p:spTree>'
                f'<p:sp><p:txBody><a:p><a:r><a:t>{text} {i}</a:t></a:r></a:p>'
                f'</p:txBody></p:sp></p:spTree></p:cSld></p:sld>'
            )
            z.writestr(f"ppt/slides/slide{i}.xml", xml)
    return buf.getvalue()


md = parse_pptx(make_pptx(3))
assert md.count("## Slide") == 3
md = parse_pptx(make_pptx(3), max_slides=3)
try:
    parse_pptx(make_pptx(3), max_slides=2)
    raise AssertionError("expected OfficeLimitError")
except OfficeLimitError as e:
    assert "slides" in str(e)
try:
    parse_pptx(make_pptx(3), max_chars=10)
    raise AssertionError("expected OfficeLimitError")
except OfficeLimitError as e:
    assert "chars" in str(e)
ok("parse_pptx: лимиты слайдов и символов -> OfficeLimitError")

# ---------- 4. process_office: 415 legacy (регресс) + 413 ----------
r = process_office(b"fake", "test.ods")
assert r["status"] == 415, r
ok("process_office: .ods -> 415 (регресс)")

docx_big = make_docx("A" * 2_000_100)  # > обычного OFFICE_MAX_CHARS=2M, < elevated 20M
r = process_office(docx_big, "big.docx")
assert r["status"] == 413, r["status"]
assert "chars" in r["chunks"][0]["page_content"]
r = process_office(docx_big, "big.docx", elevated=True)
assert r["status"] == 200, r["status"]
ok("process_office: 2M+ символов -> 413 обычно, 200 с elevated")

pptx_many = make_pptx(251)  # > обычного OFFICE_MAX_SLIDES=250, < elevated 2500
r = process_office(pptx_many, "many.pptx")
assert r["status"] == 413, r["status"]
assert "slides" in r["chunks"][0]["page_content"]
r = process_office(pptx_many, "many.pptx", elevated=True)
assert r["status"] == 200, r["status"]
ok("process_office: 251 слайд -> 413 обычно, 200 с elevated")

# ---------- 5. process_text: 413 / elevated ----------
big_txt = b"x" * (11 * 1024 * 1024)  # > TXT_MAX_FILE_MB=10, < elevated=100
r = process_text(big_txt, "big.txt")
assert r["status"] == 413, r["status"]
r = process_text(big_txt, "big.txt", elevated=True)
assert r["status"] == 200, r["status"]
ok("process_text: 11MB -> 413 обычно, 200 с elevated")

# ---------- 6. run_document_pipeline: прокидка elevated ----------
r = run_document_pipeline(big_txt, "text/plain", "txt", "big.txt")
assert r["status"] == 413
r = run_document_pipeline(big_txt, "text/plain", "txt", "big.txt", True)
assert r["status"] == 200
ok("run_document_pipeline: elevated прокидывается в TXT-ветку")

# ---------- 7. entrypoint helpers: elevated-флаг и pre-body ----------
from openwebui_docparse import _pre_body_limit, _resolve_elevated  # noqa: E402

req = SimpleNamespace(headers={"x-docparse-elevated": "1"})
elev, err = _resolve_elevated(req)
assert elev is True and err is None
req = SimpleNamespace(headers={})
elev, err = _resolve_elevated(req)
assert elev is False and err is None

saved_token = limits.ELEVATED_TOKEN
try:
    limits.ELEVATED_TOKEN = "secret"
    req = SimpleNamespace(headers={"x-docparse-elevated": "1"})
    elev, err = _resolve_elevated(req)
    assert elev is False and err is not None and err.status_code == 403
    req = SimpleNamespace(
        headers={"x-docparse-elevated": "1", "x-docparse-token": "secret"}
    )
    elev, err = _resolve_elevated(req)
    assert elev is True and err is None
finally:
    limits.ELEVATED_TOKEN = saved_token
ok("_resolve_elevated: флаг + 403 при неверном/отсутствующем токене")

req = SimpleNamespace(headers={"content-length": str(51 * 1024 * 1024)})
resp = _pre_body_limit("pdf", False, req)
assert resp is not None and resp.status_code == 413
assert _pre_body_limit("pdf", True, req) is None  # elevated 500MB
req = SimpleNamespace(headers={"content-length": str(101 * 1024 * 1024)})
assert _pre_body_limit("excel", False, req) is None  # табличный — не режем до чтения
req = SimpleNamespace(headers={})  # chunked: без Content-Length
assert _pre_body_limit("pdf", False, req) is None
ok("_pre_body_limit: 413 до чтения тела (нетабличные), elevated/табличные/chunked — нет")

print(f"\nALL {PASS} TESTS PASS")
