"""Auto-generate a reimbursement claim PDF.

This PDF is the FINAL PAYMENT DOCUMENT sent to Accounts.

Layout:
  * Page 1  — cover: claimant name/email, claim title, date range, grand
              total, and a summary table of every expense line (type, payment
              method, comment and number of bills included).
  * Page 2+ — every bill of every line, in position order. Each page is
              labelled "Entry 2 · Bill 3 of 5" with the line's date, amount,
              type, payment method, description and comment. PDF bills are
              rasterized (via pypdfium2) so every page in the output is an
              image — a multi-page source PDF becomes one image per page.

Only Pillow / pypdfium2 / reportlab are used (all already available via the
existing dependency tree), so there are no new system-level requirements.
"""
import io
import logging

import pypdfium2 as pdfium
from PIL import Image
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

logger = logging.getLogger(__name__)

PAGE_W, PAGE_H = A4                  # points (595 x 842)
MARGIN = 18 * mm
GREEN = (0.051, 0.239, 0.129)        # #0d3d21
GREY = (0.39, 0.45, 0.50)            # #64748b
LINE = (0.886, 0.91, 0.941)          # #e2e8f0


def _safe(text):
    """Standard PDF fonts only cover Latin-1; swap anything else for '?' so
    the text never turns into black boxes."""
    return str(text or "").encode("latin-1", "replace").decode("latin-1")


def _type_label(it):
    return "Online" if (it.get("payment_type") or "office").lower() == "online" else "Office"


def _money(v):
    try:
        return "Rs. {:,.2f}".format(float(v or 0))
    except (TypeError, ValueError):
        return "Rs. 0.00"


def _bill_to_images(content: bytes, mimetype: str, filename: str = ""):
    """Return a list of PIL images for one bill.

    Images -> a single-element list. PDFs -> one image per page (rasterized
    at ~150 DPI). Returns [] if the bytes can't be decoded.
    """
    mimetype = (mimetype or "").lower()
    name = (filename or "").lower()
    is_pdf = "pdf" in mimetype or name.endswith(".pdf")

    if is_pdf:
        try:
            pdf = pdfium.PdfDocument(content)
            images = []
            for i in range(len(pdf)):
                page = pdf[i]
                # scale 2.0 ~ 144 DPI, good enough for receipts
                bitmap = page.render(scale=2.0)
                images.append(bitmap.to_pil().convert("RGB"))
            pdf.close()
            return images
        except Exception as e:
            logger.error(f"Failed to rasterize PDF bill {filename}: {e}")
            return []

    try:
        img = Image.open(io.BytesIO(content))
        img.load()
        return [img.convert("RGB")]
    except Exception as e:
        logger.error(f"Failed to open image bill {filename}: {e}")
        return []


def _draw_image_fit(c, img, x, y_top, max_w, max_h):
    """Draw a PIL image inside the box (x, y_top-max_h)..(x+max_w, y_top),
    preserving aspect ratio and top-centering it."""
    iw, ih = img.size
    if iw <= 0 or ih <= 0:
        return
    scale = min(max_w / iw, max_h / ih)
    w, h = iw * scale, ih * scale
    draw_x = x + (max_w - w) / 2
    draw_y = y_top - h
    c.drawImage(ImageReader(img), draw_x, draw_y, width=w, height=h,
                preserveAspectRatio=True, anchor='n')


def _wrap(c, text, font, size, max_w):
    """Greedy word-wrap; returns a list of lines that fit max_w points."""
    words = (text or "").split()
    if not words:
        return [""]
    lines, cur = [], words[0]
    for w in words[1:]:
        if c.stringWidth(cur + " " + w, font, size) <= max_w:
            cur += " " + w
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


