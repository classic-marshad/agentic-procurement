"""Export verified, already-submitted local LedgerMind debit note summaries.

Only reads saved operation evidence and ERPNext. No posting, email, or state
transition. This is a POC summary, not an official ERPNext print format.
"""
import json
import os
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.erpnext import fields, posting


OUTPUT_DIRECTORY = Path('instance/ledgermind/pdfs')


def _positive(value):
    number = Decimal(str(value))
    if not number.is_finite() or number <= 0:
        raise ValueError('Expected a finite positive amount or exchange rate.')
    return number


def _context(store, po):
    if not isinstance(po, str) or not re.fullmatch(r'CF25[\w/-]{1,90}', po):
        raise ValueError('Invalid PO reference.')
    row = store.get(po)
    if not row or row.get('po') != po or row.get('status') != 'Submitted':
        raise ValueError('A verified Submitted LedgerMind operation is required.')
    name = row.get('reference')
    if not isinstance(name, str) or not re.fullmatch(r'ACC-PINV-[A-Za-z0-9-]{1,80}', name):
        raise ValueError('Missing or invalid ERPNext debit note reference.')
    try:
        ctx = json.loads(row['evidence'])
        case, cfg, supplier = (ctx[k] for k in ('case', 'cfg', 'supplier'))
        evidence = case['evidence']
        if (case['po'] != po or case['invoice'] != po or case['poc'] is not True
                or case['currency'] != 'JOD' or evidence['po_number'] != po
                or evidence['supplier_name'] != case['supplier']
                or not isinstance(supplier, str) or not supplier.strip()):
            raise ValueError('Saved operation identity mismatch.')
        case['amount'] = _positive(case['amount'])
        cfg['rate'] = _positive(cfg['rate'])
        for key in ('company', 'payable', 'item', 'adjustment', 'cost_center'):
            if not isinstance(cfg[key], str) or not cfg[key].strip():
                raise ValueError('Missing saved accounting configuration.')
        if any(not isinstance(evidence[k], str) or not evidence[k].strip()
               for k in fields.LABELS):
            raise ValueError('Incomplete saved Databricks evidence.')
        numbers = {k: Decimal(evidence[k]) for k in list(fields.LABELS)[3:]}
        if not all(v.is_finite() for v in numbers.values()):
            raise ValueError('Non-finite saved evidence.')
        gross = numbers['overbilled_JOD']
        adjusted = numbers['debit_note_already_raised_JOD']
        if (not numbers['po_total_qty'] == numbers['grn_qty'] == numbers['invoice_quantity'] > 0
                or numbers['po_total_value'] <= 0 or gross <= 0 or adjusted < 0
                or case['amount'] != numbers['net_potential_recovery_JOD']
                or case['amount'] != case['amount'].quantize(Decimal('0.01'))
                or gross != Decimal(str(case['gross'])) or adjusted != Decimal(str(case['adjusted']))
                or abs(gross - adjusted - case['amount']) > Decimal('0.01')):
            raise ValueError('Inconsistent saved quantities or recovery amount.')
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise ValueError('Saved LedgerMind evidence is missing or inconsistent. PDF blocked.') from exc
    return name, case, cfg, supplier


