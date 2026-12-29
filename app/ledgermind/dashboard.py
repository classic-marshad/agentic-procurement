"""Local journal overview, candidate planning and explicit batch review.

The overview has no ERP/warehouse calls. The separate scan reads the ranked
warehouse report and exact ERPNext references, but cannot authorize writes.

Overview and scan never instantiate write-capable journal stores. Each existing
database is read in a separate SQLite read transaction. The overview is historical,
not a cross-database snapshot. Explicit validated POSTs save plans or reviews only.
"""
import json
import os
import re
import secrets
import sqlite3
from collections import Counter
from contextlib import contextmanager, closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from time import time, monotonic
from threading import Lock

from flask import Blueprint, current_app, request, session

from app.erpnext.client import ERPNext
from app.erpnext import poc
from app.ledgermind import auto, batches, documents, execution, workflow

INSTANCE_DIRECTORY = Path('instance')
LIMIT = 100
BATCH_LIMIT = 50
CANDIDATE_LIMIT = 20
_scan_lock = Lock()
SCAN_TTL = 900
MAX_SCAN_SESSIONS = 64
# Bounded process-local server-side scan evidence, never in the session cookie.
_scans = {}
# One bounded, expiring verification per local session; never store in cookies.
_review_previews = {}
# Execution bearer tokens never leave this process or enter a session cookie.
_execution_approvals = {}
REVIEW_TTL = 900
WRITE_FLAGS = ('LEDGERMIND_POSTING_DRAFTS', 'LEDGERMIND_AUTO_SUBMIT',
               'LEDGERMIND_BATCH_EXECUTE', 'LEDGERMIND_EMAIL_SEND', 'LEDGERMIND_BATCH_EMAIL_SEND')
DISPLAY_FIELDS = ('po_total_value_JOD', 'invoice_value_JOD', 'overbilled_JOD',
                  'debit_note_already_raised_JOD', 'balance_payable_JOD')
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


