"""Read-only local journal overview and explicitly triggered candidate scan.

The overview has no ERP/warehouse calls. The separate scan reads the ranked
warehouse report and exact ERPNext references, but cannot authorize writes.

Do not instantiate the write-capable journal stores here: their constructors
create databases/tables. Each existing database is read in a separate SQLite
read transaction. The result is historical, not a cross-database snapshot.
"""
import json
import re
import secrets
import sqlite3
from collections import Counter
from contextlib import contextmanager, closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from time import time
from threading import Lock

from flask import Blueprint, current_app, request, session

from app.erpnext.client import ERPNext
from app.ledgermind import batches, documents, execution

INSTANCE_DIRECTORY = Path('instance')
LIMIT = 100
BATCH_LIMIT = 50
CANDIDATE_LIMIT = 20
_scan_lock = Lock()
OPERATION_STATES = {'Preparing', 'Creating', 'Draft received', 'Draft verified',
                    'Draft reconciled', 'Submitting', 'Submitted', 'Unconfirmed'}
RUN_STATES = {'Ready', 'Running', 'Completed', 'Stopped'}
ITEM_STATES = {'Pending', 'Processing', 'Submitted', 'Blocked', 'Unconfirmed'}
EMAIL_STATES = {'Preview', 'Sending', 'Accepted', 'Unconfirmed'}

bp = Blueprint('ledgermind_dashboard', __name__)


@contextmanager
def _read_db(path):
    if not path.exists():
        yield None
        return
    # mode=ro refuses to create a missing file, including a removal race.
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro',
                                 uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        yield db


def _table(db, name):
    return db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _recent(db, table, sql, limit=LIMIT):
    if not _table(db, table):
        return dict(state='not_initialized', has_more=False, limit=limit, rows=[])
    rows = [dict(row) for row in db.execute(sql, (limit + 1,))]
    return dict(state='available', has_more=len(rows) > limit, limit=limit, rows=rows[:limit])


def _state(value, allowed):
    if value not in allowed:
        raise ValueError('Unexpected journal state.')
    return value


def _identity(value, pattern):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError('Invalid journal identity.')
    return value


def _po(value):
    return _identity(value, r'CF25[\w/-]{1,90}')


def _ref(value):
    return _identity(value, r'ACC-PINV-[A-Za-z0-9-]{1,80}')


def _batch(value):
    return _identity(value, r'[a-f0-9]{32}')


def _amount(value):
    # Reuse the existing amount rule; zero is valid only for an empty plan.
    return batches._money(value)


def _operations(db):
    section = _recent(db, 'operations', '''
        SELECT po,status,reference,evidence,updated FROM operations
        ORDER BY updated DESC,po LIMIT ?''')
    total, submitted, refs = Decimal('0.00'), 0, set()

    class SavedRow:
        def __init__(self, row):
            self.row = row

        def get(self, po):
            return self.row if self.row['po'] == po else None

    for row in section['rows']:
        po = _po(row['po'])
        _state(row['status'], OPERATION_STATES)
        row['supplier'] = row['amount_jod'] = None
        if row['reference'] is not None:
            _ref(row['reference'])
        if row['status'] == 'Submitted':
            # Same saved-evidence validation as PDF export, without ERP readback.
            name, case, _, _ = documents._context(SavedRow(row), po)
            if name in refs:
                raise ValueError('Duplicate submitted reference in visible operations.')
            refs.add(name)
            amount = _amount(case['amount'])
            total += amount
            submitted += 1
            row.update(supplier=case['supplier'], amount_jod=str(amount))
        # Do not expose raw evidence, configuration or stored exception messages.
        del row['evidence']
    section.update(submitted_count=submitted, submitted_total_jod=str(total))
    return section


