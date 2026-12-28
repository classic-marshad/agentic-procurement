"""Separate, explicitly approved internal email for a submitted local POC.

One durable send attempt per PO. Preview is local; a crash or uncertain provider
response must be investigated manually, never automatically retried.
"""
import hashlib
import json
import os
import re
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path
from time import time

from app.ledgermind import documents
from app.notifications import email


PREVIEW_DIRECTORY = Path('instance/ledgermind/email-previews')
PREVIEW_SECONDS = 600
MAX_PDF_BYTES = 2 * 1024 * 1024


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def _json(value):
    return json.dumps(value, sort_keys=True, default=str, ensure_ascii=False, allow_nan=False)


def _configuration():
    address = email.recipient('SUPPLIER')
    if not address:
        raise ValueError('Configure SUPPLIER_TEST_EMAIL inside INTERNAL_TEST_DOMAIN.')
    provider = os.getenv('SUPPLIER_MAIL_PROVIDER', '').strip().lower() or 'smtp'
    if provider == 'outlook' and email.outlook_ready():
        return dict(address=address, provider='Microsoft Graph')
    if provider == 'smtp' and email.smtp_ready():
        return dict(address=address, provider='SMTP', host=os.environ['SMTP_HOST'],
                    port=int(os.getenv('SMTP_PORT') or 587), sender=os.environ['SMTP_FROM'],
                    user=os.getenv('SMTP_USER', ''))
    raise ValueError('Configure the Outlook or SMTP internal test provider.')


def _message(doc, case):
    po, name = case['po'], doc['name']
    amount = f'JOD {case["amount"]:,.2f}'
    subject = f'[Internal test] Submitted debit note review | {po} | {name}'
    body = (f'Dear Procurement Team,\n\n'
            f'LedgerMind identified potential AP overbilling of {amount} for purchase order {po} '
            f'and supplier {case["supplier"]}. The standalone debit note {name} has been '
            'submitted in our local ERPNext proof of concept.\n\n'
            'Please review the attached submitted debit note summary and supporting Databricks evidence. '
            'The amount is a potential adjustment, not confirmation of supplier agreement, settlement, '
            'or cash recovered. The conversion rate is illustrative; no stock movement is involved.\n\n'
            'Kind regards,\nProcurement Team\n\n'
            'Internal test only. Intended exclusively for the configured test mailbox, not a supplier.')
    return email.edited_message(None, subject, body)


def _fingerprint(api, doc, case, cfg):
    # Bind the reviewed PDF to the actual ERP instance, saved evidence,
    # accounting configuration, and relevant current document fields.
    values = {k: doc.get(k) for k in ('name', 'supplier', 'supplier_name', 'company', 'bill_no',
              'posting_date', 'modified', 'grand_total', 'base_grand_total', 'outstanding_amount')}
    return _digest(_json(dict(base=api.base, document=values, case=case, config=cfg)).encode('utf-8'))


def _attachment(path):
    with path.open('rb') as handle:
        data = handle.read(MAX_PDF_BYTES + 1)
    if not data.startswith(b'%PDF-') or len(data) > MAX_PDF_BYTES:
        raise ValueError('Attachment is invalid or exceeds the local PDF size limit.')
    return data