def _plan_summary(db, row):
    has_runs = _table(db, 'batch_runs')
    has_items = _table(db, 'batch_run_items')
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
    items = []
    run = db.execute('SELECT status,updated,expires FROM batch_runs WHERE batch_id=?',
                     (batch_id,)).fetchone() if has_runs else None
    if run:
        if not has_items or not count:
            raise ValueError('Incomplete execution journal.')
        items = db.execute('SELECT po,status,amount_jod,reference FROM batch_run_items WHERE batch_id=? ORDER BY ordinal LIMIT ?',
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
    return row, dict(plan, plan_sha256=digest), items


def _plans(db):
    section = _recent(db, 'batch_plans', '''
        SELECT batch_id,payload,payload_sha256,created FROM batch_plans
        ORDER BY created DESC,batch_id LIMIT ?''', BATCH_LIMIT)
    section['rows'] = [_plan_summary(db, row)[0] for row in section['rows']]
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


def scan_candidates(api, directory=None, *, evidence=None):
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
    if evidence is not None:
        kept = {row['po'] for row in selected}
        for po, row in zip(identities, rows):
            if po in kept:
                evidence[po] = {key: row[key] for key in (*poc.FIELDS, *DISPLAY_FIELDS) if key in row}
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
        sid = session['sid']
        _scans.pop(sid, None)
        for key in list(_scans):
            if _scans[key]['expires'] <= monotonic():
                del _scans[key]
        api = ERPNext()
        evidence = {}
        result = scan_candidates(api, evidence=evidence)
        while len(_scans) >= MAX_SCAN_SESSIONS:
            del _scans[next(iter(_scans))]
        scan_id = secrets.token_hex(16)
        _scans[sid] = dict(scan_id=scan_id, expires=monotonic()+SCAN_TTL,
                           base=api.base, evidence=evidence, scanned_rows=result['scanned_rows'])
        return dict(result, scan_id=scan_id, expires_in_seconds=SCAN_TTL)
    except Exception:
        # Remote failures, malformed data and inaccessible local journals all
        # block the scan; never expose raw response/credential/SQL information.
        return {'error': 'Could not scan or verify candidate references. '
                         'Check the local POC configuration and source connections.'}, 503
    finally:
        _scan_lock.release()


class PlanConflict(ValueError):
    """Controlled conflict message with no remote error details."""


def _ui_mode():
    return os.getenv('LEDGERMIND_UI_EXECUTE', '0') == '1'


def _execution_enabled():
    return (_ui_mode() and poc.enabled()
            and all(os.getenv(key, '0') == '1' for key in WRITE_FLAGS[:3])
            and all(os.getenv(key, '0') == '0' for key in WRITE_FLAGS[3:]))


@bp.before_app_request
def _dedicated_mode():
    # Do not expose the legacy chat/approval routes while this server is armed.
    if _ui_mode() and request.remote_addr not in ('127.0.0.1', '::1'):
        return {'error': 'Dedicated execution is restricted to loopback requests.'}, 403
    if _ui_mode() and request.blueprint != bp.name and request.endpoint != 'static':
        return {'error': 'Dedicated LedgerMind execution server. Use /ledgermind.'}, 403
    if _ui_mode() and request.endpoint in (bp.name + '.api_candidates', bp.name + '.api_plan'):
        return {'error': 'Stop the execution server and restart in normal mode to scan or plan.'}, 409


def _planning_flags():
    if _ui_mode() or any(os.getenv(key, '0') != '0' for key in WRITE_FLAGS):
        raise PlanConflict('Disable dedicated execution mode and all five LedgerMind write flags before planning.')


def _selected_plan(api, scan, selected, cap, root):
    """Validate the exact requested set; never substitute or partially save."""
    _planning_flags()
    execution._local(api)
    if api.base != scan['base']:
        raise PlanConflict('ERPNext instance changed. Scan again.')
    evidence = scan['evidence']
    total = sum((_amount(evidence[po]['net_potential_recovery_JOD']) for po in selected), Decimal('0.00'))
    if total > cap:
        raise PlanConflict('Selected total exceeds the JOD cap. No plan saved.')
    identities = set(selected)
    if _claimed_pos(root, identities):
        raise PlanConflict('A selected PO already has an operation. Scan again.')
    items = []
    for po in selected:
        if batches.active_reference(api, po):
            raise PlanConflict('A selected PO has an ERPNext reference. Scan again.')
        report = {}
        try:
            case = poc.snapshot(api, po, report=report)
        except ValueError as exc:
            if str(exc).startswith(batches._SNAPSHOT_BLOCKS):
                raise PlanConflict('A selected PO is no longer eligible. Scan again.') from exc
            raise
        row = evidence[po]
        amount = _amount(row['net_potential_recovery_JOD'])
        if (case.get('po') != po or case.get('currency') != 'JOD' or case.get('poc') is not True
                or not batches._same_evidence(row, case) or _amount(case['amount']) != amount
                or any(key not in row or key not in report or
                       _display_money(row[key]) != _display_money(report[key]) for key in DISPLAY_FIELDS)):
            raise PlanConflict('Selected source evidence changed or is incomplete. Scan again.')
        try:
            supplier_id = api.supplier_id(case['supplier'])
        except ValueError as exc:
            if str(exc).startswith(batches._SUPPLIER_BLOCKS):
                raise PlanConflict('A selected supplier is not eligible. No plan saved.') from exc
            raise
        if supplier_id is not None and (not isinstance(supplier_id, str) or not supplier_id.strip()):
            raise ValueError('Unexpected supplier lookup response.')
        items.append(dict(po=po, supplier=case['supplier'], supplier_id=supplier_id,
                          supplier_action='existing' if supplier_id else 'creation_required',
                          amount_jod=str(amount), case=case))
    # Recheck all identities, including POs validated earlier in this loop.
    if any(batches.active_reference(api, po) for po in selected) or _claimed_pos(root, identities):
        raise PlanConflict('A reference or operation appeared during planning. Scan again.')
    _planning_flags()
    plan = dict(schema_version=1, batch_id=secrets.token_hex(16),
                created_utc=datetime.now(timezone.utc).isoformat(), status='Planned',
                execution_authorized=False, source='Databricks + local ERPNext',
                erpnext_base=api.base, currency='JOD', requested_count=len(selected),
                selected_count=len(items), scanned_rows=scan['scanned_rows'], scan_limit=CANDIDATE_LIMIT,
                selection_mode='dashboard_exact_selection', stop_reason='selected_count_reached',
                max_total_jod=str(cap), total_potential_recovery_jod=str(total),
                remaining_cap_jod=str(cap-total), skipped=[], skipped_counts={}, candidates=items,
                note='Exact dashboard selection revalidated before saving. No reservation, supplier creation, posting, PDF or email. '
                     'Separate review and authorization required. Amounts are potential adjustments, not realized recovery.')
    # Initialize only after every check succeeds. The immutable CLI plan format
    # and database are shared; no operation or notification journal is written.
    return batches.BatchPlans(root / 'ledgermind-batches.sqlite3').save(plan)


@bp.post('/api/ledgermind/plans')
def api_plan():
    if not session.get('sid') or request.headers.get('X-Local-Chat') != '1':
        return {'error': 'Open the local LedgerMind dashboard first.'}, 403
    data = request.get_json(silent=True)
    if (not isinstance(data, dict) or set(data) != {'scan_id', 'selected_pos', 'max_total_jod'}
            or not isinstance(data['scan_id'], str) or not re.fullmatch(r'[a-f0-9]{32}', data['scan_id'])
            or not isinstance(data['selected_pos'], list)
            or not isinstance(data['max_total_jod'], str)
            or not re.fullmatch(r'[0-9]{1,7}(?:\.[0-9]{1,2})?', data['max_total_jod'])):
        return {'error': 'Provide the current scan, exact selected POs and a positive JOD cap.'}, 400
    selected = data['selected_pos']
    try:
        cap = batches._limits(len(selected), data['max_total_jod'], CANDIDATE_LIMIT)
        if len({_po(po) for po in selected}) != len(selected):
            raise ValueError('Duplicate selected PO.')
    except (ValueError, TypeError):
        return {'error': 'Choose 1–20 distinct valid POs and a cap up to JOD 1,000,000.00.'}, 400
    if not _scan_lock.acquire(blocking=False):
        return {'error': 'A scan or planning request is already running. Refresh records before trying again.'}, 429
    try:
        sid = session['sid']
        scan = _scans.get(sid)
        if (not scan or scan['expires'] <= monotonic() or
                not secrets.compare_digest(scan['scan_id'], data['scan_id'])):
            raise PlanConflict('Scan expired, already used or replaced. Scan again.')
        if any(po not in scan['evidence'] for po in selected):
            raise PlanConflict('Selected POs must belong to the current scan.')
        _planning_flags()
        # Single attempt per scan, including errors. If a response is lost,
        # inspect Batches before rescanning; never automatically replay a save.
        del _scans[sid]
        plan = _selected_plan(ERPNext(), scan, selected, cap, INSTANCE_DIRECTORY)
        return dict(schema_version=1, batch_id=plan['batch_id'], status='Planned',
                    execution_authorized=False, selected_count=plan['selected_count'],
                    max_total_jod=plan['max_total_jod'],
                    total_potential_recovery_jod=plan['total_potential_recovery_jod'],
                    candidates=[{key: item[key] for key in ('po', 'supplier', 'supplier_action', 'amount_jod')}
                                for item in plan['candidates']]), 201
    except PlanConflict as exc:
        return {'error': str(exc)}, 409
    except Exception:
        return {'error': 'Plan save or validation could not be confirmed. Refresh Batches to check for a saved plan before scanning again.'}, 503
    finally:
        _scan_lock.release()


def _batch_record(root, batch_id):
    """One exact immutable plan plus journal state, all through a read-only transaction."""
    _batch(batch_id)
    with _read_db(root / 'ledgermind-batches.sqlite3') as db:
        if not _table(db, 'batch_plans'):
            return None
        row = db.execute('SELECT batch_id,payload,payload_sha256,created FROM batch_plans WHERE batch_id=?',
                         (batch_id,)).fetchone()
        return _plan_summary(db, dict(row)) if row else None


def _detail(root, batch_id):
    record = _batch_record(root, batch_id)
    if record is None:
        return None
    summary, plan, items = record
    members = []
    for index, item in enumerate(plan['candidates']):
        action = item['supplier_action']
        supplier, supplier_id = item['supplier'], item['supplier_id']
        if (not isinstance(supplier, str) or not supplier.strip()
                or action not in ('existing', 'creation_required')
                or (action == 'existing' and (not isinstance(supplier_id, str) or not supplier_id.strip()))
                or (action == 'creation_required' and supplier_id is not None)):
            raise ValueError('Invalid saved supplier identity.')
        saved = items[index] if items else None
        ref = saved['reference'] if saved else None
        if ref is not None:
            _ref(ref)
        members.append(dict(po=item['po'], supplier=supplier, supplier_id=supplier_id,
                            supplier_action=action, amount_jod=str(_amount(item['amount_jod'])),
                            status=saved['status'] if saved else 'Planned', reference=ref))
    missing = sum(item['supplier_action'] == 'creation_required' for item in members)
    if summary['status'] not in ('Planned', 'Ready'):
        reason = 'Batch is empty or already attempted. Review is unavailable.'
    elif missing:
        reason = 'Supplier setup is required. This saved plan cannot be approved; review supplier setup separately and create a new plan.'
    else:
        reason = None
    return dict(schema_version=1, **summary, candidates=members, missing_supplier_count=missing,
                remaining_cap_jod=str(Decimal(plan['remaining_cap_jod'])),
                recorded_submitted_total_jod=str(sum((_amount(m['amount_jod']) for m in members
                    if m['status'] == 'Submitted'), Decimal('0.00'))),
                execution_authorized=False, review_allowed=reason is None, blocking_reason=reason)


class _ReviewPlans:
    def __init__(self, root):
        self.root = root

    def get(self, batch_id):
        record = _batch_record(self.root, batch_id)
        return record[1] if record else None


class _ReviewOperations:
    def __init__(self, root):
        self.root = root

    def get(self, po):
        return {'po': po} if _claimed_pos(self.root, {po}) else None


class _ReviewRuns:
    """Read prior state without initializing a journal; lazily write only on approval."""
    def __init__(self, root, *, deadline=None):
        self.path = root / 'ledgermind-batches.sqlite3'
        self.deadline = deadline

    def get(self, batch_id):
        with _read_db(self.path) as db:
            if not _table(db, 'batch_runs'):
                return None
            row = db.execute('SELECT status,token,expires FROM batch_runs WHERE batch_id=?', (batch_id,)).fetchone()
            return dict(row) if row else None

    def prepare(self, plan, token, expires, review, *, expected_token):
        _review_flags()
        if self.deadline is not None and monotonic() >= self.deadline:
            raise PlanConflict('Verification expired during revalidation. Review again.')
        # The compare-and-prepare transaction rejects concurrent replacement or
        # attempted batches, including CLI activity outside the server lock.
        execution.BatchRuns(self.path).prepare(plan, token, expires, review, expected_token=expected_token)


def _review_flags():
    if _execution_enabled():
        return
    if _ui_mode() or any(os.getenv(key, '0') != '0' for key in WRITE_FLAGS):
        raise PlanConflict('Disable all five LedgerMind write flags before reviewing or approving.')


def _review_failure(exc):
    # Only expose controlled messages; no remote paths, SQL, account credentials,
    # raw provider responses or bearer tokens.
    if isinstance(exc, PlanConflict):
        return {'error': str(exc)}, 409
    if isinstance(exc, ValueError):
        message = str(exc)
        if 'existing verified suppliers' in message:
            return {'error': 'Supplier setup is required. Create a new plan after separately reviewing setup.'}, 409
        if ('configuration' in message.lower() or 'exchange rate' in message.lower()):
            return {'error': 'Accounting configuration could not be verified or changed. Check the local POC settings and review again.'}, 409
        if ('reference' in message.lower() or 'evidence' in message.lower()
                or 'supplier' in message.lower() or message.startswith(batches._SNAPSHOT_BLOCKS)):
            return {'error': 'PO evidence, supplier or existing references failed verification. Scan and replan if needed.'}, 409
        if ('review' in message.lower() or 'attempted' in message.lower()):
            return {'error': 'Batch or approval state changed. Refresh and review again; do not replay.'}, 409
    return {'error': 'Review could not be confirmed. Refresh Batches and check local configuration, journals and source connections.'}, 503


@bp.get('/api/ledgermind/batches/<batch_id>')
def api_batch_detail(batch_id):
    if not session.get('sid') or request.headers.get('X-Local-Chat') != '1':
        return {'error': 'Open the local LedgerMind dashboard first.'}, 403
    if not re.fullmatch(r'[a-f0-9]{32}', batch_id):
        return {'error': 'Invalid batch ID.'}, 400
    try:
        detail = _detail(INSTANCE_DIRECTORY, batch_id)
        if detail is None:
            return {'error': 'Saved batch not found.'}, 404
        grant = _current_grant(session['sid'], batch_id)
        detail.update(execution_mode=_ui_mode(), execution_available=bool(grant))
        if grant:
            detail['execution_review'] = grant['display']
            detail['execution_id'] = grant['execution_id']
        return detail
    except Exception:
        return {'error': 'Saved batch details could not be validated. Refresh or inspect the local journal.'}, 503


@bp.post('/api/ledgermind/batches/<batch_id>/review')
def api_batch_review(batch_id):
    if not session.get('sid') or request.headers.get('X-Local-Chat') != '1':
        return {'error': 'Open the local LedgerMind dashboard first.'}, 403
    if not re.fullmatch(r'[a-f0-9]{32}', batch_id) or request.get_json(silent=True) != {'batch_id': batch_id}:
        return {'error': 'Exact batch ID required.'}, 400
    if not _scan_lock.acquire(blocking=False):
        return {'error': 'Another scan or review is running. Try again later.'}, 429
    try:
        sid = session['sid']
        _review_previews.pop(sid, None)
        _execution_approvals.pop(sid, None)
        for key in list(_review_previews):
            if _review_previews[key]['expires'] <= monotonic():
                del _review_previews[key]
        _review_flags()
        detail = _detail(INSTANCE_DIRECTORY, batch_id)
        if detail is None:
            return {'error': 'Saved batch not found.'}, 404
        if not detail['review_allowed']:
            raise PlanConflict(detail['blocking_reason'])
        root = INSTANCE_DIRECTORY
        api = ERPNext()
        plan, review, prior_token = execution.verify_batch(
            api, _ReviewOperations(root), _ReviewPlans(root), _ReviewRuns(root), batch_id)
        _review_flags()
        while len(_review_previews) >= MAX_SCAN_SESSIONS:
            del _review_previews[next(iter(_review_previews))]
        review_id = secrets.token_hex(16)
        cfg = review['configuration']
        _review_previews[sid] = dict(review_id=review_id, batch_id=batch_id, expires=monotonic()+REVIEW_TTL,
                                     base=api.base, review=review, prior_token=prior_token)
        return dict(schema_version=1, batch_id=batch_id, status='Verified',
                    review_id=review_id, expires_in_seconds=REVIEW_TTL, execution_authorized=False,
                    max_total_jod=plan['max_total_jod'], total_jod=review['total_jod'],
                    total_company_currency_inr=format(Decimal(review['total_jod'])*cfg['rate'], 'f'),
                    accounting_configuration={**cfg, 'rate': format(cfg['rate'], 'f')},
                    candidates=[{key: item[key] for key in ('po','supplier','supplier_id','amount_jod')}
                                for item in plan['candidates']])
    except Exception as exc:
        return _review_failure(exc)
    finally:
        _scan_lock.release()


@bp.post('/api/ledgermind/batches/<batch_id>/approve')
def api_batch_approve(batch_id):
    if not session.get('sid') or request.headers.get('X-Local-Chat') != '1':
        return {'error': 'Open the local LedgerMind dashboard first.'}, 403
    data = request.get_json(silent=True)
    if (not re.fullmatch(r'[a-f0-9]{32}', batch_id) or not isinstance(data, dict)
            or set(data) != {'review_id','confirm'} or data['confirm'] != batch_id
            or not isinstance(data['review_id'], str) or not re.fullmatch(r'[a-f0-9]{32}', data['review_id'])):
        return {'error': 'Current verification and exact batch ID confirmation required.'}, 400
    if not _scan_lock.acquire(blocking=False):
        return {'error': 'Another scan or review is running. Refresh before continuing.'}, 429
    try:
        sid = session['sid']
        preview = _review_previews.get(sid)
        if (not preview or preview['expires'] <= monotonic() or preview['batch_id'] != batch_id
                or not secrets.compare_digest(preview['review_id'],data['review_id'])):
            raise PlanConflict('Verification expired, replaced or used. Review again.')
        _review_flags()
        del _review_previews[sid]  # One approval attempt, even after uncertain persistence.
        api = ERPNext()
        if api.base != preview['base']:
            raise PlanConflict('ERPNext instance changed. Review again.')
        root = INSTANCE_DIRECTORY
        result = execution.review_batch(api, _ReviewOperations(root), _ReviewPlans(root),
                                        _ReviewRuns(root, deadline=preview['expires']), batch_id, expected=preview)
        armed = _execution_enabled()
        execution_id = secrets.token_hex(16) if armed else None
        if armed:
            for key in list(_execution_approvals):
                if _execution_approvals[key]['expires'] <= monotonic():
                    del _execution_approvals[key]
            while len(_execution_approvals) >= MAX_SCAN_SESSIONS:
                del _execution_approvals[next(iter(_execution_approvals))]
            display = {key: result[key] for key in ('batch_id', 'total_jod', 'max_total_jod',
                       'total_company_currency_inr', 'candidates', 'accounting_configuration')}
            display['accounting_configuration'] = {**display['accounting_configuration'],
                'rate': format(display['accounting_configuration']['rate'], 'f')}
            _execution_approvals[sid] = dict(batch_id=batch_id, token=result['approval'],
                base=api.base, expires=monotonic()+result['expires_in_seconds'], display=display, execution_id=execution_id)
        # Ready is preparation only, not authorization to submit.
        return dict(schema_version=1, batch_id=batch_id, status=result['status'],
                    expires_in_seconds=result['expires_in_seconds'], execution_authorized=False,
                    total_jod=result['total_jod'], execution_available=armed, execution_id=execution_id), 201
    except Exception as exc:
        return _review_failure(exc)
    finally:
        _scan_lock.release()


def _current_grant(sid, batch_id):
    grant = _execution_approvals.get(sid)
    if (not _execution_enabled() or not grant or grant['batch_id'] != batch_id
            or grant['expires'] <= monotonic()):
        return None
    run = _ReviewRuns(INSTANCE_DIRECTORY).get(batch_id)
    if (not run or run['status'] != 'Ready' or run['expires'] <= time()
            or not secrets.compare_digest(run['token'], grant['token'])):
        return None
    return grant


@bp.post('/api/ledgermind/batches/<batch_id>/execute')
def api_batch_execute(batch_id):
    if not session.get('sid') or request.headers.get('X-Local-Chat') != '1':
        return {'error': 'Open the local LedgerMind dashboard first.'}, 403
    data = request.get_json(silent=True)
    if (not re.fullmatch(r'[a-f0-9]{32}', batch_id) or not isinstance(data, dict)
            or set(data) != {'confirm', 'workers_stopped', 'authorize_submission', 'execution_id'}
            or not isinstance(data['execution_id'], str) or not re.fullmatch(r'[a-f0-9]{32}', data['execution_id'])
            or data['confirm'] != batch_id or data['workers_stopped'] is not True
            or data['authorize_submission'] is not True):
        return {'error': 'Exact batch ID, stopped workers and explicit submission authorization required.'}, 400
    if not _scan_lock.acquire(blocking=False):
        return {'error': 'Another LedgerMind request is running. Inspect saved status; do not replay.'}, 429
    try:
        sid = session['sid']
        grant = _current_grant(sid, batch_id)
        if not grant or not secrets.compare_digest(grant['execution_id'], data['execution_id']):
            raise PlanConflict('Dedicated local execution mode and fresh approval in this session required. Inspect saved status.')
        # Consume before any ERP call; never restore on error or lost response.
        del _execution_approvals[sid]
        api = ERPNext()
        execution._local(api)
        if api.base != grant['base']:
            raise PlanConflict('ERPNext instance changed. No execution initiated.')
        root = INSTANCE_DIRECTORY
        execution.execute_batch(api, workflow.Operations(root / 'ledgermind.sqlite3'),
            batches.BatchPlans(root / 'ledgermind-batches.sqlite3'),
            execution.BatchRuns(root / 'ledgermind-batches.sqlite3'), batch_id,
            approval=grant['token'], authorized=True)
        detail = _detail(root, batch_id)
        if not detail or detail['status'] not in ('Completed', 'Stopped'):
            raise RuntimeError('Unexpected recorded terminal state.')
        detail.update(execution_available=False, execution_mode=True)
        return detail
    except PlanConflict as exc:
        return {'error': str(exc)}, 409
    except Exception:
        return {'error': 'Execution outcome could not be confirmed. Inspect batch status, individual operations and ERPNext before further action. Do not retry automatically.'}, 503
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
        return dict(overview(), execution_mode=_ui_mode(), execution_enabled=_execution_enabled(),
                    auto_process=auto.enabled())
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError,
            InvalidOperation, OverflowError):
        # Never send raw SQL, local paths, payloads, tokens or exception details.
        return {'error': 'Saved journal data could not be read or validated. '
                         'Check the local files or try refreshing; no changes were made.'}, 503


