import os, re, tempfile
from flask import Flask, request, send_file, render_template_string

from pypdf import PdfReader, PdfWriter
from pypdf._page import PageObject
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch

from pdf2image import convert_from_path
import pytesseract

VERSION = "2025-12-31.flask.v5.ocr-columns"

HTML = """
<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>BOM → DD1750</title>
  <style>
    body{font-family:system-ui,-apple-system,Segoe UI,Roboto,Arial,sans-serif;max-width:980px;margin:40px auto;padding:0 16px}
    .box{border:1px solid #ddd;border-radius:10px;padding:18px;margin:16px 0}
    label{display:block;margin:10px 0 4px}
    input,select{padding:8px;width:100%}
    button{padding:10px 14px;border:0;border-radius:8px;background:#111;color:#fff;cursor:pointer}
    small{color:#555}
    .row{display:flex;gap:18px;flex-wrap:wrap}
    .col{flex:1;min-width:280px}
    .hint{background:#f7f7f7;border-radius:8px;padding:10px;margin-top:10px}
  </style>
</head>
<body>
  <h2>BOM → DD1750</h2>
  <p><small>Version: {{version}}</small></p>

  <div class="box">
    <form method="post" action="/generate" enctype="multipart/form-data">
      <div class="row">
        <div class="col">
          <label>BOM (PDF)</label>
          <input type="file" name="bom" accept=".pdf" required>
        </div>
        <div class="col">
          <label>Blank DD1750 template (PDF)</label>
          <input type="file" name="template" accept=".pdf" required>
        </div>
      </div>

      <div class="row">
        <div class="col">
          <label>Label under description</label>
          <select name="label">
            <option value="NSN" selected>NSN</option>
            <option value="SN">SN</option>
          </select>
        </div>
        <div class="col">
          <label>Start parsing BOM at page (0-based)</label>
          <input type="number" name="start_page" value="0" min="0">
        </div>
        <div class="col">
          <label>OCR DPI</label>
          <input type="number" name="dpi" value="250" min="150" max="450">
        </div>
      </div>

      <div class="hint">
        <small><b>Accuracy mode:</b> This build uses OCR-by-columns (description/material/OH QTY) to avoid the “only a few items” issue and prevent insane quantities.
        It’s slower than text-extraction, but much more consistent across BOM formats.</small>
      </div>

      <button type="submit">Generate DD1750</button>
    </form>
  </div>
</body>
</html>
"""

app = Flask(__name__)

DIGITS_RE = re.compile(r"^\d{7,12}$")
LV_RE = re.compile(r"^[A-Z]$")

def ocr_words(image, dpi: int):
    # OCR to word-level boxes
    data = pytesseract.image_to_data(image, output_type=pytesseract.Output.DICT)
    n = len(data["text"])
    words = []
    for i in range(n):
        txt = (data["text"][i] or "").strip()
        if not txt:
            continue
        x, y, w, h = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
        conf = float(data["conf"][i]) if data["conf"][i] not in ("-1", "", None) else -1.0
        words.append({"t": txt, "x": x, "y": y, "w": w, "h": h, "conf": conf})
    return words

def group_rows(words, row_tol=8):
    # Group words by baseline y into rows
    words = sorted(words, key=lambda w: (w["y"], w["x"]))
    rows = []
    for w in words:
        placed = False
        for r in rows:
            if abs(w["y"] - r["y"]) <= row_tol:
                r["words"].append(w)
                r["y"] = (r["y"] + w["y"]) / 2
                placed = True
                break
        if not placed:
            rows.append({"y": w["y"], "words": [w]})
    for r in rows:
        r["words"].sort(key=lambda w: w["x"])
        r["text"] = " ".join(w["t"] for w in r["words"])
    return rows

