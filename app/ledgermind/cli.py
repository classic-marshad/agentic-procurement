"""Local operator interface. Stop all processing workers before reconciliation."""
import argparse
import json
import re
import sqlite3
from decimal import Decimal
from urllib.parse import urlsplit

from app.erpnext.client import ERPNext
from app.erpnext import posting
from app.ledgermind.workflow import Operations, process


def reconcile(api, store, po):
    if urlsplit(api.base).hostname not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('Local ERPNext only.')
    row = store.get(po)
    if not row or row['status'] == 'Submitted':
        return row
    if not row['evidence']:
        return row  # Cannot establish identity without saved evidence.
    ctx = json.loads(row['evidence'])
    case, cfg, supplier = (ctx[k] for k in ('case', 'cfg', 'supplier'))
    if case['po'] != po:
        raise ValueError('Saved PO mismatch.')
    case['amount'] = Decimal(case['amount'])
    cfg['rate'] = Decimal(cfg['rate'])
    matches = api.request('Purchase Invoice', params={
        'filters': json.dumps([['bill_no', '=', 'POC-' + po], ['docstatus', '!=', 2]]),
        'fields': json.dumps(['name']), 'limit_page_length': 2})
    if len(matches) != 1:
        return row
    name = matches[0]['name']
    if row['reference'] and row['reference'] != name:
        return row
    doc = api.invoice(name)
    if doc.get('docstatus') not in (0, 1):
        return row
    submitted = doc['docstatus'] == 1
    posting.verify_draft(doc, name, case, cfg, supplier, submitted=submitted)
    store.advance(po, row['status'], 'Submitted' if submitted else 'Draft reconciled',
                  reference=name, error=None if submitted else 'Draft exists; automatic replay blocked.')
    return store.get(po)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['inspect', 'reconcile', 'process', 'pdf',
                                           'email-preview', 'email-send', 'email-status',
                                           'batch-plan', 'batch-inspect', 'batch-review', 'batch-execute', 'batch-status'])
    parser.add_argument('po', nargs='?', help='PO reference, or batch ID for batch actions.')
    parser.add_argument('--limit', type=int, default=None, help='Maximum planned POs (1-20).')
    parser.add_argument('--max-total-jod', help='Required positive JOD cap for batch-plan.')
    parser.add_argument('--scan-limit', type=int, default=None, help='Maximum warehouse rows to scan (up to 150).')
    parser.add_argument('--confirm', help='Repeat the exact PO or batch ID to authorize a write.')
    parser.add_argument('--approval', help='Email or batch review approval token.')
    parser.add_argument('--workers-stopped', action='store_true')
    args = parser.parse_args()
    if args.action in ('batch-review', 'batch-execute', 'batch-status'):
        from app.ledgermind import batches, execution
        if not args.po or not re.fullmatch(r'[a-f0-9]{32}', args.po):
            parser.error('A valid batch ID is required.')
        if any(v is not None for v in (args.limit, args.max_total_jod, args.scan_limit)):
            parser.error('Batch planning options are only for batch-plan.')
        if args.action == 'batch-execute' and (args.confirm != args.po or not args.approval):
            parser.error('Exact batch ID confirmation and current approval token required.')
        if args.action == 'batch-execute' and not args.workers_stopped:
            parser.error('Stop other chat and processing workers before batch execution; use --workers-stopped.')
        try:
            runs = execution.BatchRuns()
            if args.action == 'batch-status':
                result = execution.status(runs, args.po)
            elif args.action == 'batch-review':
                result = execution.review_batch(ERPNext(), Operations(), batches.BatchPlans(), runs, args.po)
            else:
                result = execution.execute_batch(ERPNext(), Operations(), batches.BatchPlans(), runs, args.po,
                                                 approval=args.approval, authorized=True)
        except (ValueError, RuntimeError, OSError, KeyError, sqlite3.Error) as exc:
            parser.exit(1, f'Batch action failed: {exc}\nInspect batch-status and individual PO operations before further action.\n')
        print(json.dumps(result, indent=2, default=str))
        if args.action == 'batch-execute' and result['status'] != 'Completed':
            raise SystemExit(1)
        return
    if args.action in ('batch-plan', 'batch-inspect'):
        from app.ledgermind import batches
        if args.action == 'batch-plan' and (args.po is not None or args.max_total_jod is None):
            parser.error('batch-plan takes no PO and requires --max-total-jod.')
        if args.action == 'batch-inspect' and not args.po:
            parser.error('batch-inspect requires a batch ID.')
        if args.action == 'batch-inspect' and any(v is not None for v in (args.limit, args.max_total_jod, args.scan_limit)):
            parser.error('Batch planning options are only for batch-plan.')
        try:
            plans = batches.BatchPlans()
            result = (batches.plan_batch(ERPNext(), Operations(), plans,
                                        limit=args.limit if args.limit is not None else 5,
                                        max_total_jod=args.max_total_jod,
                                        scan_limit=args.scan_limit if args.scan_limit is not None else 50)
                      if args.action == 'batch-plan' else plans.get(args.po))
        except (ValueError, RuntimeError, OSError, KeyError, sqlite3.Error) as exc:
            parser.exit(1, f'Batch action failed: {exc}\nNo ERPNext records or emails were created by planning.\n')
        print(json.dumps(result, indent=2, default=str))
        return
    if any(v is not None for v in (args.limit, args.max_total_jod, args.scan_limit)):
        parser.error('Batch planning options are only for batch-plan.')
    if not args.po or not re.fullmatch(r'CF25[\w/-]{1,90}', args.po):
        parser.error('Invalid PO reference.')
    if args.action in ('process', 'email-send') and args.confirm != args.po:
        parser.error('Explicit PO confirmation required.')
    if args.action == 'reconcile' and not args.workers_stopped:
        parser.error('Stop all processing workers before reconciliation.')
    if args.action.startswith('email-'):
        from app.ledgermind import notifications
        try:
            mail = notifications.EmailOperations()
            if args.action == 'email-status':
                result = notifications.status(mail, args.po)
            elif args.action == 'email-preview':
                result = notifications.prepare_email(ERPNext(), Operations(), mail, args.po)
            else:
                result = notifications.send_email(ERPNext(), Operations(), mail, args.po,
                                                  approval=args.approval, authorized=True)
        except sqlite3.Error:
            parser.exit(1, 'Local email database error. Inspect email-status and Sent Items; do not resend.\n')
        except (ValueError, RuntimeError, OSError, KeyError) as exc:
            parser.exit(1, f'Email action failed: {exc}\nCheck email-status before any further action.\n')
        print(json.dumps(result, indent=2, default=str))
        if args.action == 'email-send' and result['status'] != 'Accepted':
            raise SystemExit(1)
        return
    store = Operations()
    if args.action == 'inspect':
        result = store.get(args.po)
    elif args.action == 'reconcile':
        result = reconcile(ERPNext(), store, args.po)
    elif args.action == 'pdf':
        from app.ledgermind.documents import generate_pdf
        try:
            result = generate_pdf(ERPNext(), store, args.po)
        except (ValueError, RuntimeError, OSError, KeyError) as exc:
            parser.exit(1, f'PDF export blocked: {exc}\n')
    else:
        result = process(ERPNext(), store, args.po, authorized=True)
    print(json.dumps(result, indent=2, default=str))


if __name__ == '__main__':
    main()
