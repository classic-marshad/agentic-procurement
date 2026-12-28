"""Read-only, bounded batch planning for the standalone local POC.

A plan is an evidence snapshot, not execution authorization. Only the local
plan database is written. Nothing is claimed in the operation store.
"""
import hashlib
import json
import re
import secrets
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

from app.databricks.client import get_overbilling_cases
from app.erpnext import fields, poc


MAX_BATCH_SIZE = 20
MAX_SCAN_ROWS = 150
PAGE_SIZE = 25
MAX_TOTAL_JOD = Decimal('1000000.00')
CENT = Decimal('0.01')


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str, allow_nan=False)


def _digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _money(value):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount <= 0 or amount != amount.quantize(CENT):
            raise ValueError('Expected a positive JOD amount with at most two decimal places.')
        return amount.quantize(CENT)
    except (InvalidOperation, TypeError) as exc:
        raise ValueError('Invalid JOD amount.') from exc


def _limits(limit, max_total_jod, scan_limit):
    if type(limit) is not int or not 1 <= limit <= MAX_BATCH_SIZE:
        raise ValueError(f'Choose a batch size from 1 to {MAX_BATCH_SIZE}.')
    if type(scan_limit) is not int or not limit <= scan_limit <= MAX_SCAN_ROWS:
        raise ValueError(f'Scan limit must be at least the batch size and at most {MAX_SCAN_ROWS}.')
    cap = _money(max_total_jod)
    if cap > MAX_TOTAL_JOD:
        raise ValueError(f'Batch cap cannot exceed JOD {MAX_TOTAL_JOD:,.2f} in this local POC.')
    return cap


