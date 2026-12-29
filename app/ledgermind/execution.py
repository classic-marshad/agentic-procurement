"""Explicitly authorized, sequential local batch execution.

A review binds one immutable plan and verified accounting configuration.
No supplier creation, PDFs, emails, retries or automatic crash recovery.
"""
import json
import os
import re
import secrets
import sqlite3
from contextlib import closing
from decimal import Decimal, InvalidOperation
from pathlib import Path
from time import time
from urllib.parse import urlsplit

from app.erpnext import fields, poc, posting
from app.ledgermind import batches, flags, workflow


APPROVAL_SECONDS = 900
_UNBOUND = object()


def _case_matches(saved, fresh):
    try:
        if any(saved[k] != fresh[k] for k in ('poc', 'po', 'invoice', 'currency', 'supplier')):
            return False
        if any(Decimal(str(saved[k])) != Decimal(str(fresh[k])) for k in ('amount', 'gross', 'adjusted')):
            return False
        for index, key in enumerate(fields.LABELS):
            old, new = saved['evidence'][key], fresh['evidence'][key]
            if (old != new if index < 3 else Decimal(str(old)) != Decimal(str(new))):
                return False
        return set(saved['evidence']) == set(fresh['evidence']) == set(fields.LABELS)
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return False


def _local(api):
    parsed = urlsplit(api.base)
    if (not poc.enabled() or parsed.scheme not in ('http', 'https')
            or parsed.hostname not in ('localhost', '127.0.0.1', '::1')
            or parsed.username or parsed.password):
        raise ValueError('Batch execution is limited to the enabled local ERPNext POC.')


def _plan(api, plans, batch_id):
    _local(api)
    plan = plans.get(batch_id)
    if not plan or plan['status'] != 'Planned' or plan['execution_authorized'] is not False:
        raise ValueError('A nonempty saved planning snapshot is required.')
    if plan['erpnext_base'] != api.base or plan['currency'] != 'JOD':
        raise ValueError('Plan ERPNext instance or currency differs.')
    cap = batches._limits(plan['requested_count'], plan['max_total_jod'], plan['scan_limit'])
    items = plan['candidates']
    if not isinstance(items, list) or not 1 <= len(items) == plan['selected_count'] <= plan['requested_count']:
        raise ValueError('Invalid planned candidate count.')
    seen, total = set(), Decimal('0.00')
    for item in items:
        po, case = item['po'], item['case']
        if (not isinstance(po, str) or not re.fullmatch(r'CF25[\w/-]{1,90}', po) or po in seen
                or case['po'] != po or case['invoice'] != po or case['poc'] is not True
                or case['currency'] != 'JOD' or case['supplier'] != item['supplier']
                or case['evidence']['po_number'] != po or case['evidence']['supplier_name'] != item['supplier']):
            raise ValueError('Invalid or duplicate candidate identity.')
        if item['supplier_action'] != 'existing' or not isinstance(item['supplier_id'], str) or not item['supplier_id'].strip():
            raise ValueError('This batch execution milestone requires existing verified suppliers; replan or review supplier setup separately.')
        amount = batches._money(item['amount_jod'])
        if amount != batches._money(case['amount']) or amount != batches._money(case['evidence']['net_potential_recovery_JOD']):
            raise ValueError('Planned candidate amount mismatch.')
        total += amount
        seen.add(po)
    if total > cap or total != batches._money(plan['total_potential_recovery_jod']) or cap - total != Decimal(plan['remaining_cap_jod']):
        raise ValueError('Planned batch total or cap mismatch.')
    return plan


def _fresh_case(api, operations, item):
    po = item['po']
    if operations.get(po) is not None or batches.active_reference(api, po):
        raise ValueError(f'{po}: existing LedgerMind operation or ERPNext reference.')
    case = poc.snapshot(api, po)
    supplier = api.supplier_id(case['supplier'])
    if not _case_matches(item['case'], case) or supplier != item['supplier_id']:
        raise ValueError(f'{po}: current evidence or supplier differs from the saved plan. Replan.')
    if operations.get(po) is not None or batches.active_reference(api, po):
        raise ValueError(f'{po}: a reference appeared during review. Replan.')
    return case


