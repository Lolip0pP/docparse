"""Unit tests for office.py — DOCX/PPTX parsing + image extraction + OCR pipeline."""
import sys, os, io, json, base64, hashlib, re, zipfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Test 1: _prepare_image
print("=" * 60)
print("TEST 1: _prepare_image")
from docparse.office import _prepare_image, _MIN_IMG_DIM, _MAX_ASPECT_RATIO
from PIL import Image, ImageDraw

# 1a: Normal image (gradients, 400x300) should pass
img = Image.new("RGB", (400, 300), (128, 128, 128))
draw = ImageDraw.Draw(img)
for i in range(400):
    draw.line([(i, 0), (i, 300)], fill=(i % 256, (i * 2) % 256, (i * 3) % 256))
buf = io.BytesIO()
img.save(buf, format="PNG")
result = _prepare_image(buf.getvalue())
assert result is not None, "Normal image should pass"
print(f"  1a PASS: 400x300 gradient -> {len(result)} bytes PNG")

# 1b: Small image (50x50) should be filtered
img_small = Image.new("RGB", (50, 50), (200, 100, 50))
draw = ImageDraw.Draw(img_small)
for i in range(50):
    draw.line([(i, 0), (i, 50)], fill=(i*5 % 256, 50, 100))
buf = io.BytesIO()
img_small.save(buf, format="PNG")
result = _prepare_image(buf.getvalue())
assert result is None, "Small image should be filtered"
print(f"  1b PASS: 50x50 -> filtered (min={_MIN_IMG_DIM}px)")

# 1c: Thin image (1000x10) should be filtered (aspect > 10)
img_thin = Image.new("RGB", (1000, 10), (100, 100, 100))
draw = ImageDraw.Draw(img_thin)
for i in range(1000):
    draw.point((i, 5), fill=(i % 256, 100, 200))
buf = io.BytesIO()
img_thin.save(buf, format="PNG")
result = _prepare_image(buf.getvalue())
assert result is None, "Thin image should be filtered"
print(f"  1c PASS: 1000x10 -> filtered (aspect>{_MAX_ASPECT_RATIO})")

# 1d: Solid color image should be filtered
img_flat = Image.new("RGB", (500, 500), (255, 0, 0))
buf = io.BytesIO()
img_flat.save(buf, format="PNG")
result = _prepare_image(buf.getvalue())
assert result is None, "Solid color should be filtered"
print(f"  1d PASS: 500x500 solid red -> filtered")

# 1e: RGBA with transparency -> white background
img_rgba = Image.new("RGBA", (300, 300), (0, 0, 0, 0))
draw = ImageDraw.Draw(img_rgba)
draw.rectangle([50, 50, 250, 250], fill=(255, 0, 0, 255))
for i in range(50, 250):
    draw.line([(i, 50), (i, 250)], fill=(i % 256, 0, 0, 255))
buf = io.BytesIO()
img_rgba.save(buf, format="PNG")
result = _prepare_image(buf.getvalue())
assert result is not None, "RGBA image should pass"
# Check it's RGB (not RGBA)
with Image.open(io.BytesIO(result)) as rimg:
    assert rimg.mode == "RGB", f"Expected RGB, got {rimg.mode}"
print(f"  1e PASS: 300x300 RGBA -> RGB PNG ({len(result)} bytes)")

# 1f: EMF/WMF (unreadable by PIL) -> None
result = _prepare_image(b"EMF_HEADER_GARBAGE_DATA" * 100)
assert result is None, "Unreadable format should return None"
print(f"  1f PASS: EMF garbage -> None")

# 1g: JPEG input -> PNG output
img_jpg = Image.new("RGB", (400, 300), (50, 100, 200))
draw = ImageDraw.Draw(img_jpg)
for i in range(400):
    draw.line([(i, 0), (i, 300)], fill=(i % 256, (i+50) % 256, 0))
buf = io.BytesIO()
img_jpg.save(buf, format="JPEG", quality=90)
result = _prepare_image(buf.getvalue())
assert result is not None, "JPEG should be converted"
# Check PNG header
assert result[:8] == b"\x89PNG\r\n\x1a\n", "Should be PNG"
print(f"  1g PASS: JPEG 400x300 -> PNG ({len(result)} bytes)")

print(f"TEST 1: ALL PASS\n")

# Test 2: _rels_map
print("=" * 60)
print("TEST 2: _rels_map")
from docparse.office import _rels_map