def _plans(db):
    section = _recent(db, 'batch_plans', '''
        SELECT batch_id,payload,payload_sha256,created FROM batch_plans
        ORDER BY created DESC,batch_id LIMIT ?''', BATCH_LIMIT)
    has_runs = _table(db, 'batch_runs')
    has_items = _table(db, 'batch_run_items')
    for row in section['rows']:
        batch_id = _batch(row['batch_id'])
        payload, digest = row.pop('payload'), row.pop('payload_sha256')
        if not secrets.compare_digest(batches._digest(payload), digest):
            raise ValueError('Saved plan checksum mismatch.')
        plan = json.loads(payload)
        if (plan['schema_version'] != 1 or plan['batch_id'] != batch_id
                or plan['currency'] != 'JOD' or plan['execution_authorized'] is not False):
            raise ValueError('Invalid saved plan.')
        candidates = plan['candidates']
        count = plan['selected_count']
        cap = batches._limits(plan['requested_count'], plan['max_total_jod'], plan['scan_limit'])
        if (type(count) is not int or not isinstance(candidates, list)
                or not 0 <= count == len(candidates) <= plan['requested_count']
                or plan['status'] != ('Planned' if count else 'Empty')
                or len({_po(item['po']) for item in candidates}) != count):
            raise ValueError('Invalid saved plan candidate count.')
        total = sum((_amount(item['amount_jod']) for item in candidates), Decimal('0.00'))
        if (total > cap or total != Decimal(plan['total_potential_recovery_jod'])
                or cap - total != Decimal(plan['remaining_cap_jod'])):
            raise ValueError('Invalid saved plan totals.')
        row.update(status=plan['status'], planned_count=count, planned_total_jod=str(total),
                   cap_jod=str(cap), recorded_submitted_count=0, updated=row['created'], expired=False)
        run = db.execute('SELECT status,updated,expires FROM batch_runs WHERE batch_id=?',
                         (batch_id,)).fetchone() if has_runs else None
        if run:
            if not has_items or not count:
                raise ValueError('Incomplete execution journal.')
            items = db.execute('SELECT po,status,amount_jod FROM batch_run_items WHERE batch_id=? ORDER BY ordinal LIMIT ?',
                               (batch_id, batches.MAX_BATCH_SIZE + 1)).fetchall()
            if [(item['po'], _amount(item['amount_jod'])) for item in items] != [
                    (item['po'], _amount(item['amount_jod'])) for item in candidates]:
                raise ValueError('Batch items differ from plan.')
            states = [_state(item['status'], ITEM_STATES) for item in items]
            status = _state(run['status'], RUN_STATES)
            if (status == 'Completed' and any(s != 'Submitted' for s in states)
                    or status == 'Ready' and any(s != 'Pending' for s in states)
                    or status == 'Stopped' and ('Processing' in states or all(s == 'Submitted' for s in states))):
                raise ValueError('Inconsistent batch state.')
            row.update(status=status, updated=run['updated'], recorded_submitted_count=states.count('Submitted'),
                       expired=status == 'Ready' and run['expires'] <= time())
    return section


def _emails(db):
    per_po = _recent(db, 'submitted_emails', '''
        SELECT po,reference,status,updated,expires FROM submitted_emails
        ORDER BY updated DESC,po LIMIT ?''')
    groups = _recent(db, 'batch_emails', '''
        SELECT batch_id,supplier_id,status,updated,expires FROM batch_emails
        ORDER BY updated DESC,batch_id,supplier_id LIMIT ?''')
    recovery = _recent(db, 'batch_email_recoveries', '''
        SELECT batch_id,supplier_id,status,updated,expires,original FROM batch_email_recoveries
        ORDER BY updated DESC,batch_id,supplier_id LIMIT ?''')
    for row in per_po['rows']:
        _po(row['po'])
        _ref(row['reference'])
        _state(row['status'], EMAIL_STATES)
        expires = row.pop('expires')
        row['expired'] = row['status'] == 'Preview' and expires <= time()
    for section in (groups, recovery):
        for row in section['rows']:
            _batch(row['batch_id'])
            _state(row['status'], EMAIL_STATES)
            if not isinstance(row['supplier_id'], str) or not row['supplier_id'].strip():
                raise ValueError('Invalid supplier identity.')
            expires = row.pop('expires')
            row['expired'] = row['status'] == 'Preview' and expires <= time()
            if section is recovery:
                original = json.loads(row.pop('original'))
                if (original['status'] != 'Unconfirmed' or original['batch_id'] != row['batch_id']
                        or original['supplier_id'] != row['supplier_id']):
                    raise ValueError('Invalid recovery history.')
                row['original_status'] = original['status']
    return per_po, groups, recovery


def overview(directory=None):
    root = INSTANCE_DIRECTORY if directory is None else Path(directory)
    with _read_db(root / 'ledgermind.sqlite3') as db:
        operations = _operations(db)
    with _read_db(root / 'ledgermind-batches.sqlite3') as db:
        plans = _plans(db)
    with _read_db(root / 'ledgermind-email.sqlite3') as db:
        per_po, groups, recovery = _emails(db)
    return dict(schema_version=1, generated_utc=datetime.now(timezone.utc).isoformat(),
                operations=operations, batches=plans, notifications=per_po,
                supplier_groups=groups, recoveries=recovery,
                source='Local saved LedgerMind journals (historical; no live verification)')


