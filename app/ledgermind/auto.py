"""One-click processing: post debit notes, then email them, for reviewed POs.

POs run in chunks of up to 20 through the same plan, review, execute and
supplier-email functions the CLI uses, so their checks and journals apply.
A PO that fails before any write is skipped. An unconfirmed submission or email
stops the job and nothing is retried.
"""
import copy
import json
import logging
import secrets
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from time import monotonic

from app.databricks.client import get_overbilling_cases
from app.erpnext import poc, posting
from app.ledgermind import batch_notifications as emails
from app.ledgermind import batches, execution, flags, notifications, workflow

log = logging.getLogger(__name__)

CHUNK = batches.MAX_BATCH_SIZE
SOURCE_PAGE = 200
MAX_SOURCE_ROWS = 5000
LIST_TTL = 900
WRITE_FLAGS = ('LEDGERMIND_POSTING_DRAFTS', 'LEDGERMIND_AUTO_SUBMIT', 'LEDGERMIND_BATCH_EXECUTE',
               'LEDGERMIND_EMAIL_SEND', 'LEDGERMIND_BATCH_EMAIL_SEND')
POSTING = {**dict.fromkeys(WRITE_FLAGS[:3], '1'), **dict.fromkeys(WRITE_FLAGS[3:], '0')}
PREVIEW = dict.fromkeys(WRITE_FLAGS, '0')
SENDING = {**dict.fromkeys(WRITE_FLAGS[:3], '0'), **dict.fromkeys(WRITE_FLAGS[3:], '1')}

_lists = {}
_job = None
_job_lock = threading.Lock()


class Rejected(ValueError):
    """A controlled message that is safe to show in the browser."""


def enabled():
    return (flags.get('LEDGERMIND_UI_PROCESS', '0') == '1' and poc.enabled()
            and flags.get('LEDGERMIND_UI_EXECUTE', '0') != '1'
            and all(flags.get(name, '0') == '0' for name in WRITE_FLAGS))


def _chunks(values, size):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _claimed(root, pos):
    path = root / 'ledgermind.sqlite3'
    if not path.exists():
        return set()
    store = workflow.Operations(path)
    return {po for po in pos if store.get(po) is not None}


def _referenced(api, pos):
    """POs with active ERPNext records. Clean chunks cost four requests."""
    found = set()
    for group in _chunks(pos, 40):
        checks = (
            ('Purchase Order', ['name', 'in', group]),
            ('Purchase Invoice', ['bill_no', 'in', ['POC-' + po for po in group]]),
            ('Purchase Invoice', ['custom_dbx_po_number', 'in', group]),
            ('Purchase Invoice', ['Purchase Invoice Item', 'purchase_order', 'in', group]),
        )
        for kind, condition in checks:
            if api.request(kind, params={'filters': json.dumps([condition, ['docstatus', '!=', 2]
                           if len(condition) == 3 else [kind, 'docstatus', '!=', 2]]),
                           'fields': '["name"]', 'limit_page_length': 1}):
                found.update(po for po in group if batches.active_reference(api, po))
                break
    return found


def _suppliers(api, names):
    """Map casefolded source name to 'existing', 'create' or 'blocked'."""
    result = {name.casefold(): 'create' for name in names}
    for group in _chunks(sorted(set(names)), 40):
        rows = api.request('Supplier', params={
            'filters': json.dumps([['supplier_name', 'in', group]]),
            'fields': '["name","supplier_name","disabled"]', 'limit_page_length': 500})
        seen = set()
        for row in rows:
            key = row['supplier_name'].strip().casefold()
            if key in result:
                result[key] = 'blocked' if key in seen or row['disabled'] else 'existing'
                seen.add(key)
    return result


