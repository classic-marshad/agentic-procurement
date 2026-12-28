"""One separately approved retry of an Unconfirmed internal POC batch email.

Mailbox absence does not establish non-delivery. The operator explicitly
acknowledges the residual duplicate risk. Preserve the original attempt in
an audit row, keep all legacy send guards, never reset/replay automatically.
Only the exact original recipient, message and verified PDFs can be resent.
"""
import json
import re
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path
from time import time

from app.ledgermind import batch_notifications as bn, notifications as n


ACKNOWLEDGEMENT = ('Operator checked the internal Inbox, Sent Items and Junk and did not find the original '
                   'message; non-delivery is not proven. Operator accepts residual duplicate risk for one '
                   'internal test recovery attempt.')


class RecoveryEmails(bn.BatchEmails):
    def __init__(self, path='instance/ledgermind-email.sqlite3'):
        super().__init__(path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS batch_email_recoveries (
                batch_id TEXT NOT NULL, supplier_id TEXT NOT NULL, status TEXT NOT NULL,
                token TEXT NOT NULL, expires REAL NOT NULL, original TEXT NOT NULL,
                acknowledgement TEXT NOT NULL, error TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP,
                updated TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(batch_id,supplier_id))''')

    @staticmethod
    def _original(db, batch_id, supplier_id):
        """Read exact failed group and all member claims in the same transaction."""
        db.row_factory = sqlite3.Row
        row = db.execute('SELECT * FROM batch_emails WHERE batch_id=? AND supplier_id=?',
                         (batch_id, supplier_id)).fetchone()
        if not row or row['status'] != 'Unconfirmed':
            raise ValueError('Recovery requires an Unconfirmed group; Sending/Accepted cannot be retried.')
        token = row['token']
        if not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{64}', token):
            raise ValueError('Invalid original preview identity.')
        preview = json.loads(row['preview'])
        if preview['configuration']['provider'] != 'Microsoft Graph' or not 1 <= len(preview['attachments']) <= 20:
            raise ValueError('Recovery is restricted to the original internal Outlook group.')
        original = {k: row[k] for k in ('batch_id', 'supplier_id', 'status', 'error', 'updated', 'expires')}
        original.update(preview=preview, original_token_sha256=n._digest(token.encode('ascii')), members=[])
        seen = set()
        for member in preview['attachments']:
            po = member['po']
            if po in seen:
                raise ValueError('Duplicate original member.')
            seen.add(po)
            saved = db.execute('SELECT * FROM submitted_emails WHERE po=?', (po,)).fetchone()
            expected = dict(configuration=preview['configuration'], subject=preview['subject'], body=preview['body'],
                            attachment=member['attachment'], attachment_sha256=member['attachment_sha256'],
                            fingerprint=member['fingerprint'], batch_id=batch_id, supplier_id=supplier_id)
            if (not saved or saved['status'] != 'Unconfirmed' or saved['token'] != token
                    or saved['reference'] != member['reference'] or json.loads(saved['preview']) != expected):
                raise ValueError('Original member status or evidence differs; recovery blocked.')
            original['members'].append({k: saved[k] for k in ('po', 'reference', 'status', 'error', 'updated')})
        return token, original

    def original(self, batch_id, supplier_id):
        bn._batch_id(batch_id)
        bn._supplier_id(supplier_id)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN')
            return self._original(db, batch_id, supplier_id)

    def get_recovery(self, batch_id, supplier_id):
        bn._batch_id(batch_id)
        bn._supplier_id(supplier_id)
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT * FROM batch_email_recoveries WHERE batch_id=? AND supplier_id=?',
                             (batch_id, supplier_id)).fetchone()
            return dict(row) if row else None

    def prepare_recovery(self, batch_id, supplier_id, token, expires, original):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            _, current = self._original(db, batch_id, supplier_id)
            if current != original:
                raise ValueError('Original attempt changed during recovery review.')
            result = db.execute('''INSERT INTO batch_email_recoveries
                (batch_id,supplier_id,status,token,expires,original,acknowledgement)
                VALUES (?,?,'Preview',?,?,?,?)
                ON CONFLICT(batch_id,supplier_id) DO UPDATE SET token=excluded.token,
                expires=excluded.expires, updated=CURRENT_TIMESTAMP
                WHERE batch_email_recoveries.status='Preview'
                AND batch_email_recoveries.original=excluded.original
                AND batch_email_recoveries.acknowledgement=excluded.acknowledgement''',
                (batch_id, supplier_id, token, expires, n._json(original), ACKNOWLEDGEMENT))
            if result.rowcount != 1:
                raise ValueError('Recovery already attempted or original state changed; no further retry.')

    def claim_recovery(self, batch_id, supplier_id, approval, original):
        """Atomically claim the one recovery and all original group/member rows."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('''UPDATE batch_email_recoveries SET status='Sending',updated=CURRENT_TIMESTAMP
                WHERE batch_id=? AND supplier_id=? AND token=? AND status='Preview' AND expires>?
                AND original=? AND acknowledgement=?''',
                (batch_id, supplier_id, approval, time(), n._json(original), ACKNOWLEDGEMENT))
            if row.rowcount != 1:
                return False
            token, current = self._original(db, batch_id, supplier_id)
            if current != original:
                raise ValueError('Original email state changed; recovery claim rolled back.')
            # Retain original PDF-directory token. Approval is separate and never
            # opens the ordinary Preview/send path. Old statuses are in audit.
            for member in original['members']:
                changed = db.execute('''UPDATE submitted_emails SET status='Sending',error=NULL,
                    updated=CURRENT_TIMESTAMP WHERE po=? AND reference=? AND token=? AND status='Unconfirmed' ''',
                    (member['po'], member['reference'], token)).rowcount
                if changed != 1:
                    raise RuntimeError('Recovery member claim changed; rolled back.')
            changed = db.execute('''UPDATE batch_emails SET status='Sending',error=NULL,updated=CURRENT_TIMESTAMP
                WHERE batch_id=? AND supplier_id=? AND token=? AND status='Unconfirmed' ''',
                (batch_id, supplier_id, token)).rowcount
            if changed != 1:
                raise RuntimeError('Recovery group claim changed; rolled back.')
            return True

    def finish_recovery(self, batch_id, supplier_id, approval, state, error=None):
        if state not in ('Accepted', 'Unconfirmed'):
            raise ValueError('Invalid recovery result.')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            recovery = db.execute('''SELECT original FROM batch_email_recoveries
                WHERE batch_id=? AND supplier_id=? AND token=? AND status='Sending' ''',
                (batch_id, supplier_id, approval)).fetchone()
            group = db.execute('''SELECT token,preview FROM batch_emails
                WHERE batch_id=? AND supplier_id=? AND status='Sending' ''', (batch_id, supplier_id)).fetchone()
            if not recovery or not group:
                raise RuntimeError('Recovery claim missing; inspect Sent Items, do not retry.')
            original = json.loads(recovery[0])
            token = group[0]
            if (n._digest(token.encode('ascii')) != original['original_token_sha256']
                    or json.loads(group[1]) != original['preview']):
                raise RuntimeError('Recovery evidence changed; inspect Sent Items, do not retry.')
            for member in original['members']:
                if db.execute('''UPDATE submitted_emails SET status=?,error=?,updated=CURRENT_TIMESTAMP
                    WHERE po=? AND reference=? AND token=? AND status='Sending' ''',
                    (state, error, member['po'], member['reference'], token)).rowcount != 1:
                    raise RuntimeError('Recovery member result changed; inspect Sent Items, do not retry.')
            if db.execute('''UPDATE batch_emails SET status=?,error=?,updated=CURRENT_TIMESTAMP
                WHERE batch_id=? AND supplier_id=? AND token=? AND status='Sending' ''',
                (state, error, batch_id, supplier_id, token)).rowcount != 1:
                raise RuntimeError('Recovery group result changed; inspect Sent Items, do not retry.')
            if db.execute('''UPDATE batch_email_recoveries SET status=?,error=?,updated=CURRENT_TIMESTAMP
                WHERE batch_id=? AND supplier_id=? AND token=? AND status='Sending' ''',
                (state, error, batch_id, supplier_id, approval)).rowcount != 1:
                raise RuntimeError('Recovery result changed; inspect Sent Items, do not retry.')


def _acknowledge(mailbox_checked, accept_duplicate_risk):
    if mailbox_checked is not True or accept_duplicate_risk is not True:
        raise ValueError('Explicit mailbox check and acceptance of residual duplicate risk are required.')


def status(mail, batch_id, supplier_id):
    row = mail.get_recovery(batch_id, supplier_id)
    if not row:
        return dict(batch_id=batch_id, supplier_id=supplier_id, status='No recovery',
                    note='Original notification journal unchanged.')
    original = json.loads(row['original'])
    result = {k: row[k] for k in ('batch_id', 'supplier_id', 'status', 'error', 'created', 'updated', 'acknowledgement')}
    result.update(original_attempt={k: original[k] for k in ('status', 'error', 'updated', 'members')},
                  original_recipient=original['preview']['configuration']['address'],
                  current_notification_status=bn.status(mail, batch_id, supplier_id)['status'],
                  recovery_attempt_count=int(row['status'] != 'Preview'),
                  note='One separately authorized internal recovery only; no automatic replay or further retry.')
    if row['status'] == 'Preview':
        result['expired'] = row['expires'] <= time()
    return result


def prepare(api, operations, plans, runs, mail, batch_id, supplier_id, *,
            mailbox_checked=False, accept_duplicate_risk=False, authorized=False, directory=bn.DIRECTORY):
    if authorized is not True:
        raise ValueError('Exact batch confirmation required for recovery review.')
    _acknowledge(mailbox_checked, accept_duplicate_risk)
    bn._flags(sending=False)
    prior = mail.get_recovery(batch_id, supplier_id)
    if prior and prior['status'] != 'Preview':
        raise ValueError('Recovery already attempted; no further retry.')
    document_token, original = mail.original(batch_id, supplier_id)
    preview = original['preview']
    configuration, _ = bn.verified_preview_files(api, operations, plans, runs, batch_id, supplier_id,
                                                  preview, document_token, directory=directory)
    approval = secrets.token_hex(32)
    mail.prepare_recovery(batch_id, supplier_id, approval, time() + n.PREVIEW_SECONDS, original)
    return dict(batch_id=batch_id, supplier_id=supplier_id, status='Preview', original_status='Unconfirmed',
                address=configuration['address'], provider=configuration['provider'], amount_jod=preview['amount_jod'],
                subject=preview['subject'], body=preview['body'],
                attachments=[dict(**item, pdf=str((Path(directory) / document_token / item['attachment']).resolve()))
                             for item in preview['attachments']],
                approval=approval, expires_in_seconds=n.PREVIEW_SECONDS, acknowledgement=ACKNOWLEDGEMENT,
                note='Nothing sent. Original attempt preserved; this authorizes at most one additional internal test attempt.')


def send(api, operations, plans, runs, mail, batch_id, supplier_id, *, approval,
         authorized=False, mailbox_checked=False, accept_duplicate_risk=False, directory=bn.DIRECTORY):
    if authorized is not True:
        raise ValueError('Exact batch confirmation required for recovery send.')
    _acknowledge(mailbox_checked, accept_duplicate_risk)
    bn._flags(sending=True)
    if not isinstance(approval, str) or not re.fullmatch(r'[a-f0-9]{64}', approval):
        raise ValueError('Current recovery approval token required.')
    row = mail.get_recovery(batch_id, supplier_id)
    if (not row or row['status'] != 'Preview' or row['expires'] <= time()
            or not secrets.compare_digest(row['token'], approval) or row['acknowledgement'] != ACKNOWLEDGEMENT):
        raise ValueError('Recovery approval expired, missing, replaced or already attempted.')
    document_token, original = mail.original(batch_id, supplier_id)
    if original != json.loads(row['original']):
        raise ValueError('Original attempt changed; recovery blocked.')
    preview = original['preview']
    configuration, files = bn.verified_preview_files(api, operations, plans, runs, batch_id, supplier_id,
                                                      preview, document_token, directory=directory)
    if not mail.claim_recovery(batch_id, supplier_id, approval, original):
        raise ValueError('Recovery approval expired or already claimed.')
    try:
        provider = n.email.send('SUPPLIER', configuration['address'], preview['subject'], preview['body'], files=files)
        if provider != configuration['provider']:
            raise RuntimeError('Unexpected provider result.')
    except Exception as exc:
        mail.finish_recovery(batch_id, supplier_id, approval, 'Unconfirmed', error=n.email.failure_reason(exc))
    else:
        mail.finish_recovery(batch_id, supplier_id, approval, 'Accepted')
    return status(mail, batch_id, supplier_id)