class EmailOperations:
    """Persist a single preview/attempt per PO; conditional claims prevent replay."""
    def __init__(self, path='instance/ledgermind-email.sqlite3'):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS submitted_emails (
                po TEXT PRIMARY KEY, reference TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL, token TEXT NOT NULL, expires REAL NOT NULL,
                preview TEXT NOT NULL, error TEXT, updated TEXT DEFAULT CURRENT_TIMESTAMP)''')

    def get(self, po):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT * FROM submitted_emails WHERE po=?', (po,)).fetchone()
            return dict(row) if row else None

    def prepare(self, po, reference, token, expires, preview):
        with closing(sqlite3.connect(self.path)) as db, db:
            result = db.execute('''INSERT INTO submitted_emails(po,reference,status,token,expires,preview)
                VALUES (?,?,'Preview',?,?,?)
                ON CONFLICT(po) DO UPDATE SET reference=excluded.reference, token=excluded.token,
                  expires=excluded.expires, preview=excluded.preview, error=NULL, updated=CURRENT_TIMESTAMP
                WHERE submitted_emails.status='Preview' ''',
                (po, reference, token, expires, _json(preview)))
            if result.rowcount != 1:
                raise ValueError('An email attempt already exists. No automatic replay is allowed.')

    def claim(self, po, token):
        with closing(sqlite3.connect(self.path)) as db, db:
            result = db.execute('''UPDATE submitted_emails SET status='Sending', updated=CURRENT_TIMESTAMP
                WHERE po=? AND token=? AND status='Preview' AND expires>?''', (po, token, time()))
            return result.rowcount == 1

    def finish(self, po, token, status, error=None):
        if status not in ('Accepted', 'Unconfirmed'):
            raise ValueError('Invalid email result.')
        with closing(sqlite3.connect(self.path)) as db, db:
            result = db.execute('''UPDATE submitted_emails SET status=?, error=?, updated=CURRENT_TIMESTAMP
                WHERE po=? AND token=? AND status='Sending' ''', (status, error, po, token))
            if result.rowcount != 1:
                raise RuntimeError('Email outcome could not be persisted. Inspect Sent Items; do not resend.')


def status(store, po):
    row = store.get(po)
    if not row:
        return None
    preview = json.loads(row['preview'])
    result = {k: row[k] for k in ('po', 'reference', 'status', 'error', 'updated')}
    result.update(recipient=preview['configuration']['address'], provider=preview['configuration']['provider'],
                  subject=preview['subject'], attachment=preview['attachment'],
                  attachment_sha256=preview['attachment_sha256'])
    if preview.get('batch_id'):
        result.update(batch_id=preview['batch_id'], supplier_id=preview['supplier_id'],
                      mode='Supplier-group batch email')
    if row['status'] == 'Preview':
        result['expired'] = row['expires'] <= time()
    if row['status'] == 'Accepted':
        result['note'] = 'Provider accepted the request; inbox delivery is not confirmed.'
    elif row['status'] in ('Sending', 'Unconfirmed'):
        result['note'] = 'Check the test mailbox and Sent Items. Do not retry automatically.'
    return result


def prepare_email(api, operations, mail, po, *, directory=PREVIEW_DIRECTORY):
    previous = mail.get(po)
    if previous and previous['status'] != 'Preview':
        raise ValueError('An email attempt already exists. Inspect email-status; no resend.')
    configuration = _configuration()
    doc, case, cfg = documents.verified_document(api, operations, po)
    subject, body = _message(doc, case)
    token = secrets.token_hex(32)
    # The reviewed file is separate from the general PDF export and unique to
    # this preview. A new preview invalidates the prior approval token.
    result = documents.write_summary(doc, case, cfg, directory=Path(directory) / token)
    path = Path(result['pdf'])
    data = _attachment(path)
    preview = dict(configuration=configuration, subject=subject, body=body, attachment=path.name,
                   attachment_sha256=_digest(data), fingerprint=_fingerprint(api, doc, case, cfg))
    expires = time() + PREVIEW_SECONDS
    mail.prepare(po, doc['name'], token, expires, preview)
    return dict(po=po, reference=doc['name'], status='Preview', address=configuration['address'],
                provider=configuration['provider'], subject=subject, body=body, attachment=path.name,
                pdf=str(path), attachment_sha256=preview['attachment_sha256'],
                approval=token, expires_in_seconds=PREVIEW_SECONDS,
                note='Internal test preview only. Nothing sent.')


def send_email(api, operations, mail, po, *, approval, authorized=False, directory=PREVIEW_DIRECTORY):
    if authorized is not True or os.getenv('LEDGERMIND_EMAIL_SEND') != '1':
        raise ValueError('Submitted email sending is disabled or unauthorized.')
    if not isinstance(approval, str) or not re.fullmatch(r'[a-f0-9]{64}', approval):
        raise ValueError('A current preview approval token is required.')
    row = mail.get(po)
    if not row or row['status'] != 'Preview' or row['token'] != approval or row['expires'] <= time():
        raise ValueError('Preview expired, replaced, already attempted, or missing.')
    preview = json.loads(row['preview'])
    configuration = _configuration()
    if preview['configuration'] != configuration:
        raise ValueError('Recipient or provider changed. Prepare a fresh preview.')
    doc, case, cfg = documents.verified_document(api, operations, po)
    subject, body = _message(doc, case)
    expected_name = f'LedgerMind-debit-note-{doc["name"]}.pdf'
    if (row['reference'] != doc['name'] or preview['attachment'] != expected_name
            or preview['fingerprint'] != _fingerprint(api, doc, case, cfg)
            or (preview['subject'], preview['body']) != (subject, body)):
        raise ValueError('Document or message changed. Prepare a fresh preview.')
    path = Path(directory) / approval / expected_name
    data = _attachment(path)
    if not secrets.compare_digest(preview['attachment_sha256'], _digest(data)):
        raise ValueError('Attachment changed. Prepare a fresh preview.')
    # Claim immediately before sending. Even if the process crashes after
    # this point, the durable Sending state prevents a second attempt.
    if not mail.claim(po, approval):
        raise ValueError('Preview expired or another worker already claimed it.')
    try:
        provider = email.send('SUPPLIER', configuration['address'], subject, body,
                              file=(expected_name, data))
        if provider != configuration['provider']:
            raise RuntimeError('Unexpected provider result.')
    except Exception as exc:
        mail.finish(po, approval, 'Unconfirmed', error=email.failure_reason(exc))
    else:
        mail.finish(po, approval, 'Accepted')
    return status(mail, po)
