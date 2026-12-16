"""Turns an invoice into a PDF (four layouts), a degraded scan, or an email body."""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from random import Random

import pypdfium2
from PIL import Image, ImageFilter
from reportlab import rl_config
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

rl_config.invariant = 1  # no timestamps or random ids inside the PDF

BUYER = "Northwind Components Ltd, 14 Foundry Lane, Sheffield S3 8DA"
SYMBOL = {"GBP": "£", "EUR": "€", "USD": "$"}


@dataclass
class Doc:
    supplier_id: str  # ground truth, never printed
    supplier_name: str
    supplier_address: str
    vat_number: str | None
    number: str
    issued: date
    due: date
    currency: str
    po_reference: str | None
    lines: list[tuple[str, Decimal, Decimal, Decimal]]  # description, qty, unit price, total
    subtotal: Decimal
    tax: Decimal
    total: Decimal
    bank: dict[str, str | None]
    credit_note: bool = False
    notes: list[str] = field(default_factory=list)


def _plain(v: Decimal) -> str:
    return f"{v:,.2f}"


def _continental(v: Decimal) -> str:
    return f"{v:,.2f}".replace(",", " ").replace(".", ",").replace(" ", ".")


def _bank_lines(bank: dict[str, str | None], labels: tuple[str, str, str]) -> list[str]:
    values = (bank["iban"], bank["sort_code"], bank["account_number"])
    return [f"{label}: {v}" for label, v in zip(labels, values, strict=True) if v]


