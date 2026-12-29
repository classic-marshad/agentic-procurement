"""Local single-case processing. Uncertain writes require reconciliation, never replay."""
import json
import os
import re
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from app.erpnext import posting
from app.ledgermind import flags


class Operations:
    def __init__(self, path='instance/ledgermind.sqlite3'):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS operations (
                po TEXT PRIMARY KEY, status TEXT NOT NULL, reference TEXT,
                evidence TEXT, error TEXT, updated TEXT DEFAULT CURRENT_TIMESTAMP)''')

    def get(self, po):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT * FROM operations WHERE po=?', (po,)).fetchone()
            return dict(row) if row else None

    def claim(self, po):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute('INSERT OR IGNORE INTO operations(po,status) VALUES (?,?)',
                              (po, 'Preparing')).rowcount == 1

    def advance(self, po, previous, status, **values):
        if not set(values) <= {'reference', 'evidence', 'error'}:
            raise ValueError('Invalid operation fields.')
        assignments = ', '.join(['status=?', 'updated=CURRENT_TIMESTAMP'] +
                                [f'{key}=?' for key in values])
        with closing(sqlite3.connect(self.path)) as db, db:
            if db.execute(f'UPDATE operations SET {assignments} WHERE po=? AND status=?',
                          (status, *values.values(), po, previous)).rowcount != 1:
                raise RuntimeError('Operation state changed; reconcile before continuing.')


def process(api, store, po, *, authorized=False, batch_id=None, before_write=None, before_submit=None):
    if authorized is not True or flags.get('LEDGERMIND_AUTO_SUBMIT') != '1':
        raise ValueError('Automatic processing is disabled or unauthorized.')
    if not isinstance(po, str) or not re.fullmatch(r'CF25[\w/-]{1,90}', po):
        raise ValueError('Invalid PO reference.')
    if batch_id is not None and (not isinstance(batch_id, str) or not re.fullmatch(r'[a-f0-9]{32}', batch_id)
                                 or flags.get('LEDGERMIND_BATCH_EXECUTE') != '1'
                                 or not callable(before_write) or not callable(before_submit)):
        raise ValueError('Batch processing requires authorization and both evidence guards.')
    # Validate local configuration before claiming an operation.
    posting.configuration(api)
    if not store.claim(po):
        if batch_id is not None:
            raise ValueError('PO already has a LedgerMind operation; batch attempt blocked.')
        return store.get(po)
    state = 'Preparing'
    context = {'batch_id': batch_id} if batch_id is not None else {}

    def prepared(case, cfg, supplier):
        nonlocal state
        context.update(case=case, cfg=cfg, supplier=supplier)
        evidence = json.dumps(context, default=str, allow_nan=False)
        store.advance(po, state, 'Creating', evidence=evidence)
        state = 'Creating'

    def created(name):
        nonlocal state
        store.advance(po, state, 'Draft received', reference=name)
        state = 'Draft received'

    try:
        result = posting.create(api, po, authorized=True,
                                on_prepared=prepared, on_created=created, before_write=before_write)
        name = result['reference']
        case, cfg, supplier = (context[k] for k in ('case', 'cfg', 'supplier'))
        store.advance(po, state, 'Draft verified')
        state = 'Draft verified'
        if before_submit is not None:
            before_submit(case, cfg, supplier, name)
        if posting.configuration(api) != cfg:
            raise ValueError('Accounting configuration changed.')
        doc = api.invoice(name)
        posting.verify_draft(doc, name, case, cfg, supplier)
        store.advance(po, state, 'Submitting')
        state = 'Submitting'
        try:
            api.submit_purchase_return(doc, authorized=True)
        except Exception:
            # Even an error response can follow a committed transaction.
            pass
        submitted = api.invoice(name)
        posting.verify_draft(submitted, name, case, cfg, supplier, submitted=True)
        store.advance(po, state, 'Submitted')
    except Exception as exc:
        store.advance(po, state, 'Unconfirmed', error=type(exc).__name__ +
                      ': inspect ERPNext before retrying')
    return store.get(po)