def _local_session():
    return (session.get('sid') and request.headers.get('X-Local-Chat') == '1'
            and request.remote_addr in ('127.0.0.1', '::1'))


@bp.get('/api/ledgermind/eligible')
def api_eligible():
    """Every eligible PO in the warehouse report, for review before processing."""
    if not _local_session():
        return {'error': 'Open the local LedgerMind dashboard first.'}, 403
    if not auto.enabled():
        return {'error': 'Set LEDGERMIND_UI_PROCESS=1 and keep the write flags at 0.'}, 409
    if not _scan_lock.acquire(blocking=False):
        return {'error': 'A scan or processing job is already running.'}, 429
    try:
        return auto.list_eligible(ERPNext(), INSTANCE_DIRECTORY, session['sid'])
    except Exception:
        current_app.logger.exception('Eligible PO listing failed')
        return {'error': 'Could not list eligible POs. Check the server log, ERPNext and Databricks.'}, 503
    finally:
        _scan_lock.release()


@bp.post('/api/ledgermind/process')
def api_process():
    if not _local_session():
        return {'error': 'Open the local LedgerMind dashboard first.'}, 403
    if not auto.enabled():
        return {'error': 'Set LEDGERMIND_UI_PROCESS=1 and keep the write flags at 0.'}, 409
    request.max_content_length = 256 * 1024
    data = request.get_json(silent=True)
    if not _scan_lock.acquire(blocking=False):
        return {'error': 'A scan or processing job is already running.'}, 429
    started = False
    try:
        job = auto.start(ERPNext(), INSTANCE_DIRECTORY, session['sid'], data, release=_scan_lock.release)
        started = True
        return job, 202
    except auto.Rejected as exc:
        return {'error': str(exc)}, 409
    except Exception:
        current_app.logger.exception('Processing could not start')
        return {'error': 'Processing did not start. Check the server log and local configuration.'}, 503
    finally:
        if not started:
            _scan_lock.release()


@bp.get('/api/ledgermind/process')
def api_process_status():
    if not _local_session():
        return {'error': 'Open the local LedgerMind dashboard first.'}, 403
    return auto.status()