def build_claim_pdf(claim: dict, items: list) -> bytes:
    """Build the claim PDF.

    `claim`: {title, user_name, user_email, date_from, date_to, total_amount,
              created_at} (strings/numbers, pre-formatted dates fine).
    `items`: list of {sn, item_date, description, amount, payment_type,
              payment_method, comment,
              bills: [{position, content, mimetype, filename}]}.
              `bills` must already be in position order (1..5).
    Returns the PDF as bytes.
    """
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    content_w = PAGE_W - 2 * MARGIN

    # ---------------- Cover page ----------------
    y = PAGE_H - MARGIN

    c.setFillColorRGB(*GREEN)
    c.setFont("Helvetica-Bold", 20)
    c.drawString(MARGIN, y - 6, "Reimbursement Claim")
    y -= 28
    c.setStrokeColorRGB(*LINE)
    c.setLineWidth(1)
    c.line(MARGIN, y, PAGE_W - MARGIN, y)
    y -= 26

    def field(label, value):
        nonlocal y
        c.setFont("Helvetica", 9)
        c.setFillColorRGB(*GREY)
        c.drawString(MARGIN, y, label.upper())
        c.setFont("Helvetica-Bold", 12)
        c.setFillColorRGB(0.118, 0.161, 0.231)  # #1e293b
        for line in _wrap(c, str(value or "-"), "Helvetica-Bold", 12, content_w):
            y -= 15
            c.drawString(MARGIN, y, line)
        y -= 16

    field("Claimant", f"{claim.get('user_name') or claim.get('user_email') or '-'}")
    field("Email", claim.get('user_email', '-'))
    field("Claim Title", claim.get('title', '-'))
    field("Period", f"{claim.get('date_from', '')}  to  {claim.get('date_to', '')}")
    field("Number of Entries", str(len(items)))
    field("Number of Bills", str(sum(len(it.get('bills') or []) for it in items)))
    field("Total Amount", _money(claim.get('total_amount')))

    # Summary table heading
    y -= 6
    c.setFillColorRGB(*GREEN)
    c.setFont("Helvetica-Bold", 12)
    c.drawString(MARGIN, y, "Expense Summary")
    y -= 18

    # Column layout: SN | Date | Description | Type | Amount
    col_sn = MARGIN
    col_date = MARGIN + 30
    col_desc = MARGIN + 100
    col_type = PAGE_W - MARGIN - 130
    col_amt_right = PAGE_W - MARGIN
    row_h = 16

    def summary_header():
        nonlocal y
        c.setFillColorRGB(0.94, 0.96, 0.95)
        c.rect(MARGIN, y - 4, content_w, row_h, fill=1, stroke=0)
        c.setFillColorRGB(*GREEN)
        c.setFont("Helvetica-Bold", 9)
        c.drawString(col_sn + 2, y, "SN")
        c.drawString(col_date, y, "Date")
        c.drawString(col_desc, y, "Description")
        c.drawString(col_type, y, "Type")
        c.drawRightString(col_amt_right - 2, y, "Amount")
        y -= row_h

    summary_header()
    c.setFont("Helvetica", 9)
    for it in items:
        if y < MARGIN + 40:                      # spill to a new page
            c.showPage()
            y = PAGE_H - MARGIN
            summary_header()
            c.setFont("Helvetica", 9)
        desc_lines = _wrap(c, _safe(it.get('description') or '-'), "Helvetica", 9,
                           col_type - col_desc - 8)
        c.setFillColorRGB(0.2, 0.25, 0.3)
        c.drawString(col_sn + 2, y, str(it.get('sn', '')))
        c.drawString(col_date, y, str(it.get('item_date', '')))
        c.drawString(col_desc, y, desc_lines[0])
        c.drawString(col_type, y, _type_label(it))
        c.drawRightString(col_amt_right - 2, y, _money(it.get('amount')))
        # extra wrapped description lines
        for extra in desc_lines[1:]:
            y -= 12
            c.drawString(col_desc, y, extra)
        # payment method, bill count and comment under the description
        detail = []
        if (it.get('payment_method') or '').strip():
            detail.append(f"Method: {it.get('payment_method').strip()}")
        detail.append(f"Bills: {len(it.get('bills') or [])}")
        if (it.get('comment') or '').strip():
            detail.append(f"Comment: {it.get('comment').strip()}")
        c.setFont("Helvetica-Oblique", 8)
        c.setFillColorRGB(*GREY)
        for dl in _wrap(c, _safe("   |   ".join(detail)), "Helvetica-Oblique", 8,
                        col_amt_right - col_desc - 4):
            y -= 11
            if y < MARGIN + 20:                  # keep detail lines on the page
                c.showPage()
                y = PAGE_H - MARGIN
                c.setFont("Helvetica-Oblique", 8)
                c.setFillColorRGB(*GREY)
            c.drawString(col_desc, y, dl)
        c.setFont("Helvetica", 9)
        y -= 4
        c.setStrokeColorRGB(*LINE)
        c.line(MARGIN, y, PAGE_W - MARGIN, y)
        y -= row_h - 4

    # Grand total row
    y -= 4
    c.setFont("Helvetica-Bold", 10)
    c.setFillColorRGB(*GREEN)
    c.drawString(col_desc, y, "TOTAL")
    c.drawRightString(col_amt_right - 2, y, _money(claim.get('total_amount')))

    # ---------------- Bill pages ----------------
    # One section per line; inside it every bill in position order.
    for it in items:
        bills = sorted(it.get('bills') or [], key=lambda b: b.get('position') or 0)
        total_bills = len(bills)
        if not bills:
            c.showPage()
            yb = _bill_header(c, it, content_w, bill_no=0, bill_total=0)
            c.setFont("Helvetica-Oblique", 10)
            c.setFillColorRGB(*GREY)
            c.drawString(MARGIN, yb - 30, "No bill attached")
            continue
        for b in bills:
            imgs = _bill_to_images(b.get('content') or b'',
                                   b.get('mimetype'),
                                   b.get('filename'))
            bill_no = b.get('position') or 1
            if not imgs:
                # No decodable image — still emit a page noting the attachment.
                c.showPage()
                yb = _bill_header(c, it, content_w, bill_no, total_bills)
                c.setFont("Helvetica-Oblique", 10)
                c.setFillColorRGB(*GREY)
                c.drawString(MARGIN, yb - 30,
                             _safe(f"Attached bill: {b.get('filename') or 'file'} "
                                   f"(preview unavailable)"))
                continue
            for page_idx, img in enumerate(imgs):
                c.showPage()
                yb = _bill_header(c, it, content_w, bill_no, total_bills,
                                  page_no=page_idx + 1, page_total=len(imgs))
                _draw_image_fit(c, img, MARGIN, yb - 12, content_w, yb - 12 - MARGIN)

    c.showPage()
    c.save()
    return buf.getvalue()