def list_eligible(api, root, sid):
    execution._local(api)
    source, offset = [], 0
    while offset < MAX_SOURCE_ROWS:
        page = get_overbilling_cases.invoke({'limit': SOURCE_PAGE, 'offset_rows': offset})
        source.extend(page)
        offset += len(page)
        if len(page) < SOURCE_PAGE:
            break
    skipped, found = {}, {}

    def skip(reason, count=1):
        if count:
            skipped[reason] = skipped.get(reason, 0) + count

    counts = {}
    for row in source:
        counts[row.get('po_number')] = counts.get(row.get('po_number'), 0) + 1
    for row in source:
        po = row.get('po_number')
        if counts[po] != 1:
            skip('ambiguous_in_window')
            continue
        try:
            case = poc.case_from_row(po, row) if isinstance(po, str) else None
            amount = batches._money(case['amount'])
            if amount > batches.MAX_TOTAL_JOD:
                raise ValueError('Over the single batch limit.')
        except (ValueError, KeyError, TypeError, ArithmeticError):
            skip('not_eligible')
            continue
        found[po] = (row, case, amount)
    claimed = _claimed(root, list(found))
    skip('existing_operation', len(claimed))
    open_pos = [po for po in found if po not in claimed]
    referenced = _referenced(api, open_pos)
    skip('existing_erpnext_reference', len(referenced))
    open_pos = [po for po in open_pos if po not in referenced]
    states = _suppliers(api, [found[po][1]['supplier'] for po in open_pos])
    rows, evidence, total = [], {}, Decimal('0.00')
    for po in open_pos:
        row, case, amount = found[po]
        action = states[case['supplier'].casefold()]
        if action == 'blocked':
            skip('supplier_blocked')
            continue

        def money(key):
            return None if row.get(key) is None else str(Decimal(str(row[key])).quantize(batches.CENT))

        rows.append(dict(po=po, supplier=case['supplier'], status='Candidate', net_jod=str(amount),
                         supplier_action=action, po_value_jod=money('po_total_value_JOD'),
                         invoice_value_jod=money('invoice_value_JOD'), gross_jod=money('overbilled_JOD'),
                         adjusted_jod=money('debit_note_already_raised_JOD'),
                         balance_payable_jod=money('balance_payable_JOD')))
        evidence[po] = dict(case=case, amount=amount, action=action,
                            row={**row, 'supplier_name': case['supplier']})
        total += amount
    scan_id = secrets.token_hex(16)
    _lists[sid] = dict(scan_id=scan_id, expires=monotonic() + LIST_TTL, base=api.base, evidence=evidence)
    try:
        recipient = notifications._configuration()['address']
    except (ValueError, KeyError):
        recipient = None
    return dict(schema_version=1, state='available', scan_id=scan_id, expires_in_seconds=LIST_TTL,
                scanned_rows=len(source), truncated=offset >= MAX_SOURCE_ROWS, rows=rows,
                total_potential_jod=str(total), skipped_counts=skipped, recipient=recipient,
                generated_utc=datetime.now(timezone.utc).isoformat())


def status():
    with _job_lock:
        return dict(schema_version=1, job=copy.deepcopy(_job))


def _update(po=None, **values):
    with _job_lock:
        target = _job if po is None else next(item for item in _job['items'] if item['po'] == po)
        target.update(values)


def _running_batch(root):
    path = root / 'ledgermind-batches.sqlite3'
    if not path.exists():
        return None
    execution.BatchRuns(path)
    with closing(sqlite3.connect(path)) as db:
        row = db.execute("SELECT batch_id FROM batch_runs WHERE status='Running' LIMIT 1").fetchone()
    return row and row[0]


