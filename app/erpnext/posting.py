"""Explicitly authorized, local-only posting-compatible draft creation.

No submission or email. Existing chatbot draft workflow is unchanged.
"""
import os
from decimal import Decimal
from urllib.parse import quote, urlsplit

from app.erpnext import fields, poc
from app.erpnext.debit_note import _draft_lock, require
from app.ledgermind import flags


def configuration(api):
    require(flags.get('LEDGERMIND_POSTING_DRAFTS') == '1',
            'Posting-compatible draft creation is disabled.')
    return read_configuration(api)


def read_configuration(api):
    """Verify accounting masters without authorizing any draft or submission."""
    require(poc.enabled() and urlsplit(api.base).hostname in
            ('localhost', '127.0.0.1', '::1'), 'Local POC only.')
    cfg = dict(company=poc.COMPANY, payable=poc.PAYABLE, item=poc.ITEM,
               adjustment=os.environ['LEDGERMIND_ADJUSTMENT_ACCOUNT'],
               cost_center=os.environ['LEDGERMIND_COST_CENTER'],
               rate=Decimal(os.environ['LEDGERMIND_POC_EXCHANGE_RATE']))
    require(cfg['rate'].is_finite() and cfg['rate'] > 0, 'Invalid POC exchange rate.')
    checks = [
        ('Company', cfg['company'], dict(default_currency='INR')),
        ('Account', cfg['payable'], dict(company=cfg['company'], account_currency='JOD',
                                        account_type='Payable', is_group=0, disabled=0)),
        ('Account', cfg['adjustment'], dict(company=cfg['company'], account_currency='INR',
                                           account_type='Stock Received But Not Billed',
                                           root_type='Liability', is_group=0, disabled=0)),
        ('Cost Center', cfg['cost_center'], dict(company=cfg['company'], is_group=0, disabled=0)),
        ('Item', cfg['item'], dict(disabled=0, is_purchase_item=1, stock_uom='Nos')),
    ]
    for kind, name, expected in checks:
        doc = api.request(kind + '/' + quote(name, safe=''))
        require(doc.get('name') == name and all(doc.get(k) == v for k, v in expected.items()),
                f'Posting configuration mismatch: {kind} {name}.')
    return cfg


def payload(case, cfg, supplier):
    po = case['po']
    return dict(doctype='Purchase Invoice', company=cfg['company'], supplier=supplier,
                bill_no='POC-' + po, docstatus=0, is_return=1, update_stock=0, is_paid=0,
                update_billed_amount_in_purchase_order=0,
                update_billed_amount_in_purchase_receipt=0, disable_rounded_total=1,
                currency='JOD', party_account_currency='JOD', credit_to=cfg['payable'],
                conversion_rate=str(cfg['rate']), taxes_and_charges='', taxes=[],
                remarks=f'LOCAL POC - LedgerMind posting-compatible adjustment for {po}. '
                        f'Illustrative conversion {cfg["rate"]} INR/JOD.',
                **fields.values(case['evidence']),
                items=[dict(item_code=cfg['item'], qty=-1, rate=str(case['amount']),
                            expense_account=cfg['adjustment'], cost_center=cfg['cost_center'],
                            uom='Nos', conversion_factor=1,
                            description=f'AP overbilling adjustment for {po}; no goods returned')])


def verify_draft(doc, name, case, cfg, supplier, *, submitted=False):
    expected = payload(case, cfg, supplier)
    expected['docstatus'] = 1 if submitted else 0
    keys = ('company', 'supplier', 'bill_no', 'docstatus', 'is_return', 'update_stock',
            'is_paid', 'update_billed_amount_in_purchase_order',
            'update_billed_amount_in_purchase_receipt', 'disable_rounded_total',
            'currency', 'party_account_currency', 'credit_to')
    require(doc.get('name') == name and all(doc.get(k) == expected[k] for k in keys)
            and not doc.get('return_against') and not doc.get('taxes')
            and not doc.get('taxes_and_charges')
            and doc.get('supplier_name', '').strip().casefold() == case['supplier'].casefold()
            and doc.get('remarks') == expected['remarks']
            and fields.matches(doc, case['evidence']), 'Unexpected posting draft fields.')
    def number(d, k):
        return Decimal(str(d[k]))
    amount = case['amount']
    require(number(doc, 'conversion_rate') == cfg['rate']
            and number(doc, 'grand_total') == number(doc, 'net_total') == -amount
            and number(doc, 'base_grand_total') == -amount * cfg['rate'],
            'Unexpected posting draft totals.')
    if submitted:
        require(number(doc, 'outstanding_amount') == -amount,
                'Submitted outstanding amount differs from recovery.')
    items = doc.get('items', [])
    require(len(items) == 1, 'Expected one adjustment line.')
    line = items[0]
    require(all(line.get(k) == expected['items'][0][k] for k in
                ('item_code', 'expense_account', 'cost_center', 'uom'))
            and number(line, 'qty') == -1 and number(line, 'rate') == amount
            and number(line, 'conversion_factor') == 1
            and not line.get('purchase_order') and not line.get('purchase_receipt'),
            'Unexpected posting draft item.')


def create(api, po, *, authorized=False, on_prepared=None, on_created=None, before_write=None):
    require(authorized is True, 'Explicit authorization required.')
    with _draft_lock:
        cfg = configuration(api)
        require(not poc.existing(api, po), 'Existing debit note; duplicate blocked.')
        case = poc.snapshot(api, po)
        supplier = api.supplier_id(case['supplier'])
        if before_write is not None:
            before_write(case, cfg, supplier)
        if supplier is None:
            supplier = api.create_supplier(case['supplier'])
        require(not poc.existing(api, po), 'Existing debit note; duplicate blocked.')
        if on_prepared is not None:
            on_prepared(case, cfg, supplier)
        name = None
        try:
            name = api.request('Purchase Invoice', json=payload(case, cfg, supplier))['name']
            require(isinstance(name, str) and bool(name), 'Missing draft reference.')
            if on_created is not None:
                on_created(name)
            doc = api.invoice(name)
            verify_draft(doc, name, case, cfg, supplier)
        except Exception as exc:
            raise RuntimeError(f'Posting draft unconfirmed: {name or "POC-" + po}. '
                               'Reconcile in ERPNext before retrying.') from exc
        return dict(reference=name, po=po, supplier=case['supplier'],
                    amount=str(case['amount']), status='Draft verified', link=api.link(name))
