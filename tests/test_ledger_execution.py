import copy
import json
import tempfile
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import unquote

from app.erpnext import poc
from app.ledgermind import batches, cli, execution as e, workflow
from tests import test_ledger_batches


class BatchExecutionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        self.operations = workflow.Operations(path / 'ops.sqlite3')
        self.plans = batches.BatchPlans(path / 'batches.sqlite3')
        self.runs = e.BatchRuns(path / 'batches.sqlite3')
        self.rows = [test_ledger_batches.candidate('CF25/PO1', '1857.00'),
                     test_ledger_batches.candidate('CF25/PO2', '1113.22')]
        self.enterContext(patch.dict('os.environ', ERPNEXT_LOCAL_POC='1',
                          LEDGERMIND_BATCH_EXECUTE='0', LEDGERMIND_POSTING_DRAFTS='0',
                          LEDGERMIND_AUTO_SUBMIT='0', LEDGERMIND_EMAIL_SEND='0',
                          LEDGERMIND_ADJUSTMENT_ACCOUNT='Adjustment', LEDGERMIND_COST_CENTER='Main',
                          LEDGERMIND_POC_EXCHANGE_RATE='130'))
        self.api = Mock(base='http://localhost:8080')
        self.api.has_active_source_po.return_value = False
        self.api.invoices_for_po.return_value = []
        self.api.supplier_id.return_value = 'SUP-1'
        self.docs = {}
        self.posts = []
        self.api.request.side_effect = self.request
        self.api.invoice.side_effect = lambda name: copy.deepcopy(self.docs[name])
        self.api.submit_purchase_return.side_effect = self.submit
        self.warehouse = self.enterContext(patch.object(batches, 'get_overbilling_cases'))
        self.warehouse.invoke.side_effect = lambda args: self.rows[args['offset_rows']:args['offset_rows']+args['limit']]
        self.exact = self.enterContext(patch.object(poc, 'get_overbilling_cases'))
        self.exact.invoke.side_effect = self.exact_rows
        self.plan = batches.plan_batch(self.api, self.operations, self.plans, limit=2,
                                       max_total_jod='3000', scan_limit=5)
        self.batch_id = self.plan['batch_id']

    def exact_rows(self, args):
        return copy.deepcopy([r for r in self.rows if r['po_number'] == args['po_number']])

    def request(self, kind, **kwargs):
        if 'json' in kwargs:
            self.assertEqual(kind, 'Purchase Invoice')
            payload = copy.deepcopy(kwargs['json'])
            self.posts.append(payload)
            name = f'ACC-PINV-2026-{len(self.posts):05}'
            amount = Decimal(payload['items'][0]['rate'])
            self.docs[name] = dict(payload, name=name, supplier_name='Example Supplier',
                                   grand_total=-amount, net_total=-amount,
                                   base_grand_total=-amount * Decimal(payload['conversion_rate']))
            return {'name': name}
        if '/' in kind:
            doctype, name = kind.split('/', 1)
            name = unquote(name)
            masters = {
                'Company': dict(default_currency='INR'),
                'Account': (dict(company=poc.COMPANY, account_currency='JOD', account_type='Payable', is_group=0, disabled=0)
                            if name == poc.PAYABLE else dict(company=poc.COMPANY, account_currency='INR',
                                       account_type='Stock Received But Not Billed', root_type='Liability', is_group=0, disabled=0)),
                'Cost Center': dict(company=poc.COMPANY, is_group=0, disabled=0),
                'Item': dict(disabled=0, is_purchase_item=1, stock_uom='Nos'),
            }
            return dict(masters[doctype], name=name)
        filters = json.loads(kwargs['params']['filters'])
        field, value = filters[0][-3], filters[0][-1]
        if kind == 'Purchase Invoice' and field in ('bill_no', 'custom_dbx_po_number'):
            return [{'name': name} for name, doc in self.docs.items() if doc.get(field) == value and doc['docstatus'] != 2]
        return []

    def submit(self, doc, *, authorized=False):
        self.assertTrue(authorized)
        self.assertEqual(doc['docstatus'], 0)
        self.docs[doc['name']].update(docstatus=1, outstanding_amount=doc['grand_total'])
        return self.docs[doc['name']]

    def review(self):
        return e.review_batch(self.api, self.operations, self.plans, self.runs, self.batch_id)

    def enabled(self):
        return patch.dict('os.environ', LEDGERMIND_BATCH_EXECUTE='1', LEDGERMIND_POSTING_DRAFTS='1', LEDGERMIND_AUTO_SUBMIT='1')

    def execute(self, review, authorized=True):
        return e.execute_batch(self.api, self.operations, self.plans, self.runs, self.batch_id,
                               approval=review['approval'], authorized=authorized)

    def no_writes(self):
        self.assertEqual(self.posts, [])
        self.api.submit_purchase_return.assert_not_called()
        self.api.create_supplier.assert_not_called()

    def test_review_read_only_with_write_flags_off(self):
        review = self.review()
        self.assertEqual(review['status'], 'Ready')
        self.assertEqual(review['total_jod'], '2970.22')
        self.assertEqual(review['total_company_currency_inr'], '386128.60')
        result = e.status(e.BatchRuns(self.runs.path), self.batch_id)
        self.assertEqual(result['status'], 'Ready')
        self.assertNotIn('approval', result)
        self.assertNotIn(review['approval'], json.dumps(result))
        self.assertIsNone(self.operations.get('CF25/PO1'))
        self.no_writes()

    def test_success_posts_two_independent_notes_and_blocks_replay(self):
        review = self.review()
        with self.enabled():
            result = self.execute(review)
            with self.assertRaises(ValueError):
                self.execute(review)
            with self.assertRaises(ValueError):
                self.review()
        self.assertEqual(result['status'], 'Completed')
        self.assertEqual(result['verified_submitted_total_jod'], '2970.22')
        self.assertEqual(result['submitted_count'], 2)
        self.assertEqual(self.api.submit_purchase_return.call_count, 2)
        self.assertEqual([p['bill_no'] for p in self.posts], ['POC-CF25/PO1', 'POC-CF25/PO2'])
        for item, payload in zip(result['items'], self.posts):
            self.assertEqual((payload['is_return'], payload['update_stock'], payload['docstatus']), (1, 0, 0))
            self.assertEqual(payload['items'][0]['rate'], item['amount_jod'])
            stored = self.operations.get(item['po'])
            self.assertEqual(stored['status'], 'Submitted')
            self.assertEqual(json.loads(stored['evidence'])['batch_id'], self.batch_id)
        self.api.create_supplier.assert_not_called()
        self.assertEqual(result, e.status(e.BatchRuns(self.runs.path), self.batch_id))

    def test_requires_all_flags_and_explicit_authorization(self):
        review = self.review()
        with self.assertRaises(ValueError):
            self.execute(review)
        with self.enabled():
            for flag in ('LEDGERMIND_BATCH_EXECUTE', 'LEDGERMIND_POSTING_DRAFTS', 'LEDGERMIND_AUTO_SUBMIT'):
                with patch.dict('os.environ', {flag:'0'}), self.assertRaises(ValueError):
                    self.execute(review)
            with self.assertRaises(ValueError):
                self.execute(review, authorized=False)
            for flag in ('LEDGERMIND_EMAIL_SEND','LEDGERMIND_BATCH_EMAIL_SEND'):
                with patch.dict('os.environ', {flag:'1'}), self.assertRaises(ValueError):
                    self.execute(review)
        self.no_writes()

    def test_approval_wrong_expired_replaced(self):
        first = self.review()
        with self.enabled():
            with self.assertRaises(ValueError):
                self.execute(dict(first, approval='a' * 64))
            with patch.object(e, 'time', return_value=self.runs.get(self.batch_id)['expires'] + 1):
                with self.assertRaises(ValueError):
                    self.execute(first)
            second = self.review()
            self.assertNotEqual(first['approval'], second['approval'])
            with self.assertRaises(ValueError):
                self.execute(first)
        self.no_writes()

    def test_changed_configuration_blocks_execution(self):
        review = self.review()
        with self.enabled(), patch.dict('os.environ', LEDGERMIND_POC_EXCHANGE_RATE='131'):
            with self.assertRaises(ValueError):
                self.execute(review)
        self.assertEqual(self.runs.get(self.batch_id)['status'], 'Ready')
        self.no_writes()

    def test_fresh_changed_evidence_or_supplier_blocks_every_write(self):
        review = self.review()
        self.rows[1]['buyer_name'] = 'Changed'
        with self.enabled(), self.assertRaises(ValueError):
            self.execute(review)
        self.rows[1]['buyer_name'] = 'Buyer'
        self.api.supplier_id.return_value = 'OTHER'
        with self.enabled(), self.assertRaises(ValueError):
            self.execute(review)
        self.no_writes()

    def test_existing_operation_blocks_before_batch_claim(self):
        review = self.review()
        self.operations.claim('CF25/PO2')
        with self.enabled(), self.assertRaises(ValueError):
            self.execute(review)
        self.assertEqual(self.runs.get(self.batch_id)['status'], 'Ready')
        self.no_writes()

    def test_new_supplier_plan_blocked_before_review(self):
        self.api.supplier_id.return_value = None
        new = batches.plan_batch(self.api, self.operations, self.plans, limit=2, max_total_jod='3000', scan_limit=5)
        self.batch_id = new['batch_id']
        with self.assertRaises(ValueError):
            self.review()
        self.no_writes()

    def test_plan_cap_and_duplicate_identity_validated_even_if_checksum_matches(self):
        for change in ('cap', 'duplicate'):
            plan = copy.deepcopy(self.plan)
            plan.pop('plan_sha256')
            plan['batch_id'] = ('a' if change == 'cap' else 'b') * 32
            if change == 'cap':
                plan['max_total_jod'] = '2000.00'
            else:
                plan['candidates'][1] = plan['candidates'][0]
            self.plans.save(plan)
            self.batch_id = plan['batch_id']
            with self.assertRaises(ValueError):
                self.review()
        self.no_writes()

    def test_review_local_only_and_same_instance(self):
        self.api.base = 'https://remote.example.test'
        with self.assertRaises(ValueError):
            self.review()
        self.api.base = 'http://localhost:8081'
        with self.assertRaises(ValueError):
            self.review()
        self.no_writes()

    def change_exact(self, at):
        calls = Counter()
        def exact(args):
            po = args['po_number']
            calls[po] += 1
            result = self.exact_rows(args)
            if po == 'CF25/PO1' and calls[po] >= at:
                result[0]['buyer_name'] = 'Late change'
            return result
        self.exact.invoke.side_effect = exact

    def test_change_inside_posting_create_is_blocked_before_post(self):
        review = self.review()
        self.change_exact(3)
        with self.enabled():
            result = self.execute(review)
        self.assertEqual(result['status'], 'Stopped')
        self.assertEqual(result['items'][0]['status'], 'Unconfirmed')
        self.assertEqual(result['items'][1]['status'], 'Pending')
        self.assertEqual(self.operations.get('CF25/PO1')['status'], 'Unconfirmed')
        self.no_writes()

    def test_change_after_draft_is_blocked_before_submit(self):
        review = self.review()
        self.change_exact(4)
        with self.enabled():
            result = self.execute(review)
        self.assertEqual(result['status'], 'Stopped')
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(result['items'][0]['status'], 'Unconfirmed')
        self.assertEqual(result['items'][1]['status'], 'Pending')
        self.assertEqual(next(iter(self.docs.values()))['docstatus'], 0)
        self.api.submit_purchase_return.assert_not_called()

    def test_supplier_disappears_inside_create_no_supplier_created(self):
        review = self.review()
        calls = Counter()
        def supplier(name):
            calls[name] += 1
            return None if calls[name] >= 4 else 'SUP-1'
        # two preflight lookups, one per-item precheck, then create lookup
        self.api.supplier_id.side_effect = supplier
        with self.enabled():
            result = self.execute(review)
        self.assertEqual(result['status'], 'Stopped')
        self.no_writes()

    def test_unconfirmed_submit_stops_remaining_po_and_no_replay(self):
        review = self.review()
        self.api.submit_purchase_return.side_effect = TimeoutError('unknown result')
        with self.enabled():
            result = self.execute(review)
            with self.assertRaises(ValueError):
                self.execute(review)
        self.assertEqual(result['status'], 'Stopped')
        self.assertEqual(result['items'][0]['status'], 'Unconfirmed')
        self.assertEqual(result['items'][1]['status'], 'Pending')
        self.assertEqual(result['verified_submitted_total_jod'], '0.00')
        self.api.submit_purchase_return.assert_called_once()
        self.assertEqual(len(self.posts), 1)
        self.assertIsNone(self.operations.get('CF25/PO2'))

    def test_timeout_after_committed_submission_recovers_via_readback(self):
        review = self.review()
        def submit_then_timeout(doc, **kwargs):
            self.submit(doc, **kwargs)
            raise TimeoutError()
        self.api.submit_purchase_return.side_effect = submit_then_timeout
        with self.enabled():
            result = self.execute(review)
        self.assertEqual(result['status'], 'Completed')
        self.assertEqual(len(self.posts), 2)

    def test_duplicate_reference_after_draft_blocks_submit(self):
        review = self.review()
        original = self.request
        def request(kind, **kwargs):
            rows = original(kind, **kwargs)
            if kind == 'Purchase Invoice' and 'params' in kwargs:
                filters = json.loads(kwargs['params']['filters'])
                if filters[0][0] == 'bill_no' and len(rows) == 1:
                    return rows + [{'name': 'another'}]
            return rows
        self.api.request.side_effect = request
        with self.enabled():
            result = self.execute(review)
        self.assertEqual(result['status'], 'Stopped')
        self.assertEqual(len(self.posts), 1)
        self.api.submit_purchase_return.assert_not_called()

    def test_local_claim_race_does_not_credit_existing_operation(self):
        review = self.review()
        original = self.operations.claim
        def competing_claim(po):
            original(po)
            return False
        with self.enabled(), patch.object(self.operations, 'claim', side_effect=competing_claim):
            result = self.execute(review)
        self.assertEqual(result['status'], 'Stopped')
        self.assertEqual(result['submitted_count'], 0)
        self.no_writes()

    def test_concurrent_claim_one_winner_and_running_blocks_other_batch(self):
        review = self.review()
        other = batches.plan_batch(self.api, self.operations, self.plans, limit=2, max_total_jod='3000', scan_limit=5)
        other_review = e.review_batch(self.api, self.operations, self.plans, self.runs, other['batch_id'])
        pairs = [(self.batch_id, review['approval']), (other['batch_id'], other_review['approval'])]
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(lambda pair: self.runs.claim(*pair), pairs))
        self.assertEqual(sorted(result), [False, True])
        self.no_writes()

    def test_interrupted_running_never_replayed(self):
        review = self.review()
        self.assertTrue(self.runs.claim(self.batch_id, review['approval']))
        self.runs.mark_item(self.batch_id, 'CF25/PO1', 'Pending', 'Processing')
        with self.enabled(), self.assertRaises(ValueError):
            self.execute(review)
        self.assertEqual(e.status(self.runs, self.batch_id)['status'], 'Running')
        self.no_writes()

    def test_batch_execution_cli_dispatch_requires_stopped_workers(self):
        review = self.review()
        args = ['cli', 'batch-execute', self.batch_id, '--confirm', self.batch_id,
                '--approval', review['approval']]
        with patch('sys.argv', args), patch.object(cli, 'ERPNext') as erp, self.assertRaises(SystemExit):
            cli.main()
        erp.assert_not_called()
        with patch('sys.argv', args + ['--workers-stopped']), \
             patch.object(e, 'BatchRuns', return_value=self.runs), \
             patch.object(batches, 'BatchPlans', return_value=self.plans), \
             patch.object(cli, 'Operations', return_value=self.operations), \
             patch.object(cli, 'ERPNext', return_value=self.api), \
             patch.object(e, 'execute_batch', return_value={'status': 'Completed'}) as run, patch('builtins.print'):
            cli.main()
        run.assert_called_once_with(self.api, self.operations, self.plans, self.runs, self.batch_id,
                                    approval=review['approval'], authorized=True)
        self.no_writes()

    def test_failure_persisting_item_result_leaves_running_and_no_replay(self):
        review = self.review()
        original = self.runs.mark_item
        def fail_after_submit(batch_id, po, previous, status, **kwargs):
            if status == 'Submitted':
                raise RuntimeError('database write failed')
            return original(batch_id, po, previous, status, **kwargs)
        with self.enabled(), patch.object(self.runs, 'mark_item', side_effect=fail_after_submit):
            with self.assertRaises(RuntimeError):
                self.execute(review)
            with self.assertRaises(ValueError):
                self.execute(review)
        result = e.status(self.runs, self.batch_id)
        self.assertEqual(result['status'], 'Running')
        self.assertEqual(result['items'][0]['status'], 'Processing')
        self.assertEqual(self.operations.get('CF25/PO1')['status'], 'Submitted')
        self.assertIsNone(self.operations.get('CF25/PO2'))
        self.assertEqual(len(self.posts), 1)

    def test_cli_status_offline_and_confirmation_required(self):
        self.review()
        with patch('sys.argv', ['cli', 'batch-status', self.batch_id]), \
             patch.object(e, 'BatchRuns', return_value=self.runs), \
             patch.object(cli, 'ERPNext') as erp, patch('builtins.print') as display:
            cli.main()
        erp.assert_not_called()
        self.assertEqual(json.loads(display.call_args.args[0])['status'], 'Ready')
        with patch('sys.argv', ['cli', 'batch-execute', self.batch_id]), \
             patch.object(cli, 'ERPNext') as erp, self.assertRaises(SystemExit):
            cli.main()
        erp.assert_not_called()
        self.no_writes()


if __name__ == '__main__':
    unittest.main()
