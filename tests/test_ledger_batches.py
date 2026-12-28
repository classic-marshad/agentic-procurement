import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from app.erpnext import fields, poc
from app.ledgermind import batches as b, cli
from app.ledgermind.workflow import Operations


def candidate(po, amount='100.00', supplier='Example Supplier'):
    return dict(zip(fields.LABELS, [po, supplier, 'Buyer', '10', '1000.00', '10',
                                    '1000.00', '10', '0.00', '10.00', amount, '0.00', amount]),
                po_total_value_JOD='1000.00')


class BatchPlanningTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.operations = Operations(Path(temp.name) / 'ops.sqlite3')
        self.plans = b.BatchPlans(Path(temp.name) / 'batches.sqlite3')
        self.rows = [candidate(f'CF25/PO{i}') for i in range(1, 5)]
        self.enterContext(patch.dict('os.environ', ERPNEXT_LOCAL_POC='1',
                          LEDGERMIND_POSTING_DRAFTS='0', LEDGERMIND_AUTO_SUBMIT='0', LEDGERMIND_EMAIL_SEND='0'))
        self.api = Mock(base='http://localhost:8080')
        self.api.has_active_source_po.return_value = False
        self.api.invoices_for_po.return_value = []
        self.api.request.return_value = []
        self.api.supplier_id.return_value = 'SUP-1'
        self.warehouse = self.enterContext(patch.object(b, 'get_overbilling_cases'))
        self.exact = self.enterContext(patch.object(poc, 'get_overbilling_cases'))
        self.warehouse.invoke.side_effect = self.page
        self.exact.invoke.side_effect = self.exact_rows

    def page(self, args):
        offset, limit = args['offset_rows'], args['limit']
        return self.rows[offset:offset + limit]

    def exact_rows(self, args):
        return [r for r in self.rows if isinstance(r, dict) and r.get('po_number') == args['po_number']][:2]

    def plan(self, *, limit=3, cap='300.00', scan=50):
        return b.plan_batch(self.api, self.operations, self.plans, limit=limit,
                            max_total_jod=cap, scan_limit=scan)

    def no_writes(self):
        self.api.submit_purchase_return.assert_not_called()
        self.api.create_supplier.assert_not_called()
        self.api.invoice.assert_not_called()
        self.assertTrue(all(set(c.kwargs) == {'params'} for c in self.api.request.call_args_list))

    def plan_count(self):
        with closing(sqlite3.connect(self.plans.path)) as db:
            return db.execute('SELECT count(*) FROM batch_plans').fetchone()[0]

    def test_read_only_plan_persisted_exact_amount_and_evidence(self):
        result = self.plan()
        self.assertEqual(result['status'], 'Planned')
        self.assertFalse(result['execution_authorized'])
        self.assertEqual(result['selected_count'], 3)
        self.assertEqual(result['total_potential_recovery_jod'], '300.00')
        self.assertEqual(result['remaining_cap_jod'], '0.00')
        self.assertEqual(result['scanned_rows'], 3)
        self.assertEqual(result['stop_reason'], 'requested_count_reached')
        self.assertEqual(result, b.BatchPlans(self.plans.path).get(result['batch_id']))
        for item in result['candidates']:
            self.assertEqual(set(item['case']['evidence']), set(fields.LABELS))
            self.assertEqual(item['case']['po'], item['po'])
            self.assertEqual(item['case']['amount'], item['amount_jod'])
            self.assertIsNone(self.operations.get(item['po']))
        self.no_writes()

    def test_cap_uses_decimal_and_skips_over_budget(self):
        self.rows = [candidate('CF25/PO1', '100.01'), candidate('CF25/PO2', '50.10'),
                     candidate('CF25/PO3', '50.20'), candidate('CF25/PO4', '0.10')]
        result = self.plan(cap='50.30')
        self.assertEqual([r['po'] for r in result['candidates']], ['CF25/PO2', 'CF25/PO4'])
        self.assertEqual(result['total_potential_recovery_jod'], '50.20')
        self.assertEqual(result['skipped_counts'], {'exceeds_remaining_cap': 2})
        self.no_writes()

    def test_exact_cap_stops_before_requested_count(self):
        result = self.plan(cap='200.00')
        self.assertEqual(result['selected_count'], 2)
        self.assertEqual(result['stop_reason'], 'cap_reached')

    def test_local_operation_excluded_regardless_of_status(self):
        for po, state in [('CF25/PO1', 'Submitted'), ('CF25/PO2', 'Unconfirmed'), ('CF25/PO3', 'Preparing')]:
            self.operations.claim(po)
            if state != 'Preparing':
                self.operations.advance(po, 'Preparing', state)
        result = self.plan()
        self.assertEqual([r['po'] for r in result['candidates']], ['CF25/PO4'])
        self.assertEqual(result['skipped_counts'], {'existing_ledgermind_operation': 3})
        self.no_writes()

    def test_active_erpnext_po_bill_custom_field_or_linked_draft_excluded(self):
        expected = {'CF25/PO1': 'name', 'CF25/PO2': 'bill_no',
                    'CF25/PO3': 'custom_dbx_po_number', 'CF25/PO4': 'purchase_order'}
        def request(kind, **kwargs):
            filters = json.loads(kwargs['params']['filters'])
            self.assertIn(['docstatus', '!=', 2], filters)
            first = filters[0]
            field, value = first[-3], first[-1]
            po = value.removeprefix('POC-')
            return [{'name': 'existing'}] if expected.get(po) == field else []
        self.api.request.side_effect = request
        result = self.plan()
        self.assertEqual(result['status'], 'Empty')
        self.assertEqual(result['skipped_counts'], {'existing_erpnext_reference': 4})
        self.exact.invoke.assert_not_called()
        self.no_writes()

    def test_exact_snapshot_ambiguity_and_duplicate_rows(self):
        self.rows = [candidate('CF25/PO1'), candidate('CF25/PO1'), candidate('CF25/PO2')]
        result = self.plan()
        self.assertEqual([r['po'] for r in result['candidates']], ['CF25/PO2'])
        self.assertEqual(result['skipped_counts'], {'duplicate_candidate_row': 1, 'snapshot_not_eligible': 1})

    def test_fresh_source_change_blocks_candidate(self):
        self.exact.invoke.side_effect = lambda args: [candidate(args['po_number'], '100.01')]
        result = self.plan()
        self.assertEqual(result['selected_count'], 0)
        self.assertEqual(result['skipped_counts'], {'source_evidence_changed': 4})

    def test_missing_or_invalid_amounts_and_po_numbers(self):
        self.rows = [candidate('OTHER'), candidate('CF25/PO1', 'NaN'), candidate('CF25/PO2', '-1'),
                     candidate('CF25/PO3', '0.0001'), candidate('CF25/PO4')]
        result = self.plan()
        self.assertEqual(result['selected_count'], 1)
        self.assertEqual(result['skipped_counts'], {'invalid_amount': 3, 'invalid_po': 1})
        self.no_writes()

    def test_new_supplier_explicitly_marked_without_creation(self):
        self.api.supplier_id.return_value = None
        result = self.plan(limit=1)
        item = result['candidates'][0]
        self.assertIsNone(item['supplier_id'])
        self.assertEqual(item['supplier_action'], 'creation_required')
        self.no_writes()

    def test_ambiguous_supplier_skipped(self):
        self.api.supplier_id.side_effect = ValueError('ERPNext supplier match is ambiguous. Check the supplier master.')
        result = self.plan()
        self.assertEqual(result['selected_count'], 0)
        self.assertEqual(result['skipped_counts'], {'supplier_not_eligible': 4})

    def test_paginates_bounded_scan_and_reports_limit(self):
        self.rows = [candidate(f'CF25/PO{i}', '200.00') for i in range(60)]
        result = self.plan(cap='100.00', scan=30)
        self.assertEqual(result['scanned_rows'], 30)
        self.assertEqual(result['stop_reason'], 'scan_limit')
        self.assertEqual(result['status'], 'Empty')
        self.assertEqual([c.args[0] for c in self.warehouse.invoke.call_args_list],
                         [{'limit': 25, 'offset_rows': 0}, {'limit': 5, 'offset_rows': 25}])
        self.api.request.assert_not_called()

    def test_reference_appears_during_snapshot_and_is_excluded(self):
        self.rows = [candidate('CF25/PO1')]
        replies = iter([[], [], [], [], [{'name': 'new-reference'}]])
        self.api.request.side_effect = lambda *a, **kw: next(replies)
        result = self.plan()
        self.assertEqual(result['status'], 'Empty')
        self.assertEqual(result['skipped_counts'], {'existing_erpnext_reference': 1})
        self.no_writes()

    def test_local_claim_appears_during_snapshot_and_is_excluded(self):
        self.rows = [candidate('CF25/PO1')]
        def supplier(name):
            self.operations.claim('CF25/PO1')
            return 'SUP-1'
        self.api.supplier_id.side_effect = supplier
        result = self.plan()
        self.assertEqual(result['status'], 'Empty')
        self.assertEqual(result['skipped_counts'], {'existing_ledgermind_operation': 1})
        self.no_writes()

    def test_empty_warehouse_does_not_claim_global_absence(self):
        self.rows = []
        result = self.plan()
        self.assertEqual(result['status'], 'Empty')
        self.assertEqual(result['scanned_rows'], 0)
        self.assertEqual(result['stop_reason'], 'source_exhausted')
        self.assertIn('Only the bounded scan', result['note'])
        self.api.request.assert_not_called()

    def test_erp_failure_aborts_without_partial_plan(self):
        self.api.request.side_effect = [[], [], [], [], [], [], [], [], RuntimeError('offline')]
        with self.assertRaises(RuntimeError):
            self.plan()
        self.assertEqual(self.plan_count(), 0)
        self.no_writes()

    def test_warehouse_failure_aborts_without_plan(self):
        self.warehouse.invoke.side_effect = RuntimeError('warehouse offline')
        with self.assertRaises(RuntimeError):
            self.plan()
        self.assertEqual(self.plan_count(), 0)
        self.api.request.assert_not_called()

    def test_remote_or_disabled_blocks_before_queries(self):
        self.api.base = 'https://remote.example.test'
        with self.assertRaises(ValueError):
            self.plan()
        self.api.base = 'http://localhost:8080'
        with patch.dict('os.environ', ERPNEXT_LOCAL_POC='0'), self.assertRaises(ValueError):
            self.plan()
        self.warehouse.invoke.assert_not_called()
        self.api.request.assert_not_called()

    def test_invalid_limits_block_before_queries(self):
        for limit, cap, scan in [(0, '100', 25), (21, '100', 25), (True, '100', 25),
                                 (5, 'NaN', 25), (5, '0', 25), (5, '1.001', 25),
                                 (5, '1000000.01', 25), (5, '100', 4), (5, '100', 151)]:
            with self.subTest(limit=limit, cap=cap, scan=scan), self.assertRaises(ValueError):
                self.plan(limit=limit, cap=cap, scan=scan)
        self.warehouse.invoke.assert_not_called()

    def test_plan_checksum_mismatch_detected(self):
        result = self.plan()
        with closing(sqlite3.connect(self.plans.path)) as db, db:
            db.execute('UPDATE batch_plans SET payload=? WHERE batch_id=?', ('{}', result['batch_id']))
        with self.assertRaises(ValueError):
            self.plans.get(result['batch_id'])
        self.assertIsNone(self.plans.get('0' * 32))
        with self.assertRaises(ValueError):
            self.plans.get('../unsafe')

    def test_batch_inspect_cli_does_not_connect_to_erpnext(self):
        result = self.plan()
        with patch('sys.argv', ['cli', 'batch-inspect', result['batch_id']]), \
             patch.object(b, 'BatchPlans', return_value=self.plans), \
             patch.object(cli, 'ERPNext') as erp, patch('builtins.print') as display:
            cli.main()
        erp.assert_not_called()
        self.assertEqual(json.loads(display.call_args.args[0]), result)

    def test_batch_plan_cli_dispatch_and_required_cap(self):
        with patch('sys.argv', ['cli', 'batch-plan']), patch.object(cli, 'ERPNext') as erp, self.assertRaises(SystemExit):
            cli.main()
        erp.assert_not_called()
        with patch('sys.argv', ['cli', 'batch-plan', '--limit', '2', '--max-total-jod', '300', '--scan-limit', '25']), \
             patch.object(b, 'BatchPlans', return_value=self.plans), \
             patch.object(cli, 'ERPNext', return_value=self.api), \
             patch.object(cli, 'Operations', return_value=self.operations), \
             patch.object(b, 'plan_batch', return_value={'status': 'Planned'}) as plan, patch('builtins.print'):
            cli.main()
        plan.assert_called_once_with(self.api, self.operations, self.plans, limit=2,
                                     max_total_jod='300', scan_limit=25)


if __name__ == '__main__':
    unittest.main()
