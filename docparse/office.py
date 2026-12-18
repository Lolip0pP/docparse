"""Office-ветка: DOCX / PPTX -> markdown (stdlib zipfile + xml.etree).

Без LibreOffice:
  * DOCX - ZIP с word/document.xml -> параграфы + таблицы + OCR картинок
  * PPTX - ZIP с ppt/slides/slideN.xml -> текст слайдов + OCR картинок
  * DOC / PPT (бинарный OLE2) - НЕ поддерживается, 415 с ясным сообщением

OCR встроенных изображений (env OCR_IMAGES=1):
  * Извлечение: w:drawing/a:blip (DOCX), p:pic/a:blip (PPTX)
  * Нормализация: PIL -> RGB PNG, даунскейл до 1800px, белый фон для RGBA
  * Фильтрация: < 100px, aspect > 10, однотонность, > 15 МБ raw
  * Дедупликация: SHA-256 байтов
  * OCR: Nemotron (vllm_chat), параллельно (OCR_WORKERS)
  * Вставка: blockquote "> **[Изображение N]**" после параграфа/слайда
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from xml.etree import ElementTree as ET

from . import limits as limits_mod
from .logging_setup import log
from .tokens import _token_count

# --- Namespaces ---
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"

W = f"{{{W_NS}}}"
A = f"{{{A_NS}}}"
P = f"{{{P_NS}}}"
R = f"{{{R_NS}}}"
WP = f"{{{WP_NS}}}"

# --- Limits ---
# Рабочие лимиты (max_file_mb/max_chars/max_slides) приходят параметрами из
# process_office и разрешаются в docparse/limits.py (обычные / elevated).
# Константы ниже — дефолты обычного режима (обратная совместимость).
OFFICE_MAX_FILE_MB = int(os.environ.get("OFFICE_MAX_FILE_MB", "50"))
OFFICE_MAX_CHARS = int(os.environ.get("OFFICE_MAX_CHARS", "2000000"))


class OfficeLimitError(Exception):
    """Превышение лимита DOCX/PPTX (chars/slides) — 413 вместо truncate."""
OCR_IMAGES = os.environ.get("OCR_IMAGES", "1") == "1"
OCR_WORKERS = int(os.environ.get("OCR_WORKERS", "2"))
OCR_MAX_IMAGES = int(os.environ.get("OCR_MAX_IMAGES", "2500"))
OCR_MAX_IMAGE_MB = int(os.environ.get("OCR_MAX_IMAGE_MB", "15"))

# PIL constants for image filtering
_MIN_IMG_DIM = 100        # px
_MAX_IMG_DIM = 1800       # px (downscale for VLM)
_MAX_ASPECT_RATIO = 10.0  # skip thin separators
_MIN_OCR_CHARS = 15       # min meaningful chars after OCR (skip noise)


# ===================== Image extraction =====================

def _rels_map(zf: zipfile.ZipFile, rels_path: str) -> dict[str, str]:
    """Parse .rels file -> {rId: target_path} (relative to rels dir)."""
    try:
        data = zf.read(rels_path).decode("utf-8", errors="replace")
    except KeyError:
        return {}
    # Resolve relative paths: rels in word/_rels/ -> targets are relative to word/
    base = os.path.dirname(os.path.dirname(rels_path))  # word/_rels/x.rels -> word
    result = {}
    for m in re.finditer(r'Id="(rId\d+)"[^>]*Target="([^"]+)"', data):
        rid, target = m.group(1), m.group(2)
        if target.startswith("/"):
            full = target.lstrip("/")
        else:
            full = os.path.normpath(os.path.join(base, target)).replace("\\", "/")
        result[rid] = full
    return result


def _extract_docx_images(raw: bytes) -> list[tuple[int, str, bytes]]:
    """DOCX: list of (para_index, media_path, image_bytes) in document order.

    para_index: 0-based index of w:p in body (for placeholder insertion).
    """
    zf = zipfile.ZipFile(io.BytesIO(raw))
    doc_xml = zf.read("word/document.xml")
    root = ET.fromstring(doc_xml)
    body = root.find(f"{W}body")
    if body is None:
        return []
    rels = _rels_map(zf, "word/_rels/document.xml.rels")

    results = []
    for para_idx, p in enumerate(body.iter(f"{W}p")):
        # Find all blip refs in this paragraph (w:drawing/a:blip + w:pict/v:imagedata)
        for blip in p.iter(f"{A}blip"):
            rid = blip.get(f"{R}embed")
            if rid and rid in rels:
                path = rels[rid]
                try:
                    img_bytes = zf.read(path)
                    results.append((para_idx, path, img_bytes))
                except (KeyError, zipfile.BadZipFile):
                    pass
        # VML: w:pict -> v:imagedata r:id
        for imagedata in p.iter("{urn:schemas-microsoft-com:vml}imagedata"):
            rid = imagedata.get(f"{R}id")
            if rid and rid in rels:
                path = rels[rid]
                try:
                    img_bytes = zf.read(path)
                    results.append((para_idx, path, img_bytes))
                except (KeyError, zipfile.BadZipFile):
                    pass
    zf.close()
    return results


def _extract_pptx_images(raw: bytes) -> list[tuple[int, int, str, bytes, int, int]]:
    """PPTX: list of (slide_num, shape_idx, media_path, image_bytes, x_emu, y_emu).

    slide_num: 1-based. shape_idx: for sorting within slide.
    x_emu, y_emu: position on slide (for reading-order sort).
    """
    zf = zipfile.ZipFile(io.BytesIO(raw))
    names = zf.namelist()
    slide_files = sorted(
        (n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)),
        key=lambda n: int(re.search(r"slide(\d+)\.xml", n).group(1)),
    )
    results = []
    for slide_num, sf in enumerate(slide_files, 1):
        rels_path = f"ppt/slides/_rels/slide{slide_num}.xml.rels"
        rels = _rels_map(zf, rels_path)
        slide_xml = zf.read(sf)
        root = ET.fromstring(slide_xml)
        # Collect all p:pic with position
        for shape_idx, pic in enumerate(root.iter(f"{P}pic")):
            blip = pic.find(f"{P}blipFill/{A}blip")
            if blip is None:
                continue
            rid = blip.get(f"{R}embed")
            if not rid or rid not in rels:
                continue
            path = rels[rid]
            # Get position
            x_emu, y_emu = 0, 0
            xfrm = pic.find(f"{P}spPr/{A}xfrm")
            if xfrm is not None:
                off = xfrm.find(f"{A}off")
                if off is not None:
                    x_emu = int(off.get("x", "0"))
                    y_emu = int(off.get("y", "0"))
            try:
                img_bytes = zf.read(path)
                results.append((slide_num, shape_idx, path, img_bytes, x_emu, y_emu))
            except (KeyError, zipfile.BadZipFile):
                pass
    zf.close()
    return results


# ===================== Image preprocessing (PIL) =====================

def _prepare_image(raw_bytes: bytes) -> bytes | None:
    """Validate, filter, and normalize an image to RGB PNG for VLM.

    Returns PNG bytes or None if filtered out / unreadable.
    """
    if len(raw_bytes) > OCR_MAX_IMAGE_MB * 1024 * 1024:
        return None
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            w, h = img.size
            if w < _MIN_IMG_DIM or h < _MIN_IMG_DIM:
                return None
            if max(w, h) / max(1, min(w, h)) > _MAX_ASPECT_RATIO:
                return None
            # EXIF orientation
            img = ImageOps.exif_transpose(img)
            # Alpha -> white background
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGBA")
                bg = Image.new("RGB", img.size, (255, 255, 255))
                bg.paste(img, mask=img.split()[3])
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")
            # Flat/solid color filter
            if img.getcolors(maxcolors=16) is not None:
                return None
            # Downscale
            if max(img.size) > _MAX_IMG_DIM:
                img.thumbnail((_MAX_IMG_DIM, _MAX_IMG_DIM), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except Exception:
        # Unreadable format (EMF/WMF/WDP without system libs)
        return None


# ===================== OCR batch =====================

def _run_ocr_batch(
    images: list[tuple[str, bytes]],
) -> dict[str, str]:
    """Parallel OCR via Nemotron. Returns {media_path: markdown_block}.

    images: list of (media_path, normalized_png_bytes) - already deduplicated.
    Uses vllm_chat directly (no postprocess - bbox not needed for embedded images).
    """
    from .vllm_client import vllm_chat
    from .prompts import TASK_PROMPT
    import base64

    results: dict[str, str] = {}
    total = len(images)
    if total == 0:
        return results

    def _worker(item: tuple[int, str, bytes]) -> tuple[str, str]:
        idx, path, png = item
        t0 = time.time()
        try:
            b64 = base64.b64encode(png).decode()
            data_url = f"data:image/png;base64,{b64}"
            resp, t_vllm, fr = vllm_chat(data_url, TASK_PROMPT)
            if resp is None:
                log.warning("OFFICE OCR FAIL  idx=%d/%d  path=%s  fr=%s  t=%.1fs",
                            idx + 1, total, path, fr, time.time() - t0)
                return path, f"\n> *[Изображение {idx + 1}: OCR недоступен]*\n"
            content = resp["choices"][0]["message"]["content"] or ""
            # Strip format tokens (Nemotron outputs <x_>...<class_> markup)
            clean = re.sub(r"<[^>]+>", "", content).strip()
            if len(clean) < _MIN_OCR_CHARS:
                log.info("OFFICE OCR SKIP  idx=%d/%d  path=%s  too_short=%d  t=%.1fs",
                         idx + 1, total, path, len(clean), time.time() - t0)
                return path, ""
            # Format as blockquote
            lines = clean.splitlines()
            quoted = "\n".join(f"> {l}" for l in lines if l.strip())
            block = f"\n> **[Изображение {idx + 1}]**\n{quoted}\n"
            log.info("OFFICE OCR OK  idx=%d/%d  path=%s  chars=%d  t=%.1fs",
                     idx + 1, total, path, len(clean), time.time() - t0)
            return path, block
        except Exception as e:
            log.warning("OFFICE OCR ERR  idx=%d/%d  path=%s  %s: %s",
                        idx + 1, total, path, type(e).__name__, e)
            return path, f"\n> *[Изображение {idx + 1}: OCR недоступен]*\n"

    workers = min(OCR_WORKERS, total)
    items = [(idx, path, png) for idx, (path, png) in enumerate(images)]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for path, block in pool.map(_worker, items):
            results[path] = block
    return results


# ===================== DOCX parsing =====================

def _w_text(el: ET.Element) -> str:
    """Весь текст элемента (w:p или w:tc): конкатенация всех w:t."""
    parts = []
    for t in el.iter(f"{W}t"):
        if t.text:
            parts.append(t.text)
    return "".join(parts)


def _w_table_md(tbl: ET.Element) -> str:
    """w:tbl -> markdown-таблица (строки = tr, ячейки = tc)."""
    rows = []
    for tr in tbl.iter(f"{W}tr"):
        cells = [_w_text(tc).strip() for tc in tr.iter(f"{W}tc")]
        if cells:
            rows.append(cells)
    if not rows:
        return ""
    max_cols = max(len(r) for r in rows)
    rows = [r + [""] * (max_cols - len(r)) for r in rows]
    header = rows[0]
    lines = ["| " + " | ".join(header) + " |",
             "|" + "|".join([" --- "] * max_cols) + "|"]
    for r in rows[1:]:
        lines.append("| " + " | ".join(r) + " |")
    return "\n".join(lines)


def _para_style(p: ET.Element) -> str:
    """Стиль параграфа (Heading1, Heading2, ...)."""
    pPr = p.find(f"{W}pPr")
    if pPr is None:
        return ""
    pStyle = pPr.find(f"{W}pStyle")
    if pStyle is not None:
        return pStyle.get(f"{W}val", "")
    return ""


def _para_to_md(p: ET.Element) -> str:
    """Один w:p -> markdown-строка (заголовки, списки, обычный текст)."""
    text = _w_text(p)
    if not text.strip():
        return ""
    style = _para_style(p).lower()
    m = re.match(r"heading(\d)", style)
    if m:
        level = min(int(m.group(1)), 6)
        return "#" * level + " " + text.strip()
    pPr = p.find(f"{W}pPr")
    if pPr is not None:
        numPr = pPr.find(f"{W}numPr")
        if numPr is not None:
            ilvl_el = numPr.find(f"{W}ilvl")
            ilvl = int(ilvl_el.get(f"{W}val", "0")) if ilvl_el is not None else 0
            indent = "  " * ilvl
            return f"{indent}- {text.strip()}"
    return text.strip()


def parse_docx(raw: bytes, max_chars: int | None = None) -> tuple[str, dict[int, list[str]]]:
    """DOCX bytes -> (markdown, {para_index: [media_path, ...]}).

    Returns markdown with placeholders {{IMG:<media_path>}} and a mapping
    of para_index -> list of image paths (for OCR insertion).

    max_chars: лимит символов документа; превышение -> OfficeLimitError
    (truncate убран; None = без проверки — для прямых вызовов в тестах).
    """
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        try:
            xml_data = z.read("word/document.xml")
        except KeyError:
            raise ValueError("Not a valid DOCX: word/document.xml not found")

    root = ET.fromstring(xml_data)
    body = root.find(f"{W}body")
    if body is None:
        raise ValueError("Not a valid DOCX: w:body not found")

    parts: list[str] = []
    img_map: dict[int, list[str]] = {}  # para_index -> [media_path, ...]

    for el in body:
        if el.tag == f"{W}p":
            md = _para_to_md(el)
            if md:
                parts.append(md)
            # Check for images in this paragraph
            for blip in el.iter(f"{A}blip"):
                rid = blip.get(f"{R}embed")
                if rid:
                    # We'll resolve rId -> path in the OCR phase
                    parts.append(f"{{{{IMG:{rid}}}}}")
            for imagedata in el.iter("{urn:schemas-microsoft-com:vml}imagedata"):
                rid = imagedata.get(f"{R}id")
                if rid:
                    parts.append(f"{{{{IMG:{rid}}}}}")
        elif el.tag == f"{W}tbl":
            md = _w_table_md(el)
            if md:
                parts.append(md)

    result = "\n\n".join(parts)
    if max_chars is not None and len(result) > max_chars:
        log.error("DOCX LIMIT  chars=%d  limit=%d", len(result), max_chars)
        raise OfficeLimitError(
            f"document too large: {len(result)} chars > limit {max_chars} chars "
            f"(env OFFICE_MAX_CHARS)"
        )
    return result, img_map


# ===================== PPTX parsing =====================

def _slide_texts(slide_xml: bytes) -> list[str]:
    """Один slideN.xml -> список текстовых блоков (по shape'ам)."""
    root = ET.fromstring(slide_xml)
    blocks: list[str] = []
    for sp in root.iter():
        if sp.tag in (f"{P}sp", f"{P}pic", f"{P}graphicFrame", f"{P}grpSp"):
            texts = [el.text for el in sp.iter(f"{A}t") if el.text and el.text.strip()]
            if texts:
                blocks.append("\n".join(t.strip() for t in texts))
    return blocks


def parse_pptx(
    raw: bytes, max_slides: int | None = None, max_chars: int | None = None
) -> str:
    """PPTX bytes -> markdown (каждый слайд = ## Slide N).

    max_slides/max_chars: лимиты; превышение -> OfficeLimitError (truncate
    убран; None = без проверки). Слайды проверяются по списку slideN.xml
    ДО разбора контента — лишняя работа не выполняется.
    """
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        slide_names = sorted(
            (n for n in z.namelist()
             if re.match(r"ppt/slides/slide\d+\.xml$", n)),
            key=lambda n: int(re.search(r"slide(\d+)\.xml", n).group(1)),
        )
        if not slide_names:
            raise ValueError("Not a valid PPTX: no slides found")
        if max_slides is not None and len(slide_names) > max_slides:
            log.error("PPTX LIMIT  slides=%d  limit=%d", len(slide_names), max_slides)
            raise OfficeLimitError(
                f"document too large: {len(slide_names)} slides > limit {max_slides} "
                f"slides (env OFFICE_MAX_SLIDES)"
            )
        parts: list[str] = []
        for i, name in enumerate(slide_names, 1):
            try:
                slide_xml = z.read(name)
            except KeyError:
                continue
            blocks = _slide_texts(slide_xml)
            if blocks:
                parts.append(f"## Slide {i}\n" + "\n".join(blocks))
    result = "\n\n".join(parts)
    if max_chars is not None and len(result) > max_chars:
        log.error("PPTX LIMIT  chars=%d  limit=%d", len(result), max_chars)
        raise OfficeLimitError(
            f"document too large: {len(result)} chars > limit {max_chars} chars "
            f"(env OFFICE_MAX_CHARS)"
        )
    return result


# ===================== OCR integration =====================

def _ocr_docx(raw: bytes, md: str, rels: dict[str, str]) -> str:
    """Replace {{IMG:rId}} placeholders in DOCX markdown with OCR blocks."""
    if not OCR_IMAGES:
        # Remove placeholders if OCR disabled
        return re.sub(r"\{\{IMG:rId\d+\}\}", "", md)
    
    # Collect unique rIds from placeholders
    rids = list(dict.fromkeys(re.findall(r"\{\{IMG:(rId\d+)\}\}", md)))
    if not rids:
        return md
    
    # Resolve rId -> media_path -> bytes
    zf = zipfile.ZipFile(io.BytesIO(raw))
    candidates = []  # (rId, media_path, area, png_bytes)
    seen_hashes: dict[str, str] = {}  # sha256 -> primary rId
    aliases: dict[str, str] = {}  # dup rId -> primary rId
    
    for rid in rids:
        path = rels.get(rid)
        if not path:
            continue
        try:
            img_bytes = zf.read(path)
        except (KeyError, zipfile.BadZipFile):
            continue
        h = hashlib.sha256(img_bytes).hexdigest()
        if h in seen_hashes:
            aliases[rid] = seen_hashes[h]
            continue
        png = _prepare_image(img_bytes)
        if png is None:
            continue
        from PIL import Image as _PILImage
        with _PILImage.open(io.BytesIO(png)) as im:
            area = im.width * im.height
        seen_hashes[h] = rid
        candidates.append((area, rid, path, png))
    zf.close()
    
    if not candidates:
        return re.sub(r"\{\{IMG:rId\d+\}\}", "", md)
    
    # Sort by area desc, apply limit
    candidates.sort(key=lambda x: x[0], reverse=True)
    to_process = candidates[:OCR_MAX_IMAGES]
    skipped = candidates[OCR_MAX_IMAGES:]
    
    # Run OCR
    ocr_results = _run_ocr_batch([(rid, png) for _, rid, _, png in to_process])
    
    # Map: rid -> block
    rid_blocks: dict[str, str] = {}
    for area, rid, path, png in to_process:
        rid_blocks[rid] = ocr_results.get(rid, "")
    for _, rid, path, png in skipped:
        rid_blocks[rid] = "\n> *[Изображение пропущено: превышен лимит]*\n"
    # Resolve aliases
    for dup_rid, primary_rid in aliases.items():
        rid_blocks[dup_rid] = rid_blocks.get(primary_rid, "")
    
    # Replace placeholders
    def _replace(m: re.Match) -> str:
        rid = m.group(1)
        return rid_blocks.get(rid, "")
    
    result = re.sub(r"\{\{IMG:(rId\d+)\}\}", _replace, md)
    return result


def _ocr_pptx(raw: bytes, md: str) -> str:
    """Insert OCR blocks into PPTX markdown (after each slide's text)."""
    if not OCR_IMAGES:
        return md
    
    # Extract all images with slide numbers and positions
    images = _extract_pptx_images(raw)
    if not images:
        return md
    
    # Group by slide, sort by position (top-to-bottom, left-to-right)
    by_slide: dict[int, list] = {}
    for slide_num, shape_idx, path, img_bytes, x_emu, y_emu in images:
        by_slide.setdefault(slide_num, []).append(
            (x_emu, y_emu, path, img_bytes)
        )
    
    # Deduplicate by hash
    seen_hashes: dict[str, str] = {}  # sha256 -> primary path
    aliases: dict[str, str] = {}  # dup path -> primary path
    unique_candidates = []  # (area, path, png)
    
    for slide_num, items in by_slide.items():
        # Sort by y (rows), then x
        items.sort(key=lambda t: (round(t[1] / 500000), t[0]))
        for x, y, path, img_bytes in items:
            h = hashlib.sha256(img_bytes).hexdigest()
            if h in seen_hashes:
                aliases[path] = seen_hashes[h]
                continue
            png = _prepare_image(img_bytes)
            if png is None:
                continue
            from PIL import Image as _PILImage
            with _PILImage.open(io.BytesIO(png)) as im:
                area = im.width * im.height
            seen_hashes[h] = path
            unique_candidates.append((area, path, png))
    
    if not unique_candidates:
        return md
    
    # Sort by area desc, apply limit
    unique_candidates.sort(key=lambda x: x[0], reverse=True)
    to_process = unique_candidates[:OCR_MAX_IMAGES]
    skipped = unique_candidates[OCR_MAX_IMAGES:]
    
    # Run OCR
    ocr_results = _run_ocr_batch([(path, png) for _, path, png in to_process])
    
    # Build path -> block map
    path_blocks: dict[str, str] = {}
    for area, path, png in to_process:
        path_blocks[path] = ocr_results.get(path, "")
    for _, path, png in skipped:
        path_blocks[path] = "\n> *[Изображение пропущено: превышен лимит]*\n"
    for dup_path, primary_path in aliases.items():
        path_blocks[dup_path] = path_blocks.get(primary_path, "")
    
    # Insert into markdown: after each "## Slide N" block
    lines = md.split("\n")
    result_lines = []
    current_slide = 0
    for line in lines:
        m = re.match(r"^## Slide (\d+)$", line.strip())
        if m:
            # End of previous slide: insert its images
            if current_slide > 0 and current_slide in by_slide:
                for x, y, path, img_bytes in by_slide[current_slide]:
                    block = path_blocks.get(path, "")
                    if block:
                        result_lines.append(block)
            current_slide = int(m.group(1))
        result_lines.append(line)
    # Last slide
    if current_slide > 0 and current_slide in by_slide:
        for x, y, path, img_bytes in by_slide[current_slide]:
            block = path_blocks.get(path, "")
            if block:
                result_lines.append(block)
    
    return "\n".join(result_lines)


# ===================== Legacy (DOC/PPT) =====================

_LEGACY_MSG = (
    "Legacy binary format '{ext}' is not supported. "
    "Please convert to DOCX (Word) or PPTX (PowerPoint) and try again."
)


# ===================== Entry point =====================

def process_office(raw: bytes, filename: str, elevated: bool = False) -> dict:
    """Office-ветка: DOCX/PPTX -> markdown + OCR картинок. DOC/PPT -> 415.

    Превышение любого лимита (размер файла / слайды PPTX / символы) -> 413
    (truncate убран). Лимиты — docparse/limits.py (обычные / elevated).

    Возвращает {"status": int, "chunks": list|None, "hint": str|None}.
    """
    t_start = time.time()
    ext = os.path.splitext(filename or "")[1].lower()
    size_mb = len(raw) / (1024 * 1024)
    log.info(
        "OFFICE REQ  file=%s  ext=%s  size=%.2fMB  ocr=%s  elevated=%s",
        filename, ext, size_mb, OCR_IMAGES, elevated,
    )

    lim = limits_mod.get_limits("office", elevated)
    max_file_mb = lim["max_file_mb"]
    max_chars = lim["max_chars"]
    max_slides = lim["max_slides"]

    if size_mb > max_file_mb:
        msg = (f"file too large: {size_mb:.1f}MB > limit {max_file_mb}MB "
               f"(env OFFICE_MAX_FILE_MB" + ("; elevated" if elevated else "") + ")")
        log.error("OFFICE LIMIT  file=%s  %s", filename, msg)
        return {
            "status": 413,
            "chunks": [{"page_content": f"[OFFICE PARSE ERROR] {msg}",
                         "metadata": {"source": filename, "page": 0,
                                       "error": True, "limit": "OFFICE_MAX_FILE_MB"}}],
            "hint": None,
        }

    if ext in (".doc", ".ppt"):
        msg = _LEGACY_MSG.format(ext=ext)
        log.info("OFFICE LEGACY  file=%s  %s", filename, msg)
        return {
            "status": 415,
            "chunks": [{"page_content": f"[OFFICE PARSE ERROR] {msg}",
                         "metadata": {"source": filename, "page": 0,
                                       "error": True, "legacy": True}}],
            "hint": None,
        }

    try:
        if ext == ".docx":
            # Parse text + get rels for image resolution
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                rels = _rels_map(z, "word/_rels/document.xml.rels")
            md, _ = parse_docx(raw, max_chars=max_chars)
            # OCR: replace {{IMG:rId}} placeholders
            md = _ocr_docx(raw, md, rels)
        elif ext == ".pptx":
            md = parse_pptx(raw, max_slides=max_slides, max_chars=max_chars)
            # OCR: insert image blocks after slides
            md = _ocr_pptx(raw, md)
        else:
            msg = f"Unsupported office format: '{ext}'"
            return {"status": 415, "chunks": None, "hint": msg}
    except OfficeLimitError as e:
        log.error("OFFICE LIMIT  file=%s  %s", filename, e)
        return {
            "status": 413,
            "chunks": [{"page_content": f"[OFFICE PARSE ERROR] {e}",
                         "metadata": {"source": filename, "page": 0, "error": True}}],
            "hint": None,
        }
    except zipfile.BadZipFile:
        msg = f"Invalid {ext[1:].upper()} file (not a ZIP archive)"
        log.error("OFFICE BADZIP  file=%s  %s", filename, msg)
        return {
            "status": 400,
            "chunks": [{"page_content": f"[OFFICE PARSE ERROR] {msg}",
                         "metadata": {"source": filename, "page": 0, "error": True}}],
            "hint": None,
        }
    except ET.ParseError as e:
        msg = f"XML parse error in {ext}: {e}"
        log.error("OFFICE XML  file=%s  %s", filename, msg)
        return {
            "status": 400,
            "chunks": [{"page_content": f"[OFFICE PARSE ERROR] {msg}",
                         "metadata": {"source": filename, "page": 0, "error": True}}],
            "hint": None,
        }
    except ValueError as e:
        msg = str(e)
        log.error("OFFICE VALUE  file=%s  %s", filename, msg)
        return {
            "status": 400,
            "chunks": [{"page_content": f"[OFFICE PARSE ERROR] {msg}",
                         "metadata": {"source": filename, "page": 0, "error": True}}],
            "hint": None,
        }
    except Exception as e:
        msg = f"parse exception: {type(e).__name__}: {e}"
        log.exception("OFFICE EXCEPTION  file=%s", filename)
        return {
            "status": 500,
            "chunks": [{"page_content": f"[OFFICE PARSE ERROR] {msg}",
                         "metadata": {"source": filename, "page": 0, "error": True}}],
            "hint": None,
        }

    try:
        tok = _token_count(md)
    except Exception:
        tok = max(len(md) // 4, 1)

    log.info(
        "OFFICE DONE  file=%s  ext=%s  chars=%d  tokens=%d  ocr=%s  time=%.2fs",
        filename, ext, len(md), tok, OCR_IMAGES, time.time() - t_start,
    )
    return {
        "status": 200,
        "chunks": [{
            "page_content": md,
            "metadata": {
                "source": filename,
                "page": 0,
                "office": True,
                "format": ext[1:],
                "token_count": tok,
                "chars": len(md),
                "ocr_images": OCR_IMAGES,
            },
        }],
        "hint": None,
    }
