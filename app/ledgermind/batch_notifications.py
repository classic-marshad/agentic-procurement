"""Local batch outcome reporting and separately approved supplier-group emails.

No ERP writes. Notification claims share the single-PO email database so a
submitted reference cannot be emailed twice through either LedgerMind CLI path.
"""
import json
import os
import re
import secrets
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from time import time

from app.ledgermind import batches, documents, execution, flags, notifications as n

DIRECTORY = Path('instance/ledgermind/batch-email-previews')
MAX_TOTAL_BYTES = 2 * 1024 * 1024
POSTING_FLAGS = ('LEDGERMIND_BATCH_EXECUTE', 'LEDGERMIND_POSTING_DRAFTS', 'LEDGERMIND_AUTO_SUBMIT')


def _batch_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{32}', value):
        raise ValueError('Invalid batch ID.')
    return value


def _supplier_id(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 140 or any(ord(c) < 32 for c in value):
        raise ValueError('An exact supplier ID is required.')
    return value


def _flags(*, sending):
    if any(flags.get(k, '0') != '0' for k in POSTING_FLAGS):
        raise ValueError('Keep all posting flags disabled during batch notification.')
    expected = '1' if sending else '0'
    if any(flags.get(k, '0') != expected for k in ('LEDGERMIND_EMAIL_SEND', 'LEDGERMIND_BATCH_EMAIL_SEND')):
        raise ValueError('Batch email requires both email flags enabled for send and disabled for preview.')


def _saved_context(operations, batch_id, item, candidate, configuration):
    name, case, cfg, supplier = documents._context(operations, item['po'])
    saved = json.loads(operations.get(item['po'])['evidence'])
    if (saved.get('batch_id') != batch_id or name != item['reference']
            or supplier != candidate['supplier_id']
            or not execution._case_matches(candidate['case'], case)
            or batches._money(case['amount']) != batches._money(item['amount_jod'])
            or n._json(cfg) != n._json(configuration)):
        raise ValueError('Submitted operation differs from its saved batch evidence.')
    return name, case, cfg, supplier


def report(operations, plans, runs, batch_id):
    """Offline report, explicitly based on the durable submission journal."""
    _batch_id(batch_id)
    plan = plans.get(batch_id)
    run = runs.get(batch_id)
    if not plan or not run or plan['status'] != 'Planned' or plan['currency'] != 'JOD':
        raise ValueError('Saved batch plan and execution journal are required.')
    review = json.loads(run['review'])
    if (run['batch_id'] != batch_id or review['plan_sha256'] != plan['plan_sha256']
            or batches._money(review['total_jod']) != batches._money(plan['total_potential_recovery_jod'])):
        raise ValueError('Plan and execution journal differ.')
    cfg = review['configuration']
    # Use numerical rate equality for the persisted, serialized configuration.
    cfg = dict(cfg, rate=documents._positive(cfg['rate']))
    candidates = plan['candidates']
    items = run['items']
    if (not 1 <= len(candidates) == len(items) == plan['selected_count'] <= batches.MAX_BATCH_SIZE
            or len({i['po'] for i in items}) != len(items)
            or [(i['po'], batches._money(i['amount_jod'])) for i in items] !=
               [(i['po'], batches._money(i['amount_jod'])) for i in candidates]
            or sum((batches._money(i['amount_jod']) for i in items), Decimal('0.00')) != batches._money(review['total_jod'])):
        raise ValueError('Batch item identities or totals differ from the plan.')
    allowed = ('Pending', 'Processing', 'Submitted', 'Blocked', 'Unconfirmed')
    if (run['status'] not in ('Ready', 'Running', 'Completed', 'Stopped')
            or any(i['status'] not in allowed for i in items)
            or (run['status'] == 'Completed' and any(i['status'] != 'Submitted' for i in items))
            or (run['status'] == 'Ready' and any(i['status'] != 'Pending' for i in items))
            or (run['status'] == 'Stopped' and (any(i['status'] == 'Processing' for i in items)
                                               or all(i['status'] == 'Submitted' for i in items)))):
        raise ValueError('Inconsistent execution state.')
    groups, references, outcome = {}, set(), []
    counts = {k: 0 for k in allowed}
    for item, candidate in zip(items, candidates):
        count = item['status']
        counts[count] += 1
        supplier = _supplier_id(candidate['supplier_id'])
        if candidate['supplier_action'] != 'existing' or candidate['case']['supplier'] != candidate['supplier']:
            raise ValueError('Invalid planned supplier identity.')
        detail = {k: item[k] for k in ('po', 'amount_jod', 'status', 'operation_status', 'reference', 'error')}
        detail.update(supplier_id=supplier, supplier=candidate['supplier'])
        outcome.append(detail)
        if count != 'Submitted':
            continue
        name, case, _, _ = _saved_context(operations, batch_id, item, candidate, cfg)
        if item['operation_status'] != 'Submitted' or name in references:
            raise ValueError('Invalid or duplicate submitted reference.')
        references.add(name)
        group = groups.setdefault(supplier, dict(supplier_id=supplier, supplier=case['supplier'], items=[]))
        if case['supplier'] != group['supplier']:
            raise ValueError('Inconsistent supplier name for one supplier ID.')
        group['items'].append(dict(po=case['po'], reference=name, amount_jod=str(batches._money(case['amount']))))
    submitted_total = Decimal('0.00')
    for group in groups.values():
        total = sum((Decimal(i['amount_jod']) for i in group['items']), Decimal('0.00'))
        group.update(submitted_count=len(group['items']), amount_jod=str(total))
        submitted_total += total
    return dict(batch_id=batch_id, status=run['status'], plan_sha256=plan['plan_sha256'],
                planned_count=len(items), planned_total_jod=str(batches._money(review['total_jod'])),
                counts=counts, submitted_count=counts['Submitted'], verified_submitted_total_jod=str(submitted_total),
                not_verified_submitted_count=len(items)-counts['Submitted'],
                supplier_groups=list(groups.values()), items=outcome,
                note='Local journal at execution, not current ERPNext verification or realized recovery. '
                     'Only verified Submitted operations are included in supplier totals; '
                     'blocked, unconfirmed and pending items are not represented as submitted.')


class BatchEmails(n.EmailOperations):
    """One attempt per supplier group, atomically claiming each member PO."""
    def __init__(self, path='instance/ledgermind-email.sqlite3'):
        super().__init__(path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS batch_emails (
                batch_id TEXT NOT NULL, supplier_id TEXT NOT NULL, status TEXT NOT NULL,
                token TEXT NOT NULL, expires REAL NOT NULL, preview TEXT NOT NULL, error TEXT,
                updated TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(batch_id,supplier_id))''')

    def get_group(self, batch_id, supplier_id):
        _batch_id(batch_id)
        _supplier_id(supplier_id)
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT * FROM batch_emails WHERE batch_id=? AND supplier_id=?',
                             (batch_id, supplier_id)).fetchone()
            return dict(row) if row else None

    def groups(self, batch_id):
        _batch_id(batch_id)
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(
                'SELECT * FROM batch_emails WHERE batch_id=? ORDER BY supplier_id', (batch_id,))]

    @staticmethod
    def _check_members(db, preview):
        for member in preview['attachments']:
            row = db.execute('SELECT status, reference FROM submitted_emails WHERE po=?',
                             (member['po'],)).fetchone()
            if row and (row[0] != 'Preview' or row[1] != member['reference']):
                raise ValueError('A member already has an email attempt or different reference. '
                                 'No group send or automatic replay is allowed.')
            # Also reject a reference claimed under a different PO.
            other = db.execute('SELECT po FROM submitted_emails WHERE reference=?',
                               (member['reference'],)).fetchone()
            if other and other[0] != member['po']:
                raise ValueError('An email reference is already associated with another PO.')

    def check_members(self, preview):
        with closing(sqlite3.connect(self.path)) as db:
            self._check_members(db, preview)

    def prepare_group(self, batch_id, supplier_id, token, expires, preview):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self._check_members(db, preview)
            result = db.execute('''INSERT INTO batch_emails(batch_id,supplier_id,status,token,expires,preview)
                VALUES (?,?,'Preview',?,?,?) ON CONFLICT(batch_id,supplier_id) DO UPDATE SET
                token=excluded.token, expires=excluded.expires, preview=excluded.preview,
                error=NULL, updated=CURRENT_TIMESTAMP WHERE batch_emails.status='Preview' ''',
                (batch_id, supplier_id, token, expires, n._json(preview)))
            if result.rowcount != 1:
                raise ValueError('An email attempt already exists for this group. Do not resend.')

    def claim_group(self, batch_id, supplier_id, token, preview):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            updated = db.execute('''UPDATE batch_emails SET status='Sending', updated=CURRENT_TIMESTAMP
                WHERE batch_id=? AND supplier_id=? AND status='Preview' AND token=?
                AND expires>? AND preview=?''', (batch_id, supplier_id, token, time(), n._json(preview)))
            if updated.rowcount != 1:
                return False
            self._check_members(db, preview)
            for member in preview['attachments']:
                metadata = dict(configuration=preview['configuration'], subject=preview['subject'],
                                body=preview['body'], attachment=member['attachment'],
                                attachment_sha256=member['attachment_sha256'], fingerprint=member['fingerprint'],
                                batch_id=batch_id, supplier_id=supplier_id)
                # Replace only an unused individual preview; its old token can
                # no longer win a claim. Any send attempt blocks the whole group.
                changed = db.execute('''INSERT INTO submitted_emails(po,reference,status,token,expires,preview)
                    VALUES (?,?,'Sending',?,0,?) ON CONFLICT(po) DO UPDATE SET status='Sending',
                    token=excluded.token, expires=0, preview=excluded.preview, error=NULL,
                    updated=CURRENT_TIMESTAMP WHERE submitted_emails.status='Preview'
                    AND submitted_emails.reference=excluded.reference''',
                    (member['po'], member['reference'], token, n._json(metadata)))
                if changed.rowcount != 1:
                    raise RuntimeError('A member email state changed; group claim rolled back.')
            return True

    def finish_group(self, batch_id, supplier_id, token, state, error=None):
        if state not in ('Accepted', 'Unconfirmed'):
            raise ValueError('Invalid group notification result.')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('''SELECT preview FROM batch_emails WHERE batch_id=? AND supplier_id=?
                AND token=? AND status='Sending' ''', (batch_id, supplier_id, token)).fetchone()
            if not row:
                raise RuntimeError('Group claim missing. Inspect Sent Items; do not resend.')
            for member in json.loads(row[0])['attachments']:
                changed = db.execute('''UPDATE submitted_emails SET status=?, error=?, updated=CURRENT_TIMESTAMP
                    WHERE po=? AND reference=? AND token=? AND status='Sending' ''',
                    (state, error, member['po'], member['reference'], token))
                if changed.rowcount != 1:
                    raise RuntimeError('Member notification state changed; inspect Sent Items; do not resend.')
            db.execute('''UPDATE batch_emails SET status=?, error=?, updated=CURRENT_TIMESTAMP
                WHERE batch_id=? AND supplier_id=? AND token=? AND status='Sending' ''',
                (state, error, batch_id, supplier_id, token))


def _public(row):
    preview = json.loads(row['preview'])
    result = {k: row[k] for k in ('batch_id', 'supplier_id', 'status', 'error', 'updated')}
    result.update(supplier=preview['supplier'], amount_jod=preview['amount_jod'],
                  recipient=preview['configuration']['address'], provider=preview['configuration']['provider'],
                  subject=preview['subject'],
                  attachments=[{k: item[k] for k in ('po', 'reference', 'attachment', 'attachment_sha256')}
                               for item in preview['attachments']])
    if row['status'] == 'Preview':
        result['expired'] = row['expires'] <= time()
    elif row['status'] == 'Accepted':
        result['note'] = 'Provider accepted the request; inbox delivery is not confirmed.'
    else:
        result['note'] = 'Check the test mailbox and Sent Items. Do not retry automatically.'
    return result


def status(mail, batch_id, supplier_id=None):
    if supplier_id is not None:
        row = mail.get_group(batch_id, supplier_id)
        return _public(row) if row else None
    return dict(batch_id=batch_id, groups=[_public(row) for row in mail.groups(batch_id)])


def _message(summary, group):
    batch_id = summary['batch_id']
    subject = f'[Internal test] Batch debit note review | {batch_id}'
    lines = ['Dear Procurement Team,', '', f'Local LedgerMind batch {batch_id} ({summary["status"]}).',
             f'Supplier: {group["supplier"]} (ID: {group["supplier_id"]})',
             f'Verified submitted debit notes for this supplier: {group["submitted_count"]}.',
             f'Potential adjustment: JOD {Decimal(group["amount_jod"]):,.2f}.', '']
    for item in group['items']:
        lines.append(f'{item["po"]} | {item["reference"]} | JOD {Decimal(item["amount_jod"]):,.2f}')
    lines.extend(['', 'The attached summaries cover only these verified submitted documents in the local ERPNext POC.',
                  f'Across the batch: {summary["submitted_count"]} of {summary["planned_count"]} POs recorded '
                  f'as Submitted; {summary["not_verified_submitted_count"]} not verified as submitted '
                  '(pending, blocked or unconfirmed). No such items are attached.',
                  'Amounts are potential adjustments, not supplier agreement, settlement or cash recovered. '
                  'The exchange rate is illustrative; no stock movement.', '',
                  'Kind regards,', 'Procurement Team', '',
                  'Internal test only. Intended exclusively for the configured test mailbox, not a supplier.'])
    return n.email.edited_message(None, subject, '\n'.join(lines))


def _verify(api, operations, plans, runs, batch_id, supplier_id):
    execution._local(api)
    summary = report(operations, plans, runs, batch_id)
    if summary['status'] not in ('Completed', 'Stopped'):
        raise ValueError('Batch notification requires a terminal Completed or Stopped batch.')
    plan = plans.get(batch_id)
    if plan['erpnext_base'] != api.base or plan['plan_sha256'] != summary['plan_sha256']:
        raise ValueError('Saved ERPNext instance or batch plan differs.')
    group = next((g for g in summary['supplier_groups'] if g['supplier_id'] == supplier_id), None)
    if group is None:
        raise ValueError('No verified submitted documents for this exact supplier ID.')
    candidates = {item['po']: item for item in plan['candidates']}
    saved_cfg = json.loads(runs.get(batch_id)['review'])['configuration']
    snapshots = []
    for item in group['items']:
        doc, case, cfg = documents.verified_document(api, operations, item['po'])
        if (doc['name'] != item['reference'] or doc['supplier'] != supplier_id
                or case['supplier'] != group['supplier']
                or batches._money(case['amount']) != Decimal(item['amount_jod'])
                or not execution._case_matches(candidates[item['po']]['case'], case)
                or n._json(cfg) != n._json(saved_cfg)):
            raise ValueError('Fresh document does not match the supplier group.')
        operation = operations.get(item['po'])
        if (not operation or operation['status'] != 'Submitted' or operation['reference'] != doc['name']
                or json.loads(operation['evidence']).get('batch_id') != batch_id):
            raise ValueError('Local operation changed during document verification.')
        snapshots.append((item, doc, case, cfg))
    return summary, group, snapshots


def _bound_preview(api, configuration, summary, group, snapshots):
    subject, body = _message(summary, group)
    return dict(configuration=configuration, subject=subject, body=body,
                plan_sha256=summary['plan_sha256'], batch_status=summary['status'],
                counts=summary['counts'], supplier=group['supplier'], amount_jod=group['amount_jod'],
                attachments=[dict(po=item['po'], reference=item['reference'],
                                  attachment=f'LedgerMind-debit-note-{doc["name"]}.pdf',
                                  fingerprint=n._fingerprint(api, doc, case, cfg))
                             for item, doc, case, cfg in snapshots])


def prepare_email(api, operations, plans, runs, mail, batch_id, supplier_id, *, directory=DIRECTORY):
    _flags(sending=False)
    _batch_id(batch_id)
    _supplier_id(supplier_id)
    prior = mail.get_group(batch_id, supplier_id)
    if prior and prior['status'] != 'Preview':
        raise ValueError('A group email attempt already exists; no automatic replay.')
    configuration = n._configuration()
    summary, group, snapshots = _verify(api, operations, plans, runs, batch_id, supplier_id)
    preview = _bound_preview(api, configuration, summary, group, snapshots)
    mail.check_members(preview)
    token = secrets.token_hex(32)
    total = 0
    paths = []
    for item, (_, doc, case, cfg) in zip(preview['attachments'], snapshots):
        path = Path(documents.write_summary(doc, case, cfg, directory=Path(directory) / token)['pdf'])
        data = n._attachment(path)
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise ValueError('Combined attachments exceed the local 2 MiB limit; group email blocked.')
        item['attachment_sha256'] = n._digest(data)
        paths.append(dict(**item, pdf=str(path)))
    mail.prepare_group(batch_id, supplier_id, token, time() + n.PREVIEW_SECONDS, preview)
    return dict(batch_id=batch_id, supplier_id=supplier_id, supplier=group['supplier'], status='Preview',
                address=configuration['address'], provider=configuration['provider'], amount_jod=group['amount_jod'],
                subject=preview['subject'], body=preview['body'], attachments=paths, approval=token,
                expires_in_seconds=n.PREVIEW_SECONDS, note='Internal test preview only. Nothing sent.')


def verified_preview_files(api, operations, plans, runs, batch_id, supplier_id, preview,
                           document_token, *, directory=DIRECTORY):
    if not isinstance(document_token, str) or not re.fullmatch(r'[a-f0-9]{64}', document_token):
        raise ValueError('Invalid saved PDF identity.')
    configuration = n._configuration()
    if configuration != preview['configuration']:
        raise ValueError('Recipient or provider changed. Prepare a fresh preview.')
    summary, group, snapshots = _verify(api, operations, plans, runs, batch_id, supplier_id)
    expected = _bound_preview(api, configuration, summary, group, snapshots)
    if len(expected['attachments']) != len(preview['attachments']):
        raise ValueError('Group membership changed. Prepare a fresh preview.')
    files = []
    total = 0
    for item, saved in zip(expected['attachments'], preview['attachments']):
        if any(saved.get(k) != v for k, v in item.items()):
            raise ValueError('Group document changed. Prepare a fresh preview.')
        data = n._attachment(Path(directory) / document_token / item['attachment'])
        item['attachment_sha256'] = n._digest(data)
        if not secrets.compare_digest(item['attachment_sha256'], saved['attachment_sha256']):
            raise ValueError('Attachment changed. Prepare a fresh preview.')
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise ValueError('Combined attachments exceed the local 2 MiB limit.')
        files.append((item['attachment'], data))
    if expected != preview:
        raise ValueError('Group evidence or message changed. Prepare a fresh preview.')
    return configuration, files


def send_email(api, operations, plans, runs, mail, batch_id, supplier_id, *,
               approval, authorized=False, directory=DIRECTORY):
    if authorized is not True:
        raise ValueError('Explicit batch email authorization required.')
    _flags(sending=True)
    _batch_id(batch_id)
    _supplier_id(supplier_id)
    if not isinstance(approval, str) or not re.fullmatch(r'[a-f0-9]{64}', approval):
        raise ValueError('A current supplier-group approval token is required.')
    row = mail.get_group(batch_id, supplier_id)
    if not row or row['status'] != 'Preview' or row['token'] != approval or row['expires'] <= time():
        raise ValueError('Group preview expired, replaced, missing or already attempted.')
    preview = json.loads(row['preview'])
    configuration, files = verified_preview_files(api, operations, plans, runs, batch_id, supplier_id,
                                                 preview, approval, directory=directory)
    if not mail.claim_group(batch_id, supplier_id, approval, preview):
        raise ValueError('Group preview expired or another worker already claimed it.')
    try:
        provider = n.email.send('SUPPLIER', configuration['address'], preview['subject'], preview['body'], files=files)
        if provider != configuration['provider']:
            raise RuntimeError('Unexpected provider result.')
    except Exception as exc:
        mail.finish_group(batch_id, supplier_id, approval, 'Unconfirmed',
                          error=n.email.failure_reason(exc))
    else:
        mail.finish_group(batch_id, supplier_id, approval, 'Accepted')
    return status(mail, batch_id, supplier_id)



def diagnose_email(mail, batch_id, supplier_id, *, directory=DIRECTORY):
    """Validate the persisted attachment payload and Graph auth; never send/claim/reset."""
    _flags(sending=False)
    _batch_id(batch_id)
    _supplier_id(supplier_id)
    row = mail.get_group(batch_id, supplier_id)
    if not row:
        raise ValueError('Saved group email preview or attempt required.')
    token = row['token']
    if not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{64}', token):
        raise ValueError('Invalid saved attachment identity.')
    preview = json.loads(row['preview'])
    configuration = n._configuration()
    if configuration != preview['configuration'] or configuration['provider'] != 'Microsoft Graph':
        raise ValueError('Original configured Outlook internal recipient required for diagnosis.')
    files = []
    total = 0
    for item in preview['attachments']:
        ref = item['reference']
        if not isinstance(ref, str) or not re.fullmatch(r'ACC-PINV-[A-Za-z0-9-]{1,80}', ref):
            raise ValueError('Invalid saved debit note reference.')
        name = f'LedgerMind-debit-note-{ref}.pdf'
        if item['attachment'] != name:
            raise ValueError('Invalid saved attachment name.')
        data = n._attachment(Path(directory) / token / name)
        if not secrets.compare_digest(item['attachment_sha256'], n._digest(data)):
            raise ValueError('Saved PDF attachment changed; diagnostic blocked.')
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise ValueError('Combined attachments exceed the local 2 MiB limit.')
        files.append((name, data))
    report = dict(batch_id=batch_id, supplier_id=supplier_id, recorded_email_status=row['status'],
                  attachment_count=len(files), combined_bytes=total, send_attempted=False)
    try:
        result = n.email.diagnose_outlook(configuration['address'], preview['subject'], preview['body'],
                                          files=files)
    except n.email.OutlookError as exc:
        report.update(status='Diagnostic failed', error=n.email.failure_reason(exc))
    else:
        report.update(result)
    report['note'] = 'Diagnostic only; no email sent and original notification state unchanged.'
    return report