def verified_document(api, store, po):
    """Return the independently verified ERPNext document and saved context."""
    parsed = urlsplit(api.base)
    if parsed.scheme not in ('http', 'https') or parsed.hostname not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('PDF export is limited to the local ERPNext POC.')
    name, case, cfg, supplier = _context(store, po)
    # Ask for two rows to detect ambiguity, rather than choose the first match.
    rows = api.request('Purchase Invoice', params={
        'filters': json.dumps([['bill_no', '=', 'POC-' + po], ['docstatus', '!=', 2]]),
        'fields': json.dumps(['name']), 'limit_page_length': 2})
    if len(rows) != 1 or rows[0].get('name') != name:
        raise ValueError('Expected exactly one active ERPNext document matching the saved reference.')
    doc = api.invoice(name)
    if doc.get('doctype') != 'Purchase Invoice':
        raise ValueError('Expected a submitted Purchase Invoice debit note.')
    try:
        posting.verify_draft(doc, name, case, cfg, supplier, submitted=True)
    except (AttributeError, KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise ValueError('ERPNext submitted record differs from saved evidence. PDF blocked.') from exc
    return doc, case, cfg


def _money(value, currency='JOD'):
    return f'{currency} {Decimal(str(value)):,.2f}'


def _render(doc, case, cfg):
    buffer = BytesIO()
    styles = getSampleStyleSheet()
    body = ParagraphStyle('LedgerBody', parent=styles['Normal'], fontSize=9, leading=12,
                          textColor=colors.HexColor('#243247'), splitLongWords=1)
    small = ParagraphStyle('LedgerSmall', parent=body, fontSize=8, leading=11)
    heading = ParagraphStyle('LedgerHeading', parent=styles['Heading2'], fontSize=12,
                             leading=15, textColor=colors.HexColor('#163b63'), spaceAfter=5)
    title = ParagraphStyle('LedgerTitle', parent=styles['Title'], fontSize=22, leading=26,
                           textColor=colors.HexColor('#163b63'), alignment=0, spaceAfter=7)
    amount = ParagraphStyle('LedgerAmount', parent=heading, fontSize=17, leading=21,
                            textColor=colors.HexColor('#117a76'))

    def p(value, style=body):
        return Paragraph(escape(str(value)), style)

    def table(rows, widths, header=False):
        t = Table([[p(v) for v in row] for row in rows], colWidths=widths,
                  repeatRows=1 if header else 0, hAlign='LEFT')
        commands = [('VALIGN', (0, 0), (-1, -1), 'TOP'),
                    ('LEFTPADDING', (0, 0), (-1, -1), 8), ('RIGHTPADDING', (0, 0), (-1, -1), 8),
                    ('TOPPADDING', (0, 0), (-1, -1), 4), ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
                    ('LINEBELOW', (0, 0), (-1, -1), 0.35, colors.HexColor('#dce5eb')),
                    ('ROWBACKGROUNDS', (0, 0), (-1, -1), [colors.HexColor('#f5f8fa'), colors.white])]
        if header:
            commands.append(('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#d9eeeb')))
        t.setStyle(TableStyle(commands))
        return t

    story = [p('LedgerMind | Local POC', small), p('Submitted debit note summary', title),
             p('ERPNext status: Submitted (docstatus 1)', heading),
             p('Potential adjustment: ' + _money(case['amount']), amount),
             p('Standalone local proof of concept. This summary is not an official ERPNext print '
               'format, supplier agreement, settlement confirmation, or evidence of cash recovered. No stock movement.'),
             Spacer(1, 9),
             table([
                 ['ERPNext reference', doc['name']], ['Company', doc['company']],
                 ['Supplier', doc['supplier_name']], ['Source purchase order', case['po']],
                 ['Supplier invoice reference', doc['bill_no']],
                 ['Posting date', doc.get('posting_date') or 'Not provided'],
                 ['Export verification (UTC)', datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')],
                 ['Debit note grand total', _money(doc['grand_total'])],
                 ['Outstanding amount at verification', _money(doc['outstanding_amount'])],
                 ['Company currency grand total', _money(doc['base_grand_total'], 'INR')],
                 ['Illustrative POC exchange rate', f'{cfg["rate"]} INR/JOD'],
             ], [200, 295]), Spacer(1, 10), p('Databricks evidence saved at processing', heading)]
    rows = [['Field', 'Verified saved value']]
    for key, label in fields.LABELS.items():
        value = case['evidence'][key]
        if key.endswith('_JOD'):
            value = _money(value)
        elif key == 'overbilling_pct':
            value = f'{Decimal(value):,.2f}%'
        rows.append([label, value])
    story.extend([table(rows, [200, 295], header=True), Spacer(1, 8),
                  p('Source-currency values are shown as saved; the source currency is not provided. '
                    'Amounts and status were checked against ERPNext at export. No new accounting '
                    'transaction or email was created by this export.', small)])

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(colors.HexColor('#536779'))
        canvas.drawString(44, 25, 'LedgerMind | LOCAL POC | Submitted debit note summary')
        canvas.drawRightString(A4[0] - 44, 25, f'Page {document.page}')
        canvas.restoreState()

    SimpleDocTemplate(buffer, pagesize=A4, leftMargin=44, rightMargin=44,
                      topMargin=32, bottomMargin=40, title='LedgerMind submitted debit note summary',
                      author='LedgerMind').build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()


def generate_pdf(api, store, po, *, directory=OUTPUT_DIRECTORY):
    """Verify fresh ERPNext state, then atomically save one local PDF.

    The same verified reference always has the same filename. Existing files
    are replaced only after successful verification and rendering. A blocked
    export does not modify an earlier artifact; it is not a fresh verification.
    """
    doc, case, cfg = verified_document(api, store, po)
    return write_summary(doc, case, cfg, directory=directory)


def write_summary(doc, case, cfg, *, directory=OUTPUT_DIRECTORY):
    """Save a summary from the snapshot returned by verified_document."""
    content = _render(doc, case, cfg)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f'LedgerMind-debit-note-{doc["name"]}.pdf'
    temporary = None
    try:
        with NamedTemporaryFile(mode='wb', dir=directory, suffix='.tmp', delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return dict(po=case['po'], reference=doc['name'], status='Submitted',
                amount=str(case['amount']), currency='JOD', pdf=str(destination.resolve()))
