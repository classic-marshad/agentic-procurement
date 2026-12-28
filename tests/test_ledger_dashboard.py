"""Read-only overview tests; all fixtures and writes are confined to temp SQLite files."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from time import time
from unittest.mock import Mock, patch

from chat import app
from app.erpnext import fields
from app.ledgermind import batches, dashboard, execution, workflow
from app.ledgermind.batch_email_recovery import RecoveryEmails

BATCH = 'a' * 32
SUPPLIER = 'Supplier <script>alert(1)</script>'
TOKEN = 'secret-approval-never-return'
HEADERS = {'X-Local-Chat': '1'}


def seed(root):
    """Synthetic records matching the existing local journal schema."""
    ops = workflow.Operations(root / 'ledgermind.sqlite3')
    plans = batches.BatchPlans(root / 'ledgermind-batches.sqlite3')
    runs = execution.BatchRuns(plans.path)
    mail = RecoveryEmails(root / 'ledgermind-email.sqlite3')
    items = []
    for i, amount in enumerate(('1857.00', '1113.22', '1231.92'), start=1):
        po, name = f'CF25/PO{i}', f'ACC-PINV-2026-0000{i}'
        evidence = dict(zip(fields.LABELS, [po, SUPPLIER, 'Buyer', '10', '1000', '10', '1000',
                                           '10', '0', '15', amount, '0', amount]))
        case = dict(poc=True, po=po, invoice=po, currency='JOD', supplier=SUPPLIER,
                    amount=amount, gross=amount, adjusted='0', evidence=evidence)
        cfg = dict(company='Test Company', payable='Payable', item='Item',
                   adjustment='Adjustment', cost_center='Main', rate='130')
        saved = dict(case=case, cfg=cfg, supplier=SUPPLIER)
        if i < 3:
            saved['batch_id'] = BATCH
            items.append(dict(po=po, supplier=SUPPLIER, supplier_id=SUPPLIER,
                              amount_jod=amount, supplier_action='existing', case=case))
        ops.claim(po)
        ops.advance(po, 'Preparing', 'Submitted', reference=name, evidence=json.dumps(saved))
        mail.prepare(po, name, TOKEN, time()+600, {'configuration': {'address': 'hidden@example.com',
                     'smtp_password': 'hidden-password'}, 'subject': 'hidden-subject'})
        mail.claim(po, TOKEN)
        mail.finish(po, TOKEN, 'Accepted')
    plan = plans.save(dict(schema_version=1, batch_id=BATCH, created_utc='2026-12-28T13:23:47+00:00',
                          currency='JOD', execution_authorized=False, status='Planned',
                          requested_count=3, scan_limit=50, selected_count=2, candidates=items,
                          max_total_jod='3000.00', total_potential_recovery_jod='2970.22',
                          remaining_cap_jod='29.78'))
    runs.prepare(plan, TOKEN, time()+900, {'plan_sha256': plan['plan_sha256']})
    runs.claim(BATCH, TOKEN)
    for i, item in enumerate(items, start=1):
        runs.mark_item(BATCH,item['po'],'Pending','Processing')
        runs.mark_item(BATCH,item['po'],'Processing','Submitted',
                       operation_status='Submitted',reference=f'ACC-PINV-2026-0000{i}')
    with closing(sqlite3.connect(runs.path)) as db, db:
        db.execute("UPDATE batch_runs SET status='Completed' WHERE batch_id=?", (BATCH,))
    with closing(sqlite3.connect(mail.path)) as db, db:
        db.execute("""INSERT INTO batch_emails (batch_id,supplier_id,status,token,expires,preview)
                      VALUES (?,?,'Accepted',?,?,?)""", (BATCH, SUPPLIER, TOKEN, time()+600, '{}'))
        db.execute("""INSERT INTO batch_email_recoveries
                      (batch_id,supplier_id,status,token,expires,original,acknowledgement)
                      VALUES (?,?,'Accepted',?,?,?,?)""",
                   (BATCH, SUPPLIER, TOKEN, time()+600,
                    json.dumps(dict(batch_id=BATCH, supplier_id=SUPPLIER, status='Unconfirmed',
                                    preview={'address':'hidden@example.com'})), 'private acknowledgement'))
    return ops, plans, mail


class DashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'instance'
        self.enterContext(patch.object(dashboard, 'INSTANCE_DIRECTORY', self.root))
        self.client = app.test_client()

    def get(self):
        self.client.get('/ledgermind').close()
        return self.client.get('/api/ledgermind/overview', headers=HEADERS)

    def test_page_and_chat_navigation(self):
        r = self.client.get('/ledgermind')
        self.assertEqual(r.status_code, 200)
        self.assertIn(b'Recovery overview', r.data)
        self.assertEqual(r.headers['Cache-Control'], 'no-store')
        self.assertIn("frame-ancestors 'none'", r.headers['Content-Security-Policy'])
        r.close()
        r = self.client.get('/')
        self.assertIn(b'href="/ledgermind" target="_blank" rel="noopener"', r.data)
        r.close()

    def test_requires_local_session_and_header(self):
        self.assertEqual(self.client.get('/api/ledgermind/overview', headers=HEADERS).status_code, 403)
        self.client.get('/ledgermind').close()
        self.assertEqual(self.client.get('/api/ledgermind/overview').status_code, 403)
        self.assertEqual(self.client.get('/api/ledgermind/overview', headers=HEADERS).status_code, 200)
        self.assertEqual(self.client.get('/api/ledgermind/overview', headers=HEADERS,
                                         base_url='http://example.org').status_code, 400)

    def test_no_mutation_routes(self):
        self.client.get('/ledgermind').close()
        for method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            self.assertEqual(self.client.open('/api/ledgermind/overview', method=method,
                                              headers=HEADERS).status_code, 405)
        self.assertFalse(self.root.exists())

    def test_uninitialized_journals_not_created(self):
        result = self.get().get_json()
        for key in ('operations','batches','notifications','supplier_groups','recoveries'):
            self.assertEqual(result[key]['state'], 'not_initialized')
            self.assertEqual(result[key]['rows'], [])
        self.assertFalse(self.root.exists())

    def test_empty_existing_journal_distinct_from_missing(self):
        workflow.Operations(self.root / 'ledgermind.sqlite3')
        result = self.get().get_json()
        self.assertEqual(result['operations']['state'], 'available')
        self.assertEqual(result['operations']['submitted_total_jod'], '0.00')
        self.assertEqual(result['batches']['state'], 'not_initialized')

    def test_readonly_snapshot_expected_counts_and_totals(self):
        seed(self.root)
        before = {p.name:p.read_bytes() for p in self.root.iterdir()}
        # No call to connected services or constructors even when journals exist.
        with patch('requests.Session.request', side_effect=AssertionError('No network')), \
             patch('app.ledgermind.workflow.Operations.__init__', side_effect=AssertionError), \
             patch('app.ledgermind.batches.BatchPlans.__init__', side_effect=AssertionError), \
             patch('app.ledgermind.notifications.EmailOperations.__init__', side_effect=AssertionError):
            r = self.get()
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers['Cache-Control'], 'no-store')
            data = r.get_json()
            self.assertEqual(data['operations']['submitted_count'], 3)
            self.assertEqual(data['operations']['submitted_total_jod'], '4202.14')
            batch = data['batches']['rows'][0]
            self.assertEqual((batch['status'], batch['planned_total_jod'], batch['recorded_submitted_count']),
                             ('Completed','2970.22',2))
            self.assertEqual([r['status'] for r in data['notifications']['rows']], ['Accepted']*3)
            self.assertEqual(data['supplier_groups']['rows'][0]['status'], 'Accepted')
            self.assertEqual(data['recoveries']['rows'][0]['original_status'], 'Unconfirmed')
            self.assertEqual(data['recoveries']['rows'][0]['status'], 'Accepted')
            self.assertEqual(self.get().status_code, 200)
        self.assertEqual(before, {p.name:p.read_bytes() for p in self.root.iterdir()})

    def test_no_raw_metadata_or_tokens(self):
        seed(self.root)
        r = self.get()
        data = r.get_json()
        raw = json.dumps(data)
        for forbidden in (TOKEN, 'hidden@example.com', 'hidden-password', 'hidden-subject',
                          'private acknowledgement', 'Test Company', 'payload_sha256',
                          '"evidence"', '"preview"', '"token"', '"expires"', 'original_token_sha256'):
            self.assertNotIn(forbidden, raw)
        self.assertEqual(data['operations']['rows'][0]['supplier'], SUPPLIER)

    def test_display_window_excludes_older_rows_from_totals(self):
        ops, _, _ = seed(self.root)
        for i in range(110):
            ops.claim(f'CF25/POolder{i:03d}')
        with closing(sqlite3.connect(ops.path)) as db, db:
            db.execute("UPDATE operations SET updated='2000-01-01' WHERE status='Submitted'")
        section = self.get().get_json()['operations']
        self.assertTrue(section['has_more'])
        self.assertEqual(len(section['rows']), 100)
        self.assertEqual(section['submitted_count'], 0)
        self.assertEqual(section['submitted_total_jod'], '0.00')

    def test_in_progress_operation_not_counted_as_submitted(self):
        ops, _, _ = seed(self.root)
        ops.claim('CF25/POwaiting')
        ops.advance('CF25/POwaiting', 'Preparing', 'Unconfirmed', error='secret-error')
        data = self.get().get_json()
        row = next(r for r in data['operations']['rows'] if r['po']=='CF25/POwaiting')
        self.assertIsNone(row['amount_jod'])
        self.assertEqual(data['operations']['submitted_count'], 3)
        self.assertNotIn('secret-error',json.dumps(data))

    def test_expired_previews_and_reviews_not_current_authorization(self):
        _, plans, mail = seed(self.root)
        with closing(sqlite3.connect(plans.path)) as db, db:
            db.execute("UPDATE batch_runs SET status='Ready',expires=0")
            db.execute("UPDATE batch_run_items SET status='Pending'")
        with closing(sqlite3.connect(mail.path)) as db, db:
            db.execute("UPDATE batch_emails SET status='Preview',expires=0")
            db.execute("UPDATE submitted_emails SET status='Preview',expires=0")
        data = self.get().get_json()
        self.assertTrue(data['batches']['rows'][0]['expired'])
        self.assertTrue(data['supplier_groups']['rows'][0]['expired'])
        self.assertTrue(all(r['expired'] for r in data['notifications']['rows']))

    def test_corrupt_database_returns_sanitized_error_instead_of_zeros(self):
        self.root.mkdir()
        (self.root / 'ledgermind.sqlite3').write_bytes(b'private corrupted file')
        r = self.get()
        self.assertEqual(r.status_code, 503)
        self.assertEqual(set(r.get_json()), {'error'})
        self.assertNotIn('private', r.get_json()['error'])
        self.assertEqual(r.headers['Cache-Control'], 'no-store')

    def test_corrupt_submitted_evidence_blocks_summary(self):
        ops, _, _ = seed(self.root)
        with closing(sqlite3.connect(ops.path)) as db, db:
            db.execute("UPDATE operations SET evidence='{}' WHERE po='CF25/PO1'")
        self.assertEqual(self.get().status_code, 503)

    def test_duplicate_submitted_reference_blocked(self):
        ops, _, _ = seed(self.root)
        with closing(sqlite3.connect(ops.path)) as db, db:
            db.execute("UPDATE operations SET reference='ACC-PINV-2026-00001'")
        self.assertEqual(self.get().status_code, 503)

    def test_plan_checksum_mismatch_blocked(self):
        _, plans, _ = seed(self.root)
        with closing(sqlite3.connect(plans.path)) as db, db:
            db.execute("UPDATE batch_plans SET payload='{}'")
        self.assertEqual(self.get().status_code, 503)

    def test_inconsistent_batch_item_blocked(self):
        _, plans, _ = seed(self.root)
        with closing(sqlite3.connect(plans.path)) as db, db:
            db.execute("UPDATE batch_run_items SET amount_jod='0.00'")
        self.assertEqual(self.get().status_code, 503)

    def test_database_connection_enforces_readonly(self):
        ops, _, _ = seed(self.root)
        with dashboard._read_db(ops.path) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("UPDATE operations SET status='Unconfirmed'")


class CandidateScanTests(unittest.TestCase):
    HEADERS = {'X-Local-Chat': '1'}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'instance'
        self.enterContext(patch.object(dashboard, 'INSTANCE_DIRECTORY', self.root))
        self.enterContext(patch.dict('os.environ', ERPNEXT_LOCAL_POC='1'))
        self.api = Mock(base='http://localhost:8080')
        self.api.request.return_value = []
        self.erp = self.enterContext(patch.object(dashboard, 'ERPNext', return_value=self.api))
        self.query = self.enterContext(patch.object(batches, 'get_overbilling_cases')).invoke
        self.query.return_value = [self.row(1)]
        self.client = app.test_client()

    @staticmethod
    def row(i, **extra):
        return dict(po_number=f'CF25/PO{i}', supplier_name='Supplier <test>',
                    po_total_value_JOD='1000.00', invoice_value_JOD='950.00',
                    overbilled_JOD='50.10', debit_note_already_raised_JOD='10.00',
                    net_potential_recovery_JOD='40.10', balance_payable_JOD='0.00', **extra)

    def get(self):
        self.client.get('/ledgermind').close()
        return self.client.get('/api/ledgermind/candidates', headers=self.HEADERS)

    def test_explicit_scan_only_read_calls_no_local_journal_created(self):
        self.client.get('/ledgermind').close()
        self.client.get('/api/ledgermind/overview', headers=self.HEADERS)
        self.erp.assert_not_called()
        self.query.assert_not_called()
        response = self.get()
        self.assertEqual(response.status_code, 200)
        value = response.get_json()
        self.assertEqual(value['rows'][0]['status'], 'Candidate')
        self.assertEqual(value['total_potential_jod'], '40.10')
        self.assertEqual(value['scanned_rows'], 1)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.query.assert_called_once_with({'limit':20})
        self.assertEqual(self.api.request.call_count, 4)
        self.assertTrue(all(c.kwargs['params']['fields']=='["name"]' for c in self.api.request.call_args_list))
        self.assertFalse(self.root.exists())
        self.api.create_supplier.assert_not_called()
        self.api.submit_purchase_return.assert_not_called()

    def test_excludes_local_claims_all_states_and_exact_active_erp_refs(self):
        ops = workflow.Operations(self.root / 'ledgermind.sqlite3')
        ops.claim('CF25/PO1')
        before = ops.path.read_bytes()
        self.query.return_value = [self.row(i) for i in (1,2,3)]
        def lookup(kind, **kwargs):
            return [{'name':'existing'}] if 'CF25/PO2' in kwargs['params']['filters'] else []
        self.api.request.side_effect = lookup
        result = self.get().get_json()
        self.assertEqual([r['po'] for r in result['rows']], ['CF25/PO3'])
        self.assertEqual(result['skipped_counts'], {'existing_operation':1,'existing_erpnext_reference':1})
        self.assertEqual(ops.path.read_bytes(), before)

    def test_duplicate_rows_excluded_not_summed(self):
        self.query.return_value = [self.row(1),self.row(1),self.row(2)]
        data = self.get().get_json()
        self.assertEqual(data['skipped_counts'], {'ambiguous_in_window':2})
        self.assertEqual(data['total_potential_jod'], '40.10')

    def test_local_claim_created_during_lookup_excluded(self):
        ops = workflow.Operations(self.root / 'ledgermind.sqlite3')
        def lookup(*args, **kwargs):
            ops.claim('CF25/PO1')
            return []
        self.api.request.side_effect = lookup
        data = self.get().get_json()
        self.assertEqual(data['rows'], [])
        self.assertEqual(data['skipped_counts'], {'existing_operation':1})

    def test_erp_failure_aborts_scan_and_hides_error_details(self):
        self.api.request.side_effect=RuntimeError('SECRET transport error')
        r=self.get()
        self.assertEqual(r.status_code,503)
        self.assertEqual(set(r.get_json()),{'error'})
        self.assertNotIn('SECRET',r.get_json()['error'])
        self.api.request.side_effect=None
        self.api.request.return_value=[]
        self.assertEqual(self.get().status_code,200)

    def test_poc_disabled_or_remote_blocks_before_query(self):
        with patch.dict('os.environ', ERPNEXT_LOCAL_POC='0'):
            self.assertEqual(self.get().status_code,503)
        self.api.base='https://remote.invalid'
        self.assertEqual(self.get().status_code,503)
        self.query.assert_not_called()

    def test_bad_amount_and_oversized_page_fail_closed(self):
        self.query.return_value=[dict(self.row(1),net_potential_recovery_JOD='NaN')]
        self.assertEqual(self.get().status_code,503)
        self.query.return_value=[self.row(i) for i in range(21)]
        self.assertEqual(self.get().status_code,503)

    def test_missing_header_session_and_post_blocked(self):
        self.assertEqual(self.client.get('/api/ledgermind/candidates',headers=self.HEADERS).status_code,403)
        self.client.get('/ledgermind').close()
        self.assertEqual(self.client.get('/api/ledgermind/candidates').status_code,403)
        self.assertEqual(self.client.post('/api/ledgermind/candidates',headers=self.HEADERS).status_code,405)
        self.query.assert_not_called()

    def test_concurrent_scan_blocked(self):
        self.client.get('/ledgermind').close()
        self.assertTrue(dashboard._scan_lock.acquire(blocking=False))
        try:
            self.assertEqual(self.client.get('/api/ledgermind/candidates',headers=self.HEADERS).status_code,429)
        finally:
            dashboard._scan_lock.release()
        self.erp.assert_not_called()

    def test_preferred_assets_and_font_served_under_csp(self):
        r=self.client.get('/ledgermind')
        self.assertIn(b'Overbilling Cases',r.data)
        self.assertIn(b'/static/ledger/styles.css',r.data)
        self.assertIn(b'/static/ledger/app.js',r.data)
        self.assertNotIn(b'Process All',r.data)
        self.assertIn("font-src 'self'",r.headers['Content-Security-Policy'])
        r.close()
        r=self.client.get('/static/ledger/fonts/IBMPlexSans-Regular-Latin1.woff2')
        self.assertEqual(r.status_code,200)
        self.assertTrue(r.data.startswith(b'wOF2'))
        r.close()


if __name__ == '__main__':
    unittest.main()