def _only_draft(api, po, name):
    """Match exactly our own standalone draft before submission, not another PO or return."""
    checks = (
        ('Purchase Order', [['name', '=', po], ['docstatus', '!=', 2]], []),
        ('Purchase Invoice', [['bill_no', '=', 'POC-' + po], ['docstatus', '!=', 2]], [name]),
        ('Purchase Invoice', [['custom_dbx_po_number', '=', po], ['docstatus', '!=', 2]], [name]),
        ('Purchase Invoice', [['Purchase Invoice Item', 'purchase_order', '=', po], ['docstatus', '!=', 2]], []),
    )
    for kind, filters, expected in checks:
        rows = api.request(kind, params={'filters': json.dumps(filters), 'fields': '["name"]', 'limit_page_length': 2})
        if not isinstance(rows, list) or [row.get('name') for row in rows] != expected:
            raise ValueError(f'{po}: ERPNext references changed before submission.')


class BatchRuns:
    """Durable one-attempt execution journal, independently of the immutable plan."""
    def __init__(self, path='instance/ledgermind-batches.sqlite3'):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS batch_runs (
                batch_id TEXT PRIMARY KEY, status TEXT NOT NULL, token TEXT NOT NULL,
                expires REAL NOT NULL, review TEXT NOT NULL, error TEXT,
                updated TEXT DEFAULT CURRENT_TIMESTAMP)''')
            db.execute('''CREATE TABLE IF NOT EXISTS batch_run_items (
                batch_id TEXT NOT NULL, po TEXT NOT NULL, ordinal INTEGER NOT NULL,
                amount_jod TEXT NOT NULL, status TEXT NOT NULL, operation_status TEXT,
                reference TEXT, error TEXT, updated TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(batch_id,po))''')

    def get(self, batch_id):
        if not isinstance(batch_id, str) or not re.fullmatch(r'[a-f0-9]{32}', batch_id):
            raise ValueError('Invalid batch ID.')
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT * FROM batch_runs WHERE batch_id=?', (batch_id,)).fetchone()
            if not row:
                return None
            items = db.execute('SELECT * FROM batch_run_items WHERE batch_id=? ORDER BY ordinal', (batch_id,)).fetchall()
            return dict(row, items=[dict(item) for item in items])

    def prepare(self, plan, token, expires, review, *, expected_token=_UNBOUND):
        batch_id = plan['batch_id']
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if expected_token is not _UNBOUND:
                prior = db.execute('SELECT status,token FROM batch_runs WHERE batch_id=?', (batch_id,)).fetchone()
                if ((prior is None and expected_token is not None)
                        or (prior is not None and (prior[0] != 'Ready' or prior[1] != expected_token))):
                    raise ValueError('Batch review changed since verification. Review again.')
            result = db.execute('''INSERT INTO batch_runs(batch_id,status,token,expires,review)
                VALUES (?,'Ready',?,?,?) ON CONFLICT(batch_id) DO UPDATE SET token=excluded.token,
                expires=excluded.expires, review=excluded.review, error=NULL, updated=CURRENT_TIMESTAMP
                WHERE batch_runs.status='Ready' ''', (batch_id, token, expires, batches._json(review)))
            if result.rowcount != 1:
                raise ValueError('Batch has already been attempted; no automatic replay.')
            db.execute('DELETE FROM batch_run_items WHERE batch_id=?', (batch_id,))
            db.executemany('''INSERT INTO batch_run_items(batch_id,po,ordinal,amount_jod,status)
                VALUES (?,?,?,?,'Pending')''', [(batch_id, item['po'], i, item['amount_jod'])
                                               for i, item in enumerate(plan['candidates'])])

    def claim(self, batch_id, token):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            # Only one batch runner at a time in this database; interrupted
            # Running rows deliberately block new batch execution.
            if db.execute("SELECT 1 FROM batch_runs WHERE status='Running' LIMIT 1").fetchone():
                return False
            return db.execute('''UPDATE batch_runs SET status='Running', updated=CURRENT_TIMESTAMP
                WHERE batch_id=? AND token=? AND status='Ready' AND expires>?''', (batch_id, token, time())).rowcount == 1

    def mark_item(self, batch_id, po, previous, status, *, operation_status=None, reference=None, error=None):
        if (previous, status) not in {('Pending', 'Processing'), ('Processing', 'Submitted'),
                                       ('Processing', 'Blocked'), ('Processing', 'Unconfirmed')}:
            raise ValueError('Invalid batch item transition.')
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute('''UPDATE batch_run_items SET status=?, operation_status=?, reference=?,
                    error=?, updated=CURRENT_TIMESTAMP WHERE batch_id=? AND po=? AND status=?
                    AND EXISTS (SELECT 1 FROM batch_runs WHERE batch_id=? AND status='Running')''',
                    (status, operation_status, reference, error, batch_id, po, previous, batch_id)).rowcount
            if changed != 1:
                raise RuntimeError('Batch item state changed. Inspect operation and ERPNext; do not retry.')

    def finish(self, batch_id, status, error=None):
        if status not in ('Completed', 'Stopped'):
            raise ValueError('Invalid batch terminal state.')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if status == 'Completed' and db.execute('''SELECT 1 FROM batch_run_items
                    WHERE batch_id=? AND status!='Submitted' LIMIT 1''', (batch_id,)).fetchone():
                raise RuntimeError('Cannot complete a batch with unfinished items.')
            if db.execute('''UPDATE batch_runs SET status=?, error=?, updated=CURRENT_TIMESTAMP
                    WHERE batch_id=? AND status='Running' ''', (status, error, batch_id)).rowcount != 1:
                raise RuntimeError('Batch state changed. Inspect ERPNext before further action.')


def status(runs, batch_id):
    row = runs.get(batch_id)
    if row is None:
        return None
    review = json.loads(row['review'])
    items = [{k: item[k] for k in ('po', 'amount_jod', 'status', 'operation_status', 'reference', 'error', 'updated')}
             for item in row['items']]
    submitted = [item for item in items if item['status'] == 'Submitted']
    result = dict(batch_id=batch_id, status=row['status'], error=row['error'], updated=row['updated'],
                  plan_sha256=review['plan_sha256'], accounting_configuration=review['configuration'],
                  planned_total_jod=review['total_jod'], submitted_count=len(submitted),
                  verified_submitted_total_jod=str(sum((Decimal(item['amount_jod']) for item in submitted), Decimal('0.00'))),
                  items=items)
    if row['status'] == 'Ready':
        result['expired'] = row['expires'] <= time()
    if row['status'] in ('Running', 'Stopped'):
        result['note'] = 'Do not replay. Inspect individual PO operations and ERPNext; pending items were not attempted.'
    return result


def verify_batch(api, operations, plans, runs, batch_id):
    """Fresh read-only facts from the same validation used for execution approval."""
    plan = _plan(api, plans, batch_id)
    prior = runs.get(batch_id)
    if prior and prior['status'] != 'Ready':
        raise ValueError('Batch already attempted. Inspect batch-status.')
    cfg = posting.read_configuration(api)
    for item in plan['candidates']:
        _fresh_case(api, operations, item)
    # Detect references or claims that appeared while another member was checked.
    for item in plan['candidates']:
        if operations.get(item['po']) is not None or batches.active_reference(api, item['po']):
            raise ValueError('A selected PO acquired an operation or ERPNext reference. Replan.')
    review = dict(plan_sha256=plan['plan_sha256'], configuration=cfg, total_jod=plan['total_potential_recovery_jod'])
    return plan, review, prior['token'] if prior else None


def review_batch(api, operations, plans, runs, batch_id, *, expected=None):
    """Prepare the existing CLI-compatible token; optionally bind a prior UI preview."""
    plan, review, previous_token = verify_batch(api, operations, plans, runs, batch_id)
    if expected is not None and (batches._json(review) != batches._json(expected['review'])
                                 or previous_token != expected['prior_token']):
        raise ValueError('Reviewed plan, configuration or prior approval changed. Review again.')
    cfg = review['configuration']
    token = secrets.token_hex(32)
    # A dashboard preview must not overwrite a newer concurrent Ready token.
    if expected is None:
        runs.prepare(plan, token, time() + APPROVAL_SECONDS, review)
    else:
        runs.prepare(plan, token, time() + APPROVAL_SECONDS, review, expected_token=previous_token)
    return dict(batch_id=batch_id, status='Ready', plan_sha256=plan['plan_sha256'],
                approval=token, expires_in_seconds=APPROVAL_SECONDS,
                accounting_configuration=cfg, max_total_jod=plan['max_total_jod'],
                total_jod=plan['total_potential_recovery_jod'],
                total_company_currency_inr=str(Decimal(plan['total_potential_recovery_jod']) * cfg['rate']),
                candidates=[{k: item[k] for k in ('po', 'supplier', 'supplier_id', 'amount_jod')} for item in plan['candidates']],
                note='Review only. No ERPNext writes. Local POC exchange rate/accounting requires finance validation.')


def execute_batch(api, operations, plans, runs, batch_id, *, approval, authorized=False):
    if authorized is not True or any(flags.get(k) != '1' for k in
            ('LEDGERMIND_BATCH_EXECUTE', 'LEDGERMIND_POSTING_DRAFTS', 'LEDGERMIND_AUTO_SUBMIT')):
        raise ValueError('Batch execution requires explicit authorization and all three posting flags.')
    if any(flags.get(key, '0') != '0' for key in ('LEDGERMIND_EMAIL_SEND', 'LEDGERMIND_BATCH_EMAIL_SEND')):
        raise ValueError('Keep email sending disabled during batch execution.')
    if not isinstance(approval, str) or not re.fullmatch(r'[a-f0-9]{64}', approval):
        raise ValueError('A current batch review approval token is required.')
    plan = _plan(api, plans, batch_id)
    row = runs.get(batch_id)
    if not row or row['status'] != 'Ready' or row['token'] != approval or row['expires'] <= time():
        raise ValueError('Batch review expired, replaced, missing or already attempted.')
    review = json.loads(row['review'])
    cfg = posting.configuration(api)
    if (review['plan_sha256'] != plan['plan_sha256'] or review['total_jod'] != plan['total_potential_recovery_jod']
            or batches._json(cfg) != batches._json(review['configuration'])):
        raise ValueError('Reviewed plan or accounting configuration changed. Review again.')
    if [(i['po'], i['amount_jod'], i['status']) for i in row['items']] != [
            (i['po'], i['amount_jod'], 'Pending') for i in plan['candidates']]:
        raise ValueError('Saved execution items differ from reviewed plan.')
    # Validate all cases BEFORE claiming the batch or creating anything.
    for item in plan['candidates']:
        _fresh_case(api, operations, item)
    if not runs.claim(batch_id, approval):
        raise ValueError('Batch review expired, was already claimed, or another batch is Running.')
    for item in plan['candidates']:
        po = item['po']
        runs.mark_item(batch_id, po, 'Pending', 'Processing')

        def check(case, current_cfg, supplier):
            if (not _case_matches(item['case'], case) or supplier != item['supplier_id']
                    or supplier is None or current_cfg != cfg):
                raise ValueError(f'{po}: approved evidence, supplier or accounting configuration changed.')

        def before_write(case, current_cfg, supplier):
            check(case, current_cfg, supplier)
            if batches.active_reference(api, po):
                raise ValueError(f'{po}: an ERPNext reference appeared before draft creation.')

        def before_submit(case, current_cfg, supplier, name):
            check(case, current_cfg, supplier)
            fresh = poc.source_snapshot(po)
            check(fresh, current_cfg, api.supplier_id(fresh['supplier']))
            _only_draft(api, po, name)

        try:
            # Recheck the specific case after any prior case completed.
            _fresh_case(api, operations, item)
        except Exception as exc:
            runs.mark_item(batch_id, po, 'Processing', 'Blocked', error=type(exc).__name__ + ': pre-write verification failed.')
            runs.finish(batch_id, 'Stopped', error=f'{po}: blocked before processing; inspect and replan remaining cases.')
            return status(runs, batch_id)
        try:
            result = workflow.process(api, operations, po, authorized=True, batch_id=batch_id,
                                      before_write=before_write, before_submit=before_submit)
            if not result or result['status'] != 'Submitted':
                raise RuntimeError('Single PO did not finish as Submitted.')
            saved = json.loads(result['evidence'])
            if saved.get('batch_id') != batch_id or not result.get('reference'):
                raise RuntimeError('Submitted operation identity could not be verified.')
            check(saved['case'], {**saved['cfg'], 'rate': Decimal(saved['cfg']['rate'])}, saved['supplier'])
        except Exception as exc:
            current = operations.get(po) or {}
            runs.mark_item(batch_id, po, 'Processing', 'Unconfirmed', operation_status=current.get('status'),
                           reference=current.get('reference'), error=type(exc).__name__ + ': inspect PO operation and ERPNext.')
            runs.finish(batch_id, 'Stopped', error=f'{po}: submission unconfirmed or blocked. No further POs attempted.')
            return status(runs, batch_id)
        runs.mark_item(batch_id, po, 'Processing', 'Submitted', operation_status='Submitted', reference=result['reference'])
    runs.finish(batch_id, 'Completed')
    return status(runs, batch_id)