def render_pdf(doc: Doc, layout: int, multipage: bool = False) -> bytes:
    styles = getSampleStyleSheet()
    body, small = styles["BodyText"], ParagraphStyle("s", parent=styles["BodyText"], fontSize=8)
    right = ParagraphStyle("r", parent=body, alignment=2)
    title = "Credit Note" if doc.credit_note else "Invoice"
    s, cur = SYMBOL[doc.currency], doc.currency
    story: list = []

    def p(text: str, style=body) -> None:
        story.append(Paragraph(text.replace("&", "&amp;"), style))

    if layout == 0:  # classic: symbols, ISO-like dates
        p(f"<b>{doc.supplier_name}</b>", styles["Title"])
        p(doc.supplier_address, small)
        if doc.vat_number:
            p(f"VAT No: {doc.vat_number}", small)
        p(title.upper(), styles["Heading2"])
        for k, v in [
            ("Invoice Number", doc.number),
            ("Invoice Date", doc.issued.strftime("%d %B %Y")),
            ("Due Date", doc.due.strftime("%d %B %Y")),
            ("Your PO", doc.po_reference),
            ("Currency", cur),
        ]:
            if v:
                p(f"{k}: {v}")
        p(f"Bill to: {BUYER}", small)
        head = ["Description", "Qty", "Unit Price", "Amount"]
        rows = [[d, f"{q}", f"{s}{_plain(u)}", f"{s}{_plain(t)}"] for d, q, u, t in doc.lines]
        widths, totals = [85 * mm, 20 * mm, 30 * mm, 30 * mm], ("Subtotal", "VAT", "Total Due")
        fmt = lambda v: f"{s}{_plain(v)}"  # noqa: E731
        bank = _bank_lines(doc.bank, ("IBAN", "Sort Code", "Account No"))
        grid = [("LINEBELOW", (0, 0), (-1, 0), 1, colors.black)]
    elif layout == 1:  # quantity first, boxed header, ISO dates
        p(f"{title} {doc.number}", styles["Heading1"])
        info = [
            ["From", doc.supplier_name],
            ["Address", doc.supplier_address[:70]],
            ["Tax ID", doc.vat_number or "n/a"],
            ["Date", doc.issued.isoformat()],
            ["Payment due", doc.due.isoformat()],
            ["Purchase order", doc.po_reference or "n/a"],
        ]
        story.append(
            Table(
                info,
                colWidths=[35 * mm, 130 * mm],
                style=TableStyle([("BOX", (0, 0), (-1, -1), 0.7, colors.grey)]),
            )
        )
        p(f"Customer: {BUYER}. All amounts in {cur}.", small)
        head = ["Qty", "Item", "Price", "Line total"]
        rows = [[f"{q}", d, _plain(u), _plain(t)] for d, q, u, t in doc.lines]
        widths, totals = [20 * mm, 85 * mm, 30 * mm, 30 * mm], ("Net", "Tax", "Gross total")
        fmt = _plain
        bank = _bank_lines(doc.bank, ("IBAN", "Sort/routing code", "Account number"))
        grid = [("GRID", (0, 0), (-1, -1), 0.3, colors.grey)]
    elif layout == 2:  # continental: comma decimals, dotted dates
        p(f"<b>{doc.supplier_name}</b>", right)
        p(doc.supplier_address, ParagraphStyle("sr", parent=small, alignment=2))
        p(f"{title} no. {doc.number}", styles["Heading2"])
        p(
            f"Issued {doc.issued.strftime('%d.%m.%Y')} / payable by {doc.due.strftime('%d.%m.%Y')}"
            + (f" / order ref. {doc.po_reference}" if doc.po_reference else "")
        )
        if doc.vat_number:
            p(f"VAT reg. {doc.vat_number}", small)
        p(f"To: {BUYER}", small)
        head = ["Article", "Quantity", f"Unit {cur}", f"Total {cur}"]
        rows = [[d, f"{q}", _continental(u), _continental(t)] for d, q, u, t in doc.lines]
        widths = [85 * mm, 22 * mm, 30 * mm, 30 * mm]
        totals = (f"Sum excl. VAT {cur}", f"VAT {cur}", f"Amount payable {cur}")
        fmt = _continental
        bank = _bank_lines(doc.bank, ("Bank account IBAN", "Bank code", "Bank account"))
        grid = [("LINEABOVE", (0, 1), (-1, -1), 0.2, colors.lightgrey)]
    else:  # compact dark banner, two-column header, currency codes
        banner = Table([[doc.supplier_name, title.upper()]], colWidths=[115 * mm, 50 * mm])
        banner.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#1f3a4d")),
                    ("TEXTCOLOR", (0, 0), (-1, -1), colors.white),
                    ("FONTSIZE", (0, 0), (-1, -1), 13),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ]
            )
        )
        story += [banner, Spacer(1, 4 * mm)]
        story.append(
            Table(
                [
                    [f"Document no: {doc.number}", f"Document date: {doc.issued:%d %b %Y}"],
                    [f"Customer PO: {doc.po_reference or '-'}", f"Pay before: {doc.due:%d %b %Y}"],
                ],
                colWidths=[85 * mm, 80 * mm],
            )
        )
        p(doc.supplier_address + (f" | VAT {doc.vat_number}" if doc.vat_number else ""), small)
        p(f"Sold to {BUYER}", small)
        head = ["Product", "Units", "Rate", "Value"]
        rows = [[d, f"{q}", f"{cur} {_plain(u)}", f"{cur} {_plain(t)}"] for d, q, u, t in doc.lines]
        widths, totals = (
            [80 * mm, 20 * mm, 33 * mm, 33 * mm],
            ("Goods total", "Sales tax", "Balance due"),
        )
        fmt = lambda v: f"{cur} {_plain(v)}"  # noqa: E731
        bank = _bank_lines(doc.bank, ("IBAN", "Sort code", "A/C"))
        grid = [("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.whitesmoke, colors.white])]

    numeric = 2 if layout == 1 else 1
    base = [
        ("ALIGN", (numeric, 0), (-1, -1), "RIGHT"),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
    ]
    story.append(Spacer(1, 5 * mm))
    split = max(1, len(rows) // 2) if multipage else len(rows)
    story.append(Table([head, *rows[:split]], colWidths=widths, style=TableStyle(base + grid)))
    if multipage:
        p("Continued on next page", small)
        story.append(PageBreak())
        p(f"{title} {doc.number} - page 2", small)
        if rows[split:]:
            story.append(
                Table([head, *rows[split:]], colWidths=widths, style=TableStyle(base + grid))
            )
    story.append(Spacer(1, 5 * mm))
    amounts = (doc.subtotal, doc.tax, doc.total)
    for label, value in zip(totals, amounts, strict=True):
        p(f"{label}: {fmt(value)}", right)
    p("Payment details", styles["Heading4"])
    for line in bank:
        p(line)
    for note in doc.notes:
        p(note, small)
    p("Thank you for your business. Payment terms 30 days net.", small)

    out = io.BytesIO()
    SimpleDocTemplate(
        out, pagesize=A4, topMargin=16 * mm, bottomMargin=16 * mm, title=f"{title} {doc.number}"
    ).build(story)
    return out.getvalue()


def render_terms_pdf(supplier_name: str) -> bytes:
    """A second attachment that is not an invoice."""
    styles = getSampleStyleSheet()
    out = io.BytesIO()
    SimpleDocTemplate(out, pagesize=A4, title="Terms").build(
        [
            Paragraph("Standard terms and conditions of sale", styles["Heading1"]),
            Paragraph(supplier_name.replace("&", "&amp;"), styles["BodyText"]),
            Paragraph(
                "Goods remain the property of the seller until paid for in full. Claims for "
                "damaged goods must be made in writing within seven days of delivery.",
                styles["BodyText"],
            ),
        ]
    )
    return out.getvalue()


def pdf_to_images(pdf: bytes, dpi: int) -> list[Image.Image]:
    document = pypdfium2.PdfDocument(pdf)
    try:
        return [page.render(scale=dpi / 72).to_pil().convert("L") for page in document]
    finally:
        document.close()


def degrade(page: Image.Image, rng: Random, heavy: bool) -> bytes:
    """Scanner effects as a JPEG. `heavy` is meant to be beyond reading."""
    w, h = page.size
    page = page.rotate(rng.uniform(-3, 3), expand=True, fillcolor=255, resample=Image.BICUBIC)
    if heavy:
        small = page.resize((w // 6, h // 6), Image.BILINEAR)
        page = small.resize((w, h), Image.BILINEAR).filter(ImageFilter.GaussianBlur(4))
    else:
        page = page.filter(ImageFilter.GaussianBlur(rng.uniform(0.3, 0.8)))
    noise = Image.frombytes("L", page.size, rng.randbytes(page.width * page.height))
    page = Image.blend(page, noise, 0.45 if heavy else rng.uniform(0.04, 0.10))
    out = io.BytesIO()
    page.save(out, "JPEG", quality=30 if heavy else 60)
    return out.getvalue()


def render_body(doc: Doc, style: int) -> str:
    """An invoice typed straight into the email."""
    cur, s = doc.currency, SYMBOL[doc.currency]
    title = "Credit note" if doc.credit_note else "Invoice"
    out = [f"{title.upper()}", "", f"From: {doc.supplier_name}", doc.supplier_address]
    if doc.vat_number:
        out.append(f"VAT No: {doc.vat_number}")
    out += [f"Invoice Number: {doc.number}", f"Invoice Date: {doc.issued.isoformat()}"]
    out.append(f"Due Date: {doc.due.isoformat()}")
    if doc.po_reference:
        out.append(f"Your PO: {doc.po_reference}")
    out += [f"Currency: {cur}", ""]
    for d, q, u, t in doc.lines:
        if style == 0:
            out.append(f"{d}  {q}  {s}{_plain(u)}  {s}{_plain(t)}")
        else:
            out.append(f"- {q} x {d} @ {_plain(u)} = {_plain(t)}")
    out += ["", f"Subtotal: {s}{_plain(doc.subtotal)}", f"VAT: {s}{_plain(doc.tax)}"]
    out += [f"Total Due: {s}{_plain(doc.total)}", ""]
    out += _bank_lines(doc.bank, ("IBAN", "Sort Code", "Account No"))
    return "\n".join([*out, *doc.notes])