@bp.after_request
def _no_store(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


def _claimed_pos(root, po_numbers):
    if not po_numbers:
        return set()
    with _read_db(root / 'ledgermind.sqlite3') as db:
        if not _table(db, 'operations'):
            return set()
        marks = ','.join('?' for _ in po_numbers)
        return {row['po'] for row in db.execute(
            f'SELECT po FROM operations WHERE po IN ({marks})', tuple(sorted(po_numbers)))}


def _display_money(value):
    if value is None:
        return None
    amount = Decimal(str(value))
    if not amount.is_finite() or amount != amount.quantize(Decimal('0.01')):
        raise ValueError('Invalid warehouse amount.')
    return str(amount.quantize(Decimal('0.01')))


def scan_candidates(api, directory=None):
    """Fixed top-20 source rows. No plan, claim, write, or readiness decision."""
    execution._local(api)
    root = INSTANCE_DIRECTORY if directory is None else Path(directory)
    # Use exactly the existing approved report (which has a short read cache).
    rows = batches.get_overbilling_cases.invoke({'limit': CANDIDATE_LIMIT})
    if not isinstance(rows, list) or len(rows) > CANDIDATE_LIMIT:
        raise ValueError('Unexpected warehouse response.')
    identities = [_po(row['po_number']) for row in rows]
    counts = Counter(identities)
    claimed = _claimed_pos(root, set(identities))
    selected, skipped = [], Counter()
    for row, po in zip(rows, identities):
        if counts[po] != 1:
            skipped['ambiguous_in_window'] += 1
            continue
        if po in claimed:
            skipped['existing_operation'] += 1
            continue
        supplier = row['supplier_name']
        if not isinstance(supplier, str) or not supplier.strip():
            skipped['missing_supplier'] += 1
            continue
        amount = _amount(row['net_potential_recovery_JOD'])
        if batches.active_reference(api, po):
            skipped['existing_erpnext_reference'] += 1
            continue
        selected.append(dict(po=po, supplier=supplier.strip(), status='Candidate',
                             net_jod=str(amount), po_value_jod=_display_money(row['po_total_value_JOD']),
                             invoice_value_jod=_display_money(row['invoice_value_JOD']),
                             gross_jod=_display_money(row['overbilled_JOD']),
                             adjusted_jod=_display_money(row['debit_note_already_raised_JOD']),
                             balance_payable_jod=_display_money(row['balance_payable_JOD'])))
    # Don't hold a read transaction across remote calls. Recheck any local claim
    # that appeared while scanning; this is not a reservation against later changes.
    newly_claimed = _claimed_pos(root, {row['po'] for row in selected})
    skipped['existing_operation'] += len(newly_claimed)
    selected = [row for row in selected if row['po'] not in newly_claimed]
    total = sum((_amount(row['net_jod']) for row in selected), Decimal('0.00'))
    return dict(schema_version=1, state='available', limit=CANDIDATE_LIMIT,
                scanned_rows=len(rows), rows=selected, total_potential_jod=str(total),
                skipped_counts={key: value for key, value in skipped.items() if value},
                generated_utc=datetime.now(timezone.utc).isoformat(),
                note='Bounded standard report read (may use short source cache). '
                     'Candidates are not verified for processing. No reservation or writes.')


@bp.get('/api/ledgermind/candidates')
def api_candidates():
    if not session.get('sid') or request.headers.get('X-Local-Chat') != '1':
        return {'error': 'Open the local LedgerMind dashboard first.'}, 403
    if not _scan_lock.acquire(blocking=False):
        return {'error': 'A candidate scan is already running. Try again later.'}, 429
    try:
        return scan_candidates(ERPNext())
    except Exception:
        # Remote failures, malformed data and inaccessible local journals all
        # block the scan; never expose raw response/credential/SQL information.
        return {'error': 'Could not scan or verify candidate references. '
                         'Check the local POC configuration and source connections.'}, 503
    finally:
        _scan_lock.release()


@bp.get('/ledgermind')
def page():
    session.setdefault('sid', secrets.token_hex())
    response = current_app.send_static_file('ledger/index.html')
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
        "object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
    return response


@bp.get('/api/ledgermind/overview')
def api_overview():
    if not session.get('sid') or request.headers.get('X-Local-Chat') != '1':
        return {'error': 'Open the local LedgerMind dashboard first.'}, 403
    try:
        return overview()
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError,
            InvalidOperation, OverflowError):
        # Never send raw SQL, local paths, payloads, tokens or exception details.
        return {'error': 'Saved journal data could not be read or validated. '
                         'Check the local files or try refreshing; no changes were made.'}, 503