def start(api, root, sid, data, *, release, background=True):
    global _job
    if (not isinstance(data, dict) or set(data) != {'scan_id', 'selected_pos', 'create_suppliers', 'confirm'}
            or data['confirm'] is not True or type(data['create_suppliers']) is not bool
            or not isinstance(data['selected_pos'], list) or not data['selected_pos']
            or not all(isinstance(po, str) for po in data['selected_pos'])
            or len(set(data['selected_pos'])) != len(data['selected_pos'])):
        raise Rejected('Confirm an exact list of distinct POs.')
    listing = _lists.get(sid)
    if (not listing or listing['scan_id'] != data['scan_id'] or listing['expires'] <= monotonic()
            or listing['base'] != api.base):
        raise Rejected('The PO list expired or was already used. Scan again.')
    if any(po not in listing['evidence'] for po in data['selected_pos']):
        raise Rejected('Selected POs must come from the current list.')
    execution._local(api)
    # Fail before any write if mail or accounting is not configured.
    try:
        mail_config = notifications._configuration()
    except (ValueError, KeyError) as exc:
        raise Rejected('Email is not configured. Nothing was created. ' + str(exc)) from exc
    try:
        posting.read_configuration(api)
    except (ValueError, KeyError, ArithmeticError) as exc:
        raise Rejected('Accounting configuration is invalid. Nothing was created. ' + str(exc)) from exc
    stuck = _running_batch(root)
    if stuck:
        raise Rejected(f'Batch {stuck} is recorded as Running. Inspect it before processing more.')
    del _lists[sid]
    wanted = set(data['selected_pos'])
    # Keep the warehouse ranking (largest recovery first).
    selected = [(po, item) for po, item in listing['evidence'].items() if po in wanted]
    with _job_lock:
        _job = dict(job_id=secrets.token_hex(16), state='Running', message=None,
                    recipient=mail_config['address'], emails=[], batches=[],
                    items=[dict(po=po, supplier=item['case']['supplier'], amount_jod=str(item['amount']),
                                status='Waiting', reference=None, note=None) for po, item in selected])
        job_id = _job['job_id']
    args = (api, root, selected, data['create_suppliers'], release)
    if background:
        threading.Thread(target=_run, args=args, name='ledgermind-process', daemon=True).start()
    else:
        _run(*args)
    return dict(schema_version=1, job_id=job_id, state='Running')


class Stop(Exception):
    pass


def _validate(api, operations, po, item, create_suppliers):
    """Fresh read-only checks. Returns a plan member or raises ValueError."""
    if operations.get(po) is not None or batches.active_reference(api, po):
        raise ValueError('Already has an operation or ERPNext record.')
    case = poc.snapshot(api, po)
    if not batches._same_evidence(item['row'], case) or batches._money(case['amount']) != item['amount']:
        raise ValueError('Databricks figures changed since the list was shown. Scan again.')
    supplier = api.supplier_id(case['supplier'])
    if supplier is None and not (create_suppliers and item['action'] == 'create'):
        raise ValueError('Supplier does not exist in ERPNext.')
    return dict(po=po, supplier=case['supplier'], supplier_id=supplier, supplier_action='existing',
                amount_jod=str(item['amount']), case=case)


def _save_plan(api, plans, members):
    total = sum((Decimal(m['amount_jod']) for m in members), Decimal('0.00'))
    return plans.save(dict(
        schema_version=1, batch_id=secrets.token_hex(16),
        created_utc=datetime.now(timezone.utc).isoformat(), status='Planned', execution_authorized=False,
        source='Databricks + local ERPNext', erpnext_base=api.base, currency='JOD',
        requested_count=len(members), selected_count=len(members), scanned_rows=len(members),
        scan_limit=CHUNK, selection_mode='dashboard_process', stop_reason='selected_count_reached',
        max_total_jod=str(total), total_potential_recovery_jod=str(total), remaining_cap_jod='0.00',
        skipped=[], skipped_counts={}, candidates=members,
        note='Created by the dashboard process button after human confirmation.'))


def _send(api, operations, plans, runs, mail, root, batch_id):
    directory = root / 'ledgermind' / 'batch-email-previews'
    with flags.override(PREVIEW):
        groups = emails.report(operations, plans, runs, batch_id)['supplier_groups']
    for group in groups:
        entry = dict(batch_id=batch_id, supplier=group['supplier'], status='Sending',
                     count=group['submitted_count'], amount_jod=group['amount_jod'], error=None)
        with _job_lock:
            _job['emails'].append(entry)
        try:
            with flags.override(PREVIEW):
                preview = emails.prepare_email(api, operations, plans, runs, mail, batch_id,
                                               group['supplier_id'], directory=directory)
            with flags.override(SENDING):
                result = emails.send_email(api, operations, plans, runs, mail, batch_id, group['supplier_id'],
                                           approval=preview['approval'], authorized=True, directory=directory)
        except Exception as exc:
            log.exception('Email failed for batch %s', batch_id)
            with _job_lock:
                entry.update(status='Failed', error=str(exc)[:300])
            raise Stop('Debit notes are submitted but an email failed. Check Sent Items before resending.') from exc
        with _job_lock:
            entry.update(status=result['status'], error=result['error'])
        if result['status'] != 'Accepted':
            raise Stop('An email is unconfirmed. Check Sent Items. Nothing is resent automatically.')