def _bill_header(c, it, content_w, bill_no, bill_total, page_no=1, page_total=1):
    """Draw the per-bill header at the top of a bill page:
    "Entry 2 · Bill 3 of 5", then date / amount / type / method, description
    and comment. Returns the y coordinate just below the header."""
    y = PAGE_H - MARGIN
    c.setFillColorRGB(*GREEN)
    c.setFont("Helvetica-Bold", 13)
    if bill_total:
        label = f"Entry {it.get('sn', '')} \u00b7 Bill {bill_no} of {bill_total}"
    else:
        label = f"Entry {it.get('sn', '')}"
    if page_total > 1:
        label += f"  (page {page_no} of {page_total})"
    c.drawString(MARGIN, y - 4, label)
    y -= 20
    c.setFont("Helvetica", 9)
    c.setFillColorRGB(*GREY)
    meta = (f"Date: {it.get('item_date', '')}    Amount: {_money(it.get('amount'))}"
            f"    Type: {_type_label(it)}")
    method = (it.get('payment_method') or '').strip()
    if method:
        meta += f"    Method: {method}"
    for line in _wrap(c, _safe(meta), "Helvetica", 9, content_w):
        c.drawString(MARGIN, y, line)
        y -= 12
    y -= 2
    desc = it.get('description')
    if desc:
        for line in _wrap(c, _safe(f"Description: {desc}"), "Helvetica", 9, content_w):
            c.drawString(MARGIN, y, line)
            y -= 12
    comment = (it.get('comment') or '').strip()
    if comment:
        for line in _wrap(c, _safe(f"Comment: {comment}"), "Helvetica", 9, content_w):
            c.drawString(MARGIN, y, line)
            y -= 12
    y -= 4
    c.setStrokeColorRGB(*LINE)
    c.setLineWidth(1)
    c.line(MARGIN, y, PAGE_W - MARGIN, y)
    return y - 8
