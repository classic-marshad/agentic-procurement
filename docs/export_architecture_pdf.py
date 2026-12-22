"""Render PROJECT_ARCHITECTURE.md to a readable PDF using project dependencies."""

from html import escape
from pathlib import Path
import re

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import KeepTogether, Paragraph, Preformatted, SimpleDocTemplate, Spacer


HERE = Path(__file__).resolve().parent
SOURCE = HERE / "PROJECT_ARCHITECTURE.md"
OUTPUT = HERE / "PROJECT_ARCHITECTURE.pdf"


def inline(value):
    value = escape(value.strip())
    value = re.sub(r"`([^`]+)`", r'<font name="Courier">\1</font>', value)
    value = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", value)
    return value


def footer(canvas, document):
    canvas.saveState()
    canvas.setStrokeColor(colors.HexColor("#cbd5e1"))
    canvas.line(18 * mm, 16 * mm, 192 * mm, 16 * mm)
    canvas.setFont("Helvetica", 8)
    canvas.setFillColor(colors.HexColor("#64748b"))
    canvas.drawString(18 * mm, 11 * mm, "Agentic Procurement | Architecture and Design")
    canvas.drawRightString(192 * mm, 11 * mm, str(document.page))
    canvas.restoreState()


def render():
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="DocTitle", parent=styles["Title"], fontSize=20,
                              leading=25, textColor=colors.HexColor("#163b63"), spaceAfter=12))
    styles.add(ParagraphStyle(name="Section", parent=styles["Heading1"], fontSize=13,
                              leading=17, textColor=colors.HexColor("#163b63"),
                              spaceBefore=14, spaceAfter=7, keepWithNext=True))
    styles.add(ParagraphStyle(name="Subsection", parent=styles["Heading2"], fontSize=10.5,
                              leading=14, textColor=colors.HexColor("#117a76"),
                              spaceBefore=9, spaceAfter=5, keepWithNext=True))
    styles.add(ParagraphStyle(name="BodyDoc", parent=styles["BodyText"], fontSize=8.8,
                              leading=13, spaceAfter=6))
    styles.add(ParagraphStyle(name="ListDoc", parent=styles["BodyDoc"], leftIndent=13,
                              firstLineIndent=-9, spaceAfter=3))
    styles.add(ParagraphStyle(name="TableDoc", parent=styles["BodyDoc"], leftIndent=8,
                              borderColor=colors.HexColor("#d8e2e8"), borderWidth=.3,
                              borderPadding=5, spaceAfter=3))
    styles.add(ParagraphStyle(name="CaptionDoc", parent=styles["BodyDoc"],
                              textColor=colors.HexColor("#64748b"), alignment=TA_CENTER))

    lines = SOURCE.read_text(encoding="utf-8").splitlines()
    story = []
    buffer = []
    code = []
    in_code = False
    in_mermaid = False
    table_header = None

    def flush():
        if buffer:
            story.append(Paragraph(inline(" ".join(buffer)), styles["BodyDoc"]))
            buffer.clear()

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            flush()
            if not in_code:
                in_code = True
                in_mermaid = stripped == "```mermaid"
                code = []
            else:
                if in_mermaid:
                    story.append(Paragraph("Architecture diagram: see the Markdown edition for the visual diagram.",
                                           styles["CaptionDoc"]))
                elif code:
                    story.append(Preformatted("\n".join(code), styles["Code"], maxLineLength=92,
                                              splitChars=" ,"))
                    story.append(Spacer(1, 5))
                in_code = False
                in_mermaid = False
            continue
        if in_code:
            code.append(line)
            continue
        if not stripped:
            flush()
            table_header = None
            continue
        if stripped.startswith("# "):
            flush()
            story.append(Paragraph(inline(stripped[2:]), styles["DocTitle"]))
            continue
        if stripped.startswith("## "):
            flush()
            story.append(Paragraph(inline(stripped[3:]), styles["Section"]))
            continue
        if stripped.startswith("### "):
            flush()
            story.append(Paragraph(inline(stripped[4:]), styles["Subsection"]))
            continue
        if stripped.startswith("| ") and stripped.endswith(" |"):
            flush()
            cells = [cell.strip() for cell in stripped[1:-1].split("|")]
            if all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells):
                continue
            if table_header is None:
                table_header = cells
            else:
                label = inline(cells[0])
                details = " | ".join(inline(cell) for cell in cells[1:])
                story.append(Paragraph(f"<b>{label}</b>: {details}", styles["TableDoc"]))
            continue
        match = re.match(r"^(?:[-*]|\d+\.)\s+(.*)", stripped)
        if match:
            flush()
            story.append(Paragraph("&bull; " + inline(match.group(1)), styles["ListDoc"]))
            continue
        buffer.append(stripped.rstrip(" \\"))
    flush()

    doc = SimpleDocTemplate(str(OUTPUT), pagesize=A4, leftMargin=18 * mm,
                            rightMargin=18 * mm, topMargin=18 * mm,
                            bottomMargin=21 * mm, title="Agentic Procurement Architecture and Design",
                            author="Project documentation")
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return OUTPUT


if __name__ == "__main__":
    print(render())