def _process_chunk(api, operations, plans, runs, mail, root, chunk, create_suppliers):
    members = []
    for po, item in chunk:
        _update(po, status='Checking')
        try:
            members.append(_validate(api, operations, po, item, create_suppliers))
            _update(po, status='Ready')
        except ValueError as exc:
            _update(po, status='Skipped', note=str(exc)[:300])
    created = {}
    for member in list(members):
        if member['supplier_id'] is not None:
            continue
        key = member['supplier'].casefold()
        try:
            if key not in created:
                created[key] = api.supplier_id(member['supplier']) or api.create_supplier(member['supplier'])
            member['supplier_id'] = created[key]
        except Exception as exc:
            log.exception('Supplier creation failed')
            members.remove(member)
            _update(member['po'], status='Skipped', note='Supplier could not be created: ' + str(exc)[:200])
    while members:
        plan = _save_plan(api, plans, members)
        batch_id = plan['batch_id']
        with _job_lock:
            _job['batches'].append(batch_id)
        for member in members:
            _update(member['po'], status='Posting')
        with flags.override(POSTING):
            review = execution.review_batch(api, operations, plans, runs, batch_id)
            result = execution.execute_batch(api, operations, plans, runs, batch_id,
                                             approval=review['approval'], authorized=True)
        unconfirmed, pending = None, []
        for row in result['items']:
            if row['status'] == 'Submitted':
                _update(row['po'], status='Submitted', reference=row['reference'])
            elif row['status'] == 'Blocked':
                _update(row['po'], status='Skipped', note='Failed the checks just before creation.')
            elif row['status'] == 'Unconfirmed':
                unconfirmed = row['po']
                operation = operations.get(row['po']) or {}
                _update(row['po'], status='Unconfirmed', reference=operation.get('reference'),
                        note='Check this PO in ERPNext before any further action.')
            else:
                pending.append(row['po'])
                _update(row['po'], status='Waiting')
        if any(row['status'] == 'Submitted' for row in result['items']):
            _send(api, operations, plans, runs, mail, root, batch_id)
        if unconfirmed:
            raise Stop(f'{unconfirmed}: submission unconfirmed. Check ERPNext. Remaining POs were not attempted.')
        # A pre-write block stops the engine; replan whatever it did not reach.
        members = [m for m in members if m['po'] in pending]


def _run(api, root, selected, create_suppliers, release):
    try:
        operations = workflow.Operations(root / 'ledgermind.sqlite3')
        plans = batches.BatchPlans(root / 'ledgermind-batches.sqlite3')
        runs = execution.BatchRuns(root / 'ledgermind-batches.sqlite3')
        mail = emails.BatchEmails(root / 'ledgermind-email.sqlite3')
        chunk, total = [], Decimal('0.00')
        for po, item in selected:
            if len(chunk) == CHUNK or total + item['amount'] > batches.MAX_TOTAL_JOD:
                _process_chunk(api, operations, plans, runs, mail, root, chunk, create_suppliers)
                chunk, total = [], Decimal('0.00')
            chunk.append((po, item))
            total += item['amount']
        _process_chunk(api, operations, plans, runs, mail, root, chunk, create_suppliers)
        _update(state='Completed')
    except Stop as exc:
        _update(state='Stopped', message=str(exc))
    except Exception as exc:
        log.exception('Processing job failed')
        _update(state='Stopped', message='Unexpected error (' + type(exc).__name__ + '): ' + str(exc)[:300]
                + ' Check ERPNext and Batches before trying again.')
    finally:
        with _job_lock:
            for item in _job['items']:
                if item['status'] in ('Waiting', 'Checking', 'Ready'):
                    item.update(status='Not attempted')
                elif item['status'] == 'Posting':
                    item.update(status='Unconfirmed', note='Check ERPNext before any further action.')
        release()