# Create a fake DOCX with rels
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as zf:
    zf.writestr("word/document.xml", "<w:document></w:document>")
    zf.writestr("word/_rels/document.xml.rels", """<?xml version="1.0"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="image" Target="media/image1.png"/>
  <Relationship Id="rId2" Type="image" Target="media/image2.png"/>
</Relationships>""")
    zf.writestr("word/media/image1.png", b"fake1")
    zf.writestr("word/media/image2.png", b"fake2")
buf.seek(0)

zf = zipfile.ZipFile(buf)
rels = _rels_map(zf, "word/_rels/document.xml.rels")
assert rels["rId1"] == "word/media/image1.png", f"Got {rels.get('rId1')}"
assert rels["rId2"] == "word/media/image2.png", f"Got {rels.get('rId2')}"
print(f"  2a PASS: rels_map -> {rels}")

# Absolute target
buf2 = io.BytesIO()
with zipfile.ZipFile(buf2, "w") as zf:
    zf.writestr("word/_rels/document.xml.rels", """<?xml version="1.0"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="image" Target="/word/media/image1.png"/>
</Relationships>""")
buf2.seek(0)
zf2 = zipfile.ZipFile(buf2)
rels2 = _rels_map(zf2, "word/_rels/document.xml.rels")
assert rels2["rId1"] == "word/media/image1.png", f"Got {rels2.get('rId1')}"
print(f"  2b PASS: absolute target -> {rels2['rId1']}")
print(f"TEST 2: ALL PASS\n")

# Test 3: _extract_docx_images (real file)
print("=" * 60)
print("TEST 3: _extract_docx_images (real file)")
from docparse.office import _extract_docx_images

with open("/data/projects/docparse-docker/tests_office/Планирование четвёртого поколения.docx", "rb") as f:
    docx_raw = f.read()

images = _extract_docx_images(docx_raw)
print(f"  Extracted {len(images)} images")
assert len(images) == 5, f"Expected 5, got {len(images)}"
for para_idx, path, img_bytes in images:
    h = hashlib.sha256(img_bytes).hexdigest()[:8]
    print(f"    para={para_idx}  path={path}  size={len(img_bytes)//1024}KB  hash={h}")
print(f"TEST 3: ALL PASS\n")

# Test 4: _extract_pptx_images (real file)
print("=" * 60)
print("TEST 4: _extract_pptx_images (real file)")
from docparse.office import _extract_pptx_images

with open("/data/projects/docparse-docker/tests_office/document.pptx", "rb") as f:
    pptx_raw = f.read()

images = _extract_pptx_images(pptx_raw)
print(f"  Extracted {len(images)} images")
# Count by type
from collections import Counter
types = Counter()
for sn, si, path, ib, x, y in images:
    ext = path.rsplit(".", 1)[-1].lower()
    types[ext] += 1
print(f"  By type: {dict(types)}")
# Check positions
for sn, si, path, ib, x, y in images[:5]:
    print(f"    slide={sn} shape={si} path={path} x={x} y={y} size={len(ib)//1024}KB")
print(f"TEST 4: ALL PASS\n")

# Test 5: parse_docx (real file, OCR disabled)
print("=" * 60)
print("TEST 5: parse_docx (real file)")
os.environ["OCR_IMAGES"] = "0"
import importlib
import docparse.office as office_mod
importlib.reload(office_mod)

md, img_map = office_mod.parse_docx(docx_raw)
print(f"  Markdown: {len(md)} chars")
print(f"  First 200 chars: {md[:200]}")
# Check for IMG placeholders
placeholders = re.findall(r"\{\{IMG:(rId\d+)\}\}", md)
print(f"  IMG placeholders: {len(placeholders)}")
assert len(placeholders) > 0, "Should have IMG placeholders"
print(f"TEST 5: ALL PASS\n")

# Test 6: parse_pptx (real file)
print("=" * 60)
print("TEST 6: parse_pptx (real file)")
md = office_mod.parse_pptx(pptx_raw)
print(f"  Markdown: {len(md)} chars")
slides = re.findall(r"^## Slide (\d+)$", md, re.MULTILINE)
print(f"  Slides: {len(slides)}")
print(f"  First 300 chars: {md[:300]}")
assert len(slides) > 0, "Should have slide headers"
print(f"TEST 6: ALL PASS\n")