def extract_items_ocr_columns(pdf_path: str, start_page: int, dpi: int):
    # Convert pages to images
    images = convert_from_path(pdf_path, dpi=dpi, first_page=start_page+1)
    items = []
    cur = {"desc": None, "mat": None, "qty": None}

    def flush():
        nonlocal cur
        if cur["desc"] and cur["mat"] and cur["qty"] is not None:
            if 0 < cur["qty"] <= 999:
                items.append({"desc": cur["desc"], "mat": cur["mat"], "qty": cur["qty"]})
        cur = {"desc": None, "mat": None, "qty": None}

    for img in images:
        w_img, h_img = img.size

        # Column x-bounds as ratios (works across page sizes)
        # Tuned for typical Army BOM table layout: LV | Description | ... | Material-ish | ... | OH QTY far right
        x_lv_max = int(w_img * 0.08)
        x_desc_min, x_desc_max = int(w_img * 0.09), int(w_img * 0.60)
        x_mat_min, x_mat_max = int(w_img * 0.09), int(w_img * 0.35)  # material often appears near left under Description header
        x_qty_min = int(w_img * 0.88)

        words = ocr_words(img, dpi)
        # Drop obvious header clutter by y (top header area often)
        rows = group_rows([wd for wd in words if wd["y"] > int(h_img*0.10)])

        for r in rows:
            # Detect LV row start
            lv_tokens = [wd["t"] for wd in r["words"] if wd["x"] <= x_lv_max and len(wd["t"])==1 and wd["t"].isalpha()]
            if lv_tokens:
                flush()
                continue

            # Qty from far right; take the last digits token in that region
            qty_tokens = [wd["t"] for wd in r["words"] if wd["x"] >= x_qty_min]
            qty_val = None
            for tok in reversed(qty_tokens):
                tok2 = re.sub(r"\D", "", tok)
                if tok2.isdigit():
                    qty_val = int(tok2)
                    break
            if qty_val is not None:
                # ignore 0s here; we'll filter later
                if 0 <= qty_val <= 999:
                    cur["qty"] = qty_val

            # Material number: digits-only token anywhere in description-ish area (BOM shows material under Description header)
            if cur["mat"] is None:
                mat_candidates = []
                for wd in r["words"]:
                    if x_desc_min <= wd["x"] <= x_desc_max:
                        tok = re.sub(r"\D", "", wd["t"])
                        if DIGITS_RE.match(tok):
                            mat_candidates.append(tok)
                if mat_candidates:
                    # take first
                    cur["mat"] = mat_candidates[0]

            # Description: first non-header row text in description column
            if cur["desc"] is None:
                desc_words = [wd for wd in r["words"] if x_desc_min <= wd["x"] <= x_desc_max]
                if desc_words:
                    txt = " ".join(wd["t"] for wd in desc_words)
                    u = txt.upper()
                    # skip header-like rows
                    if any(h in u for h in ["DESCRIPTION", "LV", "WTY", "ARC", "CIIC", "SCMC", "OH", "QTY", "AUTH"]):
                        continue
                    txt = re.sub(r"\s{2,}", " ", txt).strip()
                    # avoid grabbing column junk (single codes)
                    if len(txt) >= 4 and not DIGITS_RE.match(re.sub(r"\D","",txt)):
                        cur["desc"] = txt[:90]

        flush()

    # Filter qty>0, de-dup
    out=[]
    seen=set()
    for it in items:
        if it["qty"] <= 0:
            continue
        key=(it["desc"], it["mat"], it["qty"])
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out

def paginate(items, per_page=18):
    return [items[i:i+per_page] for i in range(0, len(items), per_page)] or [[]]

def make_overlay(pages, label="NSN"):
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
    c = canvas.Canvas(tmp.name, pagesize=letter)

    x_box_center = 1.10*inch
    x_contents_left = 1.62*inch
    x_uoi_center = 6.18*inch
    x_init_center = 7.05*inch
    x_spares_center = 7.83*inch
    x_total_center = 8.58*inch

    top = 6.55*inch
    bottom = 1.06*inch
    per_page = 18
    row_h = (top-bottom)/per_page

    for rows in pages:
        y = top - row_h/2.0
        for idx, it in enumerate(rows, start=1):
            # box number (centered)
            c.setFont("Helvetica", 9)
            s = str(idx)
            c.drawString(x_box_center - c.stringWidth(s,"Helvetica",9)/2, y-3, s)

            # contents
            c.setFont("Helvetica", 9)
            c.drawString(x_contents_left, y+2, it["desc"])
            c.setFont("Helvetica", 8)
            c.drawString(x_contents_left, y-10, f"{label}: {it['mat']}")

            # unit of issue, quantities (centered)
            c.setFont("Helvetica", 9)
            unit = "EA"
            c.drawString(x_uoi_center - c.stringWidth(unit,"Helvetica",9)/2, y-3, unit)

            q = str(it["qty"])
            c.drawString(x_init_center - c.stringWidth(q,"Helvetica",9)/2, y-3, q)
            z = "0"
            c.drawString(x_spares_center - c.stringWidth(z,"Helvetica",9)/2, y-3, z)
            c.drawString(x_total_center - c.stringWidth(q,"Helvetica",9)/2, y-3, q)

            y -= row_h

        c.showPage()

    c.save()
    return tmp.name

def merge_with_template(template_pdf: str, overlay_pdf: str, out_pdf: str):
    tpl = PdfReader(template_pdf)
    ov = PdfReader(overlay_pdf)
    writer = PdfWriter()
    base = tpl.pages[0]
    for ovp in ov.pages:
        merged = PageObject.create_blank_page(width=base.mediabox.width, height=base.mediabox.height)
        merged.merge_page(base)
        merged.merge_page(ovp)
        writer.add_page(merged)
    with open(out_pdf, "wb") as f:
        writer.write(f)

@app.get("/")
def home():
    return render_template_string(HTML, version=VERSION)

@app.post("/generate")
def generate():
    bom = request.files.get("bom")
    template = request.files.get("template")
    if not bom or not template:
        return "Missing files", 400

    label = request.form.get("label", "NSN")
    start_page = int(request.form.get("start_page", "0") or "0")
    dpi = int(request.form.get("dpi", "250") or "250")

    with tempfile.TemporaryDirectory() as td:
        bom_path = os.path.join(td, "bom.pdf")
        tpl_path = os.path.join(td, "template.pdf")
        bom.save(bom_path)
        template.save(tpl_path)

        items = extract_items_ocr_columns(bom_path, start_page=start_page, dpi=dpi)
        # enforce rule: drop qty=0
        items = [it for it in items if it["qty"] > 0]

        pages = paginate(items, per_page=18)
        overlay = make_overlay(pages, label=label)

        out_pdf = os.path.join(td, "DD1750_OUTPUT.pdf")
        merge_with_template(tpl_path, overlay, out_pdf)

        return send_file(out_pdf, as_attachment=True, download_name="DD1750_OUTPUT.pdf", mimetype="application/pdf")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port)