class BatchPlans:
    """Durable immutable planning snapshots; no execution state in milestone 3A."""
    def __init__(self, path='instance/ledgermind-batches.sqlite3'):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS batch_plans (
                batch_id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL, created TEXT NOT NULL)''')

    def save(self, plan):
        payload = _json(plan)
        digest = _digest(payload)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT INTO batch_plans(batch_id,payload,payload_sha256,created) VALUES (?,?,?,?)',
                       (plan['batch_id'], payload, digest, plan['created_utc']))
        return dict(json.loads(payload), plan_sha256=digest)

    def get(self, batch_id):
        if not isinstance(batch_id, str) or not re.fullmatch(r'[a-f0-9]{32}', batch_id):
            raise ValueError('Invalid batch ID.')
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT payload,payload_sha256 FROM batch_plans WHERE batch_id=?',
                             (batch_id,)).fetchone()
        if row is None:
            return None
        payload, digest = row
        if not secrets.compare_digest(_digest(payload), digest):
            raise ValueError('Saved plan checksum mismatch. Inspect the local database.')
        plan = json.loads(payload)
        if plan.get('schema_version') != 1 or plan.get('batch_id') != batch_id:
            raise ValueError('Saved plan identity or schema mismatch.')
        return dict(plan, plan_sha256=digest)


def active_reference(api, po):
    """Name-only exact checks, including draft invoices linked in item rows."""
    checks = (
        ('Purchase Order', [['name', '=', po], ['docstatus', '!=', 2]]),
        ('Purchase Invoice', [['bill_no', '=', 'POC-' + po], ['docstatus', '!=', 2]]),
        ('Purchase Invoice', [['custom_dbx_po_number', '=', po], ['docstatus', '!=', 2]]),
        ('Purchase Invoice', [['Purchase Invoice Item', 'purchase_order', '=', po],
                              ['docstatus', '!=', 2]]),
    )
    for kind, filters in checks:
        rows = api.request(kind, params={'filters': json.dumps(filters),
                           'fields': '["name"]', 'limit_page_length': 1})
        if not isinstance(rows, list) or any(not isinstance(r, dict) or not r.get('name') for r in rows):
            raise RuntimeError('Unexpected ERPNext reference lookup response.')
        if rows:
            return True
    return False


def _same_evidence(row, case):
    """Compare the ranked row with the fresh exact-PO snapshot."""
    try:
        for index, key in enumerate(fields.LABELS):
            if key not in row:
                return False
            value = row[key]
            saved = case['evidence'][key]
            if index < 3:
                actual = 'Unavailable' if value is None else str(value)
                if key == 'supplier_name':
                    actual = actual.strip()
                if actual != saved:
                    return False
            elif Decimal(str(value)) != Decimal(saved):
                return False
        return True
    except (KeyError, InvalidOperation, TypeError, ValueError):
        return False


_SNAPSHOT_BLOCKS = ('ERPNext POC requires one current overbilling row',
                    'ERPNext needs a valid Databricks supplier name',
                    'ERPNext POC blocked.', 'ERPNext already has', 'Too many linked rows')
_SUPPLIER_BLOCKS = ('ERPNext supplier match is ambiguous', 'ERPNext supplier is disabled')


def plan_batch(api, operations, plans, *, limit, max_total_jod, scan_limit=50):
    cap = _limits(limit, max_total_jod, scan_limit)
    parsed = urlsplit(api.base)
    if (not poc.enabled() or parsed.scheme not in ('http', 'https')
            or parsed.hostname not in ('localhost', '127.0.0.1', '::1')
            or parsed.username or parsed.password):
        raise ValueError('Batch planning is limited to the enabled local ERPNext POC.')
    selected, skipped, seen = [], [], set()
    total = Decimal('0.00')
    scanned = offset = 0
    stop = 'scan_limit'

    def skip(po, reason):
        skipped.append(dict(po=po, reason=reason))

    while scanned < scan_limit:
        page_size = min(PAGE_SIZE, scan_limit - offset)
        rows = get_overbilling_cases.invoke({'limit': page_size, 'offset_rows': offset})
        if not isinstance(rows, list) or len(rows) > page_size:
            raise RuntimeError('Unexpected Databricks candidate page response.')
        if not rows:
            stop = 'source_exhausted'
            break
        offset += len(rows)
        for row in rows:
            scanned += 1
            po = row.get('po_number') if isinstance(row, dict) else None
            if not isinstance(po, str) or not re.fullmatch(r'CF25[\w/-]{1,90}', po):
                skip(None, 'invalid_po')
                continue
            if po in seen:
                skip(po, 'duplicate_candidate_row')
                continue
            seen.add(po)
            if operations.get(po) is not None:
                skip(po, 'existing_ledgermind_operation')
                continue
            try:
                listed_amount = _money(row['net_potential_recovery_JOD'])
            except (KeyError, ValueError):
                skip(po, 'invalid_amount')
                continue
            if listed_amount > cap - total:
                skip(po, 'exceeds_remaining_cap')
                continue
            if active_reference(api, po):
                skip(po, 'existing_erpnext_reference')
                continue
            # Exact fresh snapshot uses the existing single-PO eligibility rules,
            # and rejects ambiguous warehouse matches and linked ERP records.
            try:
                case = poc.snapshot(api, po)
            except ValueError as exc:
                if str(exc).startswith(_SNAPSHOT_BLOCKS):
                    skip(po, 'snapshot_not_eligible')
                    continue
                raise
            if (case.get('po') != po or case.get('currency') != 'JOD' or case.get('poc') is not True
                    or not _same_evidence(row, case) or _money(case['amount']) != listed_amount):
                skip(po, 'source_evidence_changed')
                continue
            try:
                supplier_id = api.supplier_id(case['supplier'])
            except ValueError as exc:
                if str(exc).startswith(_SUPPLIER_BLOCKS):
                    skip(po, 'supplier_not_eligible')
                    continue
                raise
            if supplier_id is not None and (not isinstance(supplier_id, str) or not supplier_id.strip()):
                raise RuntimeError('Unexpected supplier lookup response.')
            # Recheck exact references/local claims after the source lookup. These
            # are still observations, not reservations; execution must revalidate.
            if operations.get(po) is not None:
                skip(po, 'existing_ledgermind_operation')
                continue
            if active_reference(api, po):
                skip(po, 'existing_erpnext_reference')
                continue
            total += listed_amount
            selected.append(dict(po=po, supplier=case['supplier'], supplier_id=supplier_id,
                                 supplier_action='existing' if supplier_id else 'creation_required',
                                 amount_jod=str(listed_amount), case=case))
            if len(selected) == limit:
                stop = 'requested_count_reached'
                break
            if total == cap:
                stop = 'cap_reached'
                break
        if stop in ('requested_count_reached', 'cap_reached'):
            break
        if len(rows) < page_size:
            stop = 'source_exhausted'
            break
    # Save only after all required checks for this bounded scan succeeded.
    skipped_counts = dict(sorted(Counter(item['reason'] for item in skipped).items()))
    plan = dict(schema_version=1, batch_id=secrets.token_hex(16),
                created_utc=datetime.now(timezone.utc).isoformat(),
                status='Planned' if selected else 'Empty', execution_authorized=False,
                source='Databricks + local ERPNext', erpnext_base=api.base,
                currency='JOD', requested_count=limit, scan_limit=scan_limit,
                scanned_rows=scanned, selected_count=len(selected),
                max_total_jod=str(cap), total_potential_recovery_jod=str(total),
                remaining_cap_jod=str(cap - total), stop_reason=stop,
                skipped_counts=skipped_counts, skipped=skipped, candidates=selected,
                note='Read-only local POC plan. No reservation, posting, supplier creation, PDF or email. '
                     'Candidates must be revalidated and separately authorized before execution. '
                     'Only the bounded scan was considered; amounts are potential adjustments, not realized recovery.')
    return plans.save(plan)
