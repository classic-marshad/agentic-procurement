"""PDF evidence for an unposted standalone POC debit note."""
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

from app.erpnext.fields import LABELS, key


def filename(doc):
    return f"POC-debit-note-{doc['name']}.pdf"


def render(doc):
    if doc.get("docstatus") != 0 or doc.get("is_return") != 1 or doc.get("update_stock"):
        raise ValueError("PDF attachment requires an unposted POC debit note.")
    if not doc.get("custom_dbx_po_number") or not doc.get("bill_no") == "POC-" + doc["custom_dbx_po_number"]:
        raise ValueError("POC reference is missing.")
    if any(doc.get(key(field)) is None for field in LABELS):
        raise ValueError("The 13 Databricks fields are required for the attachment.")
    buffer = BytesIO()
    styles = getSampleStyleSheet()
    story = [
        Paragraph("POC Debit Note Draft Summary", styles["Title"]),
        Paragraph("DEMO ONLY - UNPOSTED - NO STOCK MOVEMENT", styles["Heading2"]),
        Spacer(1, 12),
        Paragraph(f"ERPNext draft: {escape(doc['name'])}", styles["Normal"]),
        Paragraph(f"Supplier: {escape(doc.get('supplier_name') or doc['supplier'])}", styles["Normal"]),
        Paragraph(f"Source PO: {escape(doc['custom_dbx_po_number'])}", styles["Normal"]),
        Paragraph(f"Correction item: {escape(doc['items'][0].get('item_name') or doc['items'][0]['item_code'])}",
                  styles["Normal"]),
        Paragraph(f"Potential recovery: JOD {abs(doc['grand_total']):,.2f}", styles["Heading2"]),
        Paragraph("This standalone POC record has no linked ERPNext purchase invoice. "
                  "It does not establish an agreed or posted adjustment.", styles["Normal"]),
        Spacer(1, 15),
    ]
    rows = [["Databricks field", "Value"]]
    rows += [[label, str(doc[key(field)])] for field, label in LABELS.items()]
    table = Table(rows, colWidths=[230, 270], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e6f4f2")),
        ("GRID", (0, 0), (-1, -1), .4, colors.HexColor("#d4dfdf")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fbfc")]),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.append(table)
    SimpleDocTemplate(buffer, pagesize=A4, leftMargin=48, rightMargin=48,
                      topMargin=40, bottomMargin=40).build(story)
    return buffer.getvalue()


def render_linked(doc, case):
    """Evidence summary for a verified, unposted invoice-linked correction."""
    if (doc.get("docstatus") != 0 or doc.get("is_return") != 1
            or doc.get("update_stock") or doc.get("return_against") != case["erp_invoice"]
            or doc.get("currency") != "JOD"):
        raise ValueError("Linked draft changed; PDF blocked")
    from decimal import Decimal
    if Decimal(str(doc["grand_total"])) != -Decimal(case["net_jod"]):
        raise ValueError("Linked draft amount changed; PDF blocked")
    buffer = BytesIO()
    styles = getSampleStyleSheet()
    story = [Paragraph("Debit Note Draft Summary", styles["Title"]),
             Paragraph("UNPOSTED - NO STOCK MOVEMENT", styles["Heading2"]), Spacer(1, 12)]
    for label, value in (("ERPNext draft", doc["name"]), ("Supplier", case["supplier"]),
                         ("Purchase order", case["po"]), ("Source invoice", case["erp_invoice"]),
                         ("Net potential recovery", "JOD " + case["net_jod"])):
        story.append(Paragraph(f"{label}: {escape(str(value))}", styles["Normal"]))
    story.append(Spacer(1, 12))
    story.append(Paragraph("This draft is not a posted adjustment or cash recovery.", styles["Normal"]))
    SimpleDocTemplate(buffer, pagesize=A4).build(story)
    return buffer.getvalue()
