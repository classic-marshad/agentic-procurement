"""Exact dashboard selection: no real service mutations or credentials."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from chat import app
from app.erpnext import poc
from app.ledgermind import batches, dashboard, execution, workflow


class SelectedPlanningTests(unittest.TestCase):
    headers = {'X-Local-Chat': '1'}
    scan_url = '/api/ledgermind/candidates'
    plan_url = '/api/ledgermind/plans'

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'instance'
        self.enterContext(patch.object(dashboard, 'INSTANCE_DIRECTORY', self.root))
        self.enterContext(patch.object(dashboard, '_scans', {}))
        self.enterContext(patch.dict('os.environ', dict(ERPNEXT_LOCAL_POC='1',
                                                        **dict.fromkeys(dashboard.WRITE_FLAGS,'0'))))
        self.api = Mock(base='http://localhost:8080')
        self.api.request.return_value = []
        self.api.has_active_source_po.return_value = False
        self.api.invoices_for_po.return_value = []
        self.api.supplier_id.return_value = 'SUP-1'
        self.erp = self.enterContext(patch.object(dashboard, 'ERPNext', return_value=self.api))
        self.rows = [self.row(1, '50.00'), self.row(2, '40.10'), self.row(3, '20.00')]
        self.ranked = self.enterContext(patch.object(batches, 'get_overbilling_cases')).invoke
        self.ranked.return_value = self.rows
        self.fresh = self.enterContext(patch.object(poc, 'get_overbilling_cases')).invoke
        self.fresh.side_effect = lambda args: [dict(row) for row in self.rows if row['po_number']==args['po_number']]
        self.client = app.test_client()
        self.client.get('/ledgermind').close()

    @staticmethod
    def row(i, amount):
        return dict(po_number=f'CF25/PO{i}', supplier_name='Supplier <test>', buyer_name='Buyer',
                    po_total_qty='10', po_total_value='1000.00', po_total_value_JOD='1000.00',
                    grn_qty='10', invoice_value='950.00', invoice_value_JOD='950.00', invoice_quantity='10',
                    overbilled_value='-50.00', overbilling_pct='5.00', overbilled_JOD=amount,
                    debit_note_already_raised_JOD='0.00', net_potential_recovery_JOD=amount,
                    balance_payable_JOD='0.00')

    def scan(self):
        r=self.client.get(self.scan_url, headers=self.headers)
        self.assertEqual(r.status_code,200)
        return r.get_json()['scan_id']

    def post(self, scan_id, selected=None, cap='100.00', **extra):
        if selected is None:
            selected=['CF25/PO2','CF25/PO3']
        return self.client.post(self.plan_url, headers=self.headers, json=dict(
            scan_id=scan_id, selected_pos=selected, max_total_jod=cap, **extra))

    def no_save(self):
        self.assertFalse((self.root/'ledgermind-batches.sqlite3').exists())
        self.api.create_supplier.assert_not_called()
        self.api.submit_purchase_return.assert_not_called()
        self.assertTrue(all('json' not in call.kwargs for call in self.api.request.call_args_list))

    def test_exact_selection_persisted_cli_compatible_and_not_authorized(self):
        token=self.scan()
        r=self.post(token)
        self.assertEqual(r.status_code,201,r.get_json())
        data=r.get_json()
        self.assertEqual(data['total_potential_recovery_jod'],'60.10')
        self.assertFalse(data['execution_authorized'])
        self.assertEqual(data['status'],'Planned')
        self.assertEqual([item['po'] for item in data['candidates']],['CF25/PO2','CF25/PO3'])
        self.assertNotIn('evidence',json.dumps(data))
        self.assertEqual(self.fresh.call_args_list[0].args[0],{'po_number':'CF25/PO2','limit':2})
        self.assertEqual(self.fresh.call_count,2)
        store=batches.BatchPlans(self.root/'ledgermind-batches.sqlite3')
        plan=execution._plan(self.api,store,data['batch_id'])
        self.assertEqual(plan['remaining_cap_jod'],'39.90')
        self.assertEqual(plan['selection_mode'],'dashboard_exact_selection')
        self.assertEqual(self.client.get('/api/ledgermind/overview',headers=self.headers).get_json()['batches']['rows'][0]['status'],'Planned')
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),['ledgermind-batches.sqlite3'])
        self.api.create_supplier.assert_not_called()
        self.api.submit_purchase_return.assert_not_called()
        self.assertTrue(all('json' not in call.kwargs for call in self.api.request.call_args_list))
        self.assertEqual(self.post(token).status_code,409)
        self.assertEqual(len(dashboard.overview(self.root)['batches']['rows']),1)

    def test_requires_header_session_and_current_scan_for_same_session(self):
        token=self.scan()
        payload=dict(scan_id=token,selected_pos=['CF25/PO2'],max_total_jod='100')
        self.assertEqual(self.client.post(self.plan_url,json=payload).status_code,403)
        other=app.test_client()
        self.assertEqual(other.post(self.plan_url,headers=self.headers,json=payload).status_code,403)
        other.get('/ledgermind').close()
        self.assertEqual(other.post(self.plan_url,headers=self.headers,json=payload).status_code,409)
        self.fresh.assert_not_called()
        self.no_save()

    def test_invalid_selection_and_cap_before_exact_query(self):
        token=self.scan()
        for selected,cap in [([], '100'),(['CF25/PO2','CF25/PO2'],'100'),(['CF25/PO4'],'100'),
                             ([{}],'100'),(['CF25/PO2'],'0'),(['CF25/PO2'],'NaN'),
                             (['CF25/PO2'],'1000000.01'),(['CF25/PO2'],'40.001'),
                             (['CF25/PO2'],100),(['CF25/PO2'],'40.09')]:
            with self.subTest(selected=selected,cap=cap):
                self.assertIn(self.post(token,selected,cap).status_code,(400,409))
                self.no_save()
        self.fresh.assert_not_called()

    def test_client_money_or_approval_payload_rejected(self):
        token=self.scan()
        self.assertEqual(self.post(token,execution_authorized=True).status_code,400)
        self.assertEqual(self.post(token,amount_jod='0.01').status_code,400)
        self.no_save()

    def test_expired_replaced_or_failed_scan_invalidates_selection(self):
        token=self.scan()
        for value in dashboard._scans.values():
            value['expires']=0
        self.assertEqual(self.post(token).status_code,409)
        token=self.scan()
        new=self.scan()
        self.assertNotEqual(token,new)
        self.assertEqual(self.post(token).status_code,409)
        self.ranked.side_effect=RuntimeError('offline')
        self.assertEqual(self.client.get(self.scan_url,headers=self.headers).status_code,503)
        self.assertEqual(self.post(new).status_code,409)
        self.no_save()

    def test_all_write_flags_and_remote_instance_block(self):
        token=self.scan()
        for key in dashboard.WRITE_FLAGS:
            with patch.dict('os.environ',{key:'1'}):
                self.assertEqual(self.post(token).status_code,409)
        self.api.base='https://other.invalid'
        self.assertEqual(self.post(token).status_code,503)
        self.fresh.assert_not_called()
        self.no_save()

    def test_changed_evidence_blocks_whole_selection_and_consumes_scan(self):
        token=self.scan()
        self.rows[2]['invoice_value']='951.00'
        self.assertEqual(self.post(token).status_code,409)
        self.assertEqual(self.fresh.call_count,2)
        self.assertEqual(self.post(token).status_code,409)
        self.no_save()

    def test_changed_displayed_jod_amount_blocks_even_if_case_matches(self):
        token=self.scan()
        self.rows[1]['invoice_value_JOD']='951.00'
        self.assertEqual(self.post(token).status_code,409)
        self.no_save()

    def test_ambiguous_or_missing_exact_row_blocks(self):
        token=self.scan()
        self.rows.append(dict(self.rows[1]))
        self.assertEqual(self.post(token).status_code,409)
        self.no_save()

    def test_new_local_operation_or_erp_reference_blocks(self):
        token=self.scan()
        ops=workflow.Operations(self.root/'ledgermind.sqlite3')
        ops.claim('CF25/PO2')
        before=ops.path.read_bytes()
        self.assertEqual(self.post(token).status_code,409)
        self.assertEqual(ops.path.read_bytes(),before)
        token=self.scan()
        self.api.request.return_value=[{'name':'existing'}]
        self.assertEqual(self.post(token,['CF25/PO3']).status_code,409)
        self.no_save()

    def test_claim_appears_after_first_candidate_checked(self):
        token=self.scan()
        ops=workflow.Operations(self.root/'ledgermind.sqlite3')
        def supplier(_):
            if self.api.supplier_id.call_count==2:
                ops.claim('CF25/PO2')
            return 'SUP-1'
        self.api.supplier_id.side_effect=supplier
        self.assertEqual(self.post(token).status_code,409)
        self.no_save()

    def test_missing_supplier_marked_not_created_and_not_executable(self):
        token=self.scan()
        self.api.supplier_id.return_value=None
        r=self.post(token)
        self.assertEqual(r.status_code,201)
        data=r.get_json()
        self.assertEqual(data['candidates'][0]['supplier_action'],'creation_required')
        self.api.create_supplier.assert_not_called()
        with self.assertRaisesRegex(ValueError,'existing verified suppliers'):
            execution._plan(self.api,batches.BatchPlans(self.root/'ledgermind-batches.sqlite3'),data['batch_id'])

    def test_ambiguous_supplier_and_transport_failures_sanitized(self):
        token=self.scan()
        self.api.supplier_id.side_effect=ValueError('ERPNext supplier match is ambiguous SECRET')
        r=self.post(token)
        self.assertEqual(r.status_code,409)
        self.assertNotIn('SECRET',r.get_json()['error'])
        token=self.scan()
        self.api.supplier_id.side_effect=RuntimeError('SECRET')
        r=self.post(token)
        self.assertEqual(r.status_code,503)
        self.assertNotIn('SECRET',r.get_json()['error'])
        self.no_save()

    def test_concurrent_scan_or_plan_blocked(self):
        token=self.scan()
        with dashboard._scan_lock:
            self.assertEqual(self.post(token).status_code,429)
        self.fresh.assert_not_called()
        self.no_save()

    def test_save_response_uncertainty_never_replays_same_scan(self):
        token=self.scan()
        original=batches.BatchPlans.save
        def lost_response(store,plan):
            original(store,plan)
            raise RuntimeError('Response lost')
        with patch.object(batches.BatchPlans,'save',lost_response):
            self.assertEqual(self.post(token).status_code,503)
        self.assertEqual(self.post(token).status_code,409)
        self.assertEqual(len(dashboard.overview(self.root)['batches']['rows']),1)


if __name__=='__main__':
    unittest.main()