# Test 7: process_office (OCR disabled, both files)
print("=" * 60)
print("TEST 7: process_office (OCR disabled)")
result = office_mod.process_office(docx_raw, "test.docx")
assert result["status"] == 200, f"Expected 200, got {result['status']}"
content = result["chunks"][0]["page_content"]
print(f"  DOCX: {len(content)} chars")
assert "[OFFICE PARSE ERROR]" not in content

result2 = office_mod.process_office(pptx_raw, "test.pptx")
assert result2["status"] == 200, f"Expected 200, got {result2['status']}"
content2 = result2["chunks"][0]["page_content"]
print(f"  PPTX: {len(content2)} chars")
assert "[OFFICE PARSE ERROR]" not in content2
print(f"TEST 7: ALL PASS\n")

# Test 8: process_office legacy formats
print("=" * 60)
print("TEST 8: process_office (legacy .doc/.ppt)")
result = office_mod.process_office(b"fake", "test.doc")
assert result["status"] == 415
assert "Legacy" in result["chunks"][0]["page_content"]
result = office_mod.process_office(b"fake", "test.ppt")
assert result["status"] == 415
print(f"  .doc -> 415 PASS")
print(f"  .ppt -> 415 PASS")

# Unsupported format
result = office_mod.process_office(b"fake", "test.ods")
assert result["status"] == 415
print(f"  .ods -> 415 PASS")
print(f"TEST 8: ALL PASS\n")

# Test 9: process_office bad zip
print("=" * 60)
print("TEST 9: process_office (bad zip)")
result = office_mod.process_office(b"not a zip file at all", "test.docx")
assert result["status"] == 400, f"Expected 400, got {result['status']}"
print(f"  bad zip -> 400 PASS")
print(f"TEST 9: ALL PASS\n")

# Test 10: OCR image preparation pipeline (mock vllm_chat)
print("=" * 60)
print("TEST 10: OCR pipeline (mock vllm_chat)")
os.environ["OCR_IMAGES"] = "1"
os.environ["OCR_WORKERS"] = "2"
os.environ["OCR_MAX_IMAGES"] = "100"
importlib.reload(office_mod)

# Mock vllm_chat to avoid real API calls
original_vllm_chat = None
call_count = [0]

def mock_vllm_chat(data_url, task_prompt):
    call_count[0] += 1
    return {
        "choices": [{"message": {"content": "Mock OCR result: <x_>0.5<class_>text here<x_>1.0</x_>"},
                     "finish_reason": "stop"}]
    }, 1.0, "stop"

# Patch vllm_chat in office module's namespace (it's imported inside _run_ocr_batch)
import docparse.vllm_client as vc
original = vc.vllm_chat
vc.vllm_chat = mock_vllm_chat

# Create a test image
img = Image.new("RGB", (300, 200), (100, 150, 200))
draw = ImageDraw.Draw(img)
for i in range(300):
    draw.line([(i, 0), (i, 200)], fill=(i % 256, (i+100) % 256, 50))
buf = io.BytesIO()
img.save(buf, format="PNG")
img_bytes = buf.getvalue()

# Test _prepare_image on it
png = office_mod._prepare_image(img_bytes)
assert png is not None

# Test _run_ocr_batch
results = office_mod._run_ocr_batch([("test.png", png)])
assert "test.png" in results
block = results["test.png"]
print(f"  OCR block: {block[:100]}")
assert "Mock OCR result" in block or "test" in block
assert call_count[0] >= 1
print(f"  vllm_chat called {call_count[0]} times")
print(f"TEST 10: ALL PASS\n")

# Restore
vc.vllm_chat = original

# Test 11: OCR disabled removes placeholders
print("=" * 60)
print("TEST 11: OCR disabled -> placeholders removed")
os.environ["OCR_IMAGES"] = "0"
importlib.reload(office_mod)

rels = {"rId2": "word/media/image1.png"}
md_with_ph = "Text before\n\n{{IMG:rId2}}\n\nText after"
result_md = office_mod._ocr_docx(docx_raw, md_with_ph, rels)
assert "{{IMG:rId2}}" not in result_md, "Placeholder should be removed"
assert "Text before" in result_md
print(f"  OCR disabled: placeholders removed PASS")
print(f"  Result: {result_md[:100]}")
print(f"TEST 11: ALL PASS\n")

print("=" * 60)
print("ALL TESTS PASSED")
